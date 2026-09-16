"""Baseline: replay a clip through today's loopback path (silero VAD chunks ->
pyannote 3.1 per chunk -> wespeaker per segment -> SpeakerRegistry) and score it
with the same metrics as the Sortformer benches.

Mirrors orchestrator._process_chunk / _process_bypass speaker resolution
(no transcription, no Discord RPC). Stream time drives the registry clock so
recency fallbacks behave as they would live.

  uv run python scripts/sortformer_spike/bench_current.py --config config/config.yaml [--clip clip_hard]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import wave
from collections.abc import AsyncIterator
from pathlib import Path

import numpy as np
from metrics import FRAME, load_truth, score

from sophist.capture.base import AudioFrame
from sophist.capture.vad import VadSegmenter
from sophist.config import load_config
from sophist.diarization.base import SpeakerSegment
from sophist.diarization.embedder import SpeakerEmbedder
from sophist.diarization.pyannote import PyannoteDiarizer
from sophist.diarization.speaker_registry import SpeakerRegistry

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0


class StreamClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/config.yaml")
    ap.add_argument("--clip", default="clip")
    args = ap.parse_args()
    cfg = load_config(args.config)

    clip = read_wav(OUT / f"{args.clip}.wav")
    clip_bytes = clip.tobytes()
    truth = load_truth(OUT / "clip.truth.json")

    t0 = time.perf_counter()
    diarizer = PyannoteDiarizer(cfg.diarization)
    await diarizer.load()
    embedder = SpeakerEmbedder(cfg.diarization)
    await embedder.load()
    load_s = time.perf_counter() - t0
    clock = StreamClock()
    d = cfg.diarization
    registry = SpeakerRegistry(threshold=d.embedding_threshold, threshold_short=d.embedding_threshold_short,
                               short_segment_seconds=d.short_segment_seconds,
                               recent_fallback_seconds=d.recent_fallback_seconds,
                               centroid_update_threshold=d.centroid_update_threshold, clock=clock)
    t = cfg.transcription
    vad = VadSegmenter(silence_threshold_seconds=t.vad_silence_seconds, min_chunk_seconds=t.min_chunk_seconds,
                       min_bypass_seconds=t.min_bypass_seconds)
    vad.load()

    async def frames() -> AsyncIterator[AudioFrame]:
        step = 320  # 20 ms, as WASAPI capture delivers
        for i in range(0, len(clip), step):
            clock.t = (i + step) / 16000
            yield AudioFrame(pcm=clip[i:i + step].tobytes(), sample_rate=16000, channels=1,
                             timestamp_seconds=clock.t)

    def locate(pcm: bytes) -> float:
        a = np.frombuffer(pcm, dtype=np.float32)
        nz = int(np.flatnonzero(np.abs(a) > 1e-3)[0]) if np.any(np.abs(a) > 1e-3) else 0
        probe = a[nz:nz + 3200].tobytes()
        pos = clip_bytes.find(probe)
        while pos % 4:
            pos = clip_bytes.find(probe, pos + 1)
        return (pos // 4 - nz) / 16000

    emitted: list[tuple[float, float, str]] = []
    chunk_lat: list[float] = []
    lag_end: list[float] = []  # stream seconds from a segment's last sample to its label existing
    async for chunk in vad.segment(frames()):
        off = locate(chunk.pcm)
        audio = np.frombuffer(chunk.pcm, dtype=np.float32)
        ts = time.perf_counter()
        n_before = len(emitted)
        if chunk.bypass_diarize:
            emb = await embedder.embed(audio)
            seg = SpeakerSegment("bypass", 0.0, len(audio) / 16000)
            emitted.append((off, off + seg.end_seconds, registry.resolve_segment(seg, emb, noisy=True)))
        else:
            diar = await diarizer.diarize(chunk.pcm)
            for seg in diar.segments:
                a, b = int(seg.start_seconds * 16000), int(seg.end_seconds * 16000)
                if b - a < 9600:  # orchestrator skips < 0.6 s
                    continue
                emb = await embedder.embed(audio[a:b])
                emitted.append((off + seg.start_seconds, off + seg.end_seconds, registry.resolve_segment(seg, emb)))
        chunk_lat.append(time.perf_counter() - ts)
        lag_end.extend(clock.t + chunk_lat[-1] - e[1] for e in emitted[n_before:])

    labels = sorted({lab for _, _, lab in emitted}, key=lambda s: min(e[0] for e in emitted if e[2] == s))
    n = int(len(clip) / 16000 / FRAME)
    k = max(4, len(labels))
    probs = np.zeros((n, k), dtype=np.float32)
    for a, b, lab in emitted:
        probs[int(a / FRAME):int(b / FRAME), labels.index(lab)] = 1.0
    r = score(probs, truth)
    r.update({"load_s": round(load_s, 1), "labels_created": labels, "vad_chunks": len(chunk_lat),
              "chunk_process_ms_median": round(float(np.median(chunk_lat)) * 1000, 1),
              "chunk_process_ms_p95": round(float(np.percentile(chunk_lat, 95)) * 1000, 1),
              "label_lag_after_segment_end_s_median": round(float(np.median(lag_end)), 2),
              "label_lag_after_segment_end_s_max": round(float(np.max(lag_end)), 2)})
    print(json.dumps({kk: v for kk, v in r.items() if kk != "misattributed"}))
    print(r["misattributed"])
    (OUT / f"current_{args.clip}.json").write_text(json.dumps(r, indent=1), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
