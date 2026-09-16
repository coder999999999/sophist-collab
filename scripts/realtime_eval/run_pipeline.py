"""Live check for streaming partials (WP7) through the REAL app path.

Feeds a synthetic WAV through CaptureOrchestrator -> VadSegmenter (silero) ->
PartialStreamer + final chunk path (pyannote or Sortformer diarizer, embedder,
registry, Parakeet) in real time (20 ms frames, wall-clock paced), exactly as
WASAPI capture would deliver them. Only the capture device is replaced. The
brain is not started (partials never reach it).

    uv run python scripts/sortformer_spike/make_clip.py          # once: clip + truth
    uv run python scripts/realtime_eval/run_pipeline.py          # partials on
    uv run python scripts/realtime_eval/run_pipeline.py --no-partials   # baseline

GPU: loads Parakeet + the diarizer. Don't run it while someone is on a call
on this machine (it competes with the call app and Ollama).

Metrics (stream seconds, from the clip's ground-truth turns):
- first-words latency: for each full turn, when its first 3 words first show
  up in a partial (and, separately, in a final utterance), minus turn start.
- partial call ms (p50/p95), ticks run, ticks skipped because the GPU was busy.
- partial WER vs final: each partial against the same-length prefix of the
  final text that replaced it (basic normalizer).
- VRAM: nvidia-smi used-memory delta after load.
- final latency with vs without partials (run both) = contention cost.
Results: scripts/realtime_eval/out/pipeline_<mode>.json (gitignored).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
import wave
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import numpy as np

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / "src"))

from sophist.capture.base import AudioFrame  # noqa: E402
from sophist.capture.vad import VadSegmenter  # noqa: E402
from sophist.config import load_config  # noqa: E402
from sophist.context import Context  # noqa: E402
from sophist.diarization.embedder import SpeakerEmbedder  # noqa: E402
from sophist.diarization.factory import build_diarizer  # noqa: E402
from sophist.diarization.speaker_registry import SpeakerRegistry  # noqa: E402
from sophist.event_bus import Topics  # noqa: E402
from sophist.orchestrator import CaptureOrchestrator  # noqa: E402
from sophist.transcription import build_transcriber  # noqa: E402

CLIP = REPO / "scripts" / "sortformer_spike" / "out" / "clip.wav"
TRUTH = CLIP.with_suffix(".truth.json")
OUT = HERE / "out"
SR = 16000
FRAME = SR // 50


def words(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9' ]+", " ", text.lower().replace("’", "'")).split()


def edit_distance(a: list[str], b: list[str]) -> int:
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, y in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y))
        prev = cur
    return prev[-1]


def pct(xs: list[float], q: float) -> float | None:
    return round(float(np.percentile(xs, q)), 3) if xs else None


def vram_used_mb() -> int:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, check=True,
        ).stdout
        return int(out.strip().splitlines()[0])
    except Exception:
        return -1


class WavCapture:
    """Replaces WasapiCapture: the WAV as 20 ms frames, paced to wall clock."""

    def __init__(self, audio: np.ndarray) -> None:
        self._audio = audio
        self.t0 = 0.0
        self.done = asyncio.Event()

    async def start(self, device_index: int | None) -> None:
        self.t0 = time.perf_counter()

    async def stop(self) -> None:
        return None

    async def frames(self) -> AsyncIterator[AudioFrame]:
        tail = np.zeros(SR * 3, dtype=np.float32)  # let the last chunk close
        audio = np.concatenate([self._audio, tail])
        for i in range(0, audio.size - FRAME + 1, FRAME):
            due = self.t0 + i / SR
            delay = due - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            yield AudioFrame(pcm=audio[i : i + FRAME].tobytes(), sample_rate=SR, channels=1, timestamp_seconds=i / SR)
        self.done.set()


async def run(args: argparse.Namespace) -> dict[str, Any]:
    cfg = load_config(args.config)
    cfg.transcription.partials = not args.no_partials
    cfg.transcription.partial_interval_ms = args.interval_ms
    if args.diarization:
        cfg.diarization.backend = args.diarization
    if cfg.diarization.hf_token and cfg.diarization.hf_token != "YOUR_HUGGINGFACE_TOKEN":
        os.environ.setdefault("HF_TOKEN", cfg.diarization.hf_token)
    with wave.open(str(CLIP), "rb") as w:
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    truth = json.loads(TRUTH.read_text(encoding="utf-8"))

    ctx = Context.create(cfg)
    vram0 = vram_used_mb()
    ctx.transcriber = build_transcriber(cfg.transcription)
    await ctx.transcriber.load()
    ctx.diarizer = build_diarizer(cfg.diarization)
    await ctx.diarizer.load()
    if cfg.diarization.backend == "pyannote":
        ctx.embedder = SpeakerEmbedder(cfg.diarization, shared_from=ctx.diarizer)
        await ctx.embedder.load()
    ctx.speaker_registry = SpeakerRegistry(threshold=cfg.diarization.embedding_threshold)
    vad = VadSegmenter(
        silence_threshold_seconds=cfg.transcription.vad_silence_seconds,
        min_chunk_seconds=cfg.transcription.min_chunk_seconds,
        min_bypass_seconds=cfg.transcription.min_bypass_seconds,
    )
    vad.load()
    ctx.vad_loopback = vad
    cap = WavCapture(audio)
    ctx.capture_loopback = cap  # type: ignore[assignment]
    vram_loaded = vram_used_mb()

    events: list[tuple[float, str, dict[str, Any]]] = []
    queue = await ctx.bus.open_queue([Topics.TRANSCRIPT_PARTIAL, Topics.TRANSCRIPT_UTTERANCE])

    async def collect() -> None:
        while True:
            ev = await queue.get()
            events.append((time.perf_counter() - cap.t0, ev.topic, ev.payload))

    collector = asyncio.create_task(collect())
    call_ms: list[float] = []
    orch = CaptureOrchestrator(ctx)
    await orch.start(loopback_device_index=None, mic_device_index=None)
    streamer = orch._partials.get("loopback")
    last_seen: float | None = None
    while not cap.done.is_set():
        await asyncio.sleep(0.05)
        if streamer is not None and streamer.last_call_ms is not None and streamer.last_call_ms != last_seen:
            last_seen = streamer.last_call_ms
            call_ms.append(last_seen)
    await asyncio.sleep(3.0)  # in-flight finals
    stats = (
        {"ticks_run": streamer.ticks_run, "skipped_busy": streamer.skipped_busy, "published": streamer.partials_published}
        if streamer is not None
        else {}
    )
    await orch.stop()
    collector.cancel()

    def first_words_latency(topic: str) -> list[float]:
        lat = []
        for t in truth:
            if t["kind"] != "turn":
                continue
            probe = " ".join(words(t["text"])[:3])
            for ts, top, p in events:
                if top == topic and ts >= t["start"] and probe in " ".join(words(p.get("text", ""))):
                    lat.append(ts - t["start"])
                    break
        return lat

    # Partial vs the final text that replaced it.
    wers: list[float] = []
    pending: list[str] = []
    finals: list[str] = []
    for _, top, p in events:
        if top == Topics.TRANSCRIPT_PARTIAL and p["text"]:
            pending.append(p["text"])
        elif top == Topics.TRANSCRIPT_UTTERANCE:
            finals.append(p["text"])
        elif top == Topics.TRANSCRIPT_PARTIAL and not p["text"]:
            ref = words(" ".join(finals))
            for hyp in pending:
                hw = words(hyp)
                if hw and ref:
                    wers.append(edit_distance(hw, ref[: len(hw)]) / len(hw))
            pending, finals = [], []

    p_lat = first_words_latency(Topics.TRANSCRIPT_PARTIAL)
    f_lat = first_words_latency(Topics.TRANSCRIPT_UTTERANCE)
    result = {
        "mode": "partials" if cfg.transcription.partials else "no_partials",
        "diarization": cfg.diarization.backend,
        "interval_ms": cfg.transcription.partial_interval_ms,
        "turns": sum(t["kind"] == "turn" for t in truth),
        "partial_first_words": {"n": len(p_lat), "p50_s": pct(p_lat, 50), "p95_s": pct(p_lat, 95)},
        "final_first_words": {"n": len(f_lat), "p50_s": pct(f_lat, 50), "p95_s": pct(f_lat, 95)},
        "partial_call_ms": {"p50": pct(call_ms, 50), "p95": pct(call_ms, 95)},
        "partial_wer_vs_final_pct": round(100 * float(np.mean(wers)), 2) if wers else None,
        "vram_mb": {"before": vram0, "loaded": vram_loaded},
        **stats,
    }
    await ctx.transcriber.unload()
    await ctx.diarizer.unload()
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(REPO / "config" / "config.yaml"))
    ap.add_argument("--no-partials", action="store_true")
    ap.add_argument("--interval-ms", type=int, default=600)
    ap.add_argument("--diarization", choices=["pyannote", "sortformer"], default=None)
    args = ap.parse_args()
    result = asyncio.run(run(args))
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"pipeline_{result['mode']}_{result['diarization']}.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
