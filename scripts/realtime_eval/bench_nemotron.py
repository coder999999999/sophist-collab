"""WP7 spike: NVIDIA Nemotron Speech Streaming EN 0.6B via HF Transformers.

NOT part of the app. Runs in a throwaway overlay env so the project lock is
untouched (the model needs transformers>=5.13 and librosa; the lock has
transformers 5.12.1 and no librosa):

    uv run --with "transformers==5.17.0" --with librosa \
        python scripts/realtime_eval/bench_nemotron.py --lookahead 6,13

Input: the 3-speaker synthetic clip from scripts/sortformer_spike/make_clip.py
(126 s, 31 turns, ground-truth text + times). The clip is fed in real time
(the generator sleeps until the wall clock reaches each chunk's audio end),
so emission lag includes model compute under whatever else is on the GPU.

Per emitted (non-blank) token we record:
  - audio time: encoder frame the RNN-T emitted it at (sum of step durations) x 80 ms
  - emission time: wall seconds since stream start when streamer.put() saw it
Metrics:
  - time-to-first-partial per full turn: first token emitted for audio inside
    [turn.start, turn.end] minus turn.start (stream seconds)
  - token lag: emission time - audio time (p50 / p95)
  - WER of the whole streamed transcript vs the script text (basic normalizer)
  - per-chunk compute (ms) and peak torch VRAM
"""

from __future__ import annotations

import argparse
import json
import re
import threading
import time
import wave
from pathlib import Path
from typing import Any

import numpy as np

HERE = Path(__file__).resolve().parent
CLIP = HERE.parent / "sortformer_spike" / "out" / "clip.wav"
TRUTH = HERE.parent / "sortformer_spike" / "out" / "clip.truth.json"
OUT = HERE / "out"
MODEL = "nvidia/nemotron-speech-streaming-en-0.6b"
REVISION = "ebe59e5a817142986528bbbee5dba8db7b38ed50"
SR = 16000


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        raw = w.readframes(w.getnframes())
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def words(text: str) -> list[str]:
    text = text.lower().replace("’", "'")
    return re.sub(r"[^a-z0-9' ]+", " ", text).split()


def edit_distance(a: list[str], b: list[str]) -> int:
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, y in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y))
        prev = cur
    return prev[-1]


def pct(xs: list[float], q: float) -> float:
    return float(np.percentile(xs, q)) if xs else float("nan")


def run(lookahead: int, audio: np.ndarray, truth: list[dict[str, Any]], pace: bool) -> dict[str, Any]:
    import torch
    from huggingface_hub import snapshot_download
    from transformers import AutoModelForRNNT, AutoProcessor
    from transformers.generation.streamers import BaseStreamer

    path = snapshot_download(
        MODEL,
        revision=REVISION,
        allow_patterns=["*.json", "model.safetensors"],
    )
    torch.cuda.reset_peak_memory_stats()
    base_alloc = torch.cuda.memory_allocated()
    t0 = time.perf_counter()
    processor = AutoProcessor.from_pretrained(path)
    model = AutoModelForRNNT.from_pretrained(path, dtype=torch.float16).to("cuda").eval()
    load_s = time.perf_counter() - t0
    processor.set_num_lookahead_tokens(lookahead)
    blank = int(model.config.blank_token_id)
    tok = processor.tokenizer

    fe = processor.feature_extractor
    hop, n_fft = fe.hop_length, fe.n_fft
    state: dict[str, Any] = {"audio_end": 0.0}
    chunk_ms: list[float] = []
    events: list[tuple[float, float, int]] = []  # (audio_s, emit_s, token)
    start_wall = [0.0]

    def feats(pcm: np.ndarray, first: bool) -> Any:
        x = processor(pcm, sampling_rate=SR, is_streaming=True, is_first_audio_chunk=first, return_tensors="pt")
        return x.to("cuda", dtype=model.dtype)

    def gen() -> Any:
        first_n = processor.num_samples_first_audio_chunk
        inputs = feats(audio[:first_n], True)
        start_wall[0] = time.perf_counter()
        state["audio_end"] = first_n / SR
        if pace:
            time.sleep(first_n / SR)
        last = time.perf_counter()
        yield inputs.input_features[:, : processor.num_mel_frames_first_audio_chunk, :]
        mel_idx = processor.num_mel_frames_first_audio_chunk
        s = mel_idx * hop - n_fft // 2
        while (e := s + processor.num_samples_per_audio_chunk) < audio.shape[0]:
            now = time.perf_counter()
            chunk_ms.append((now - last) * 1000)
            if pace:
                wait = e / SR - (now - start_wall[0])
                if wait > 0:
                    time.sleep(wait)
            state["audio_end"] = e / SR
            last = time.perf_counter()
            yield feats(audio[s:e], False).input_features
            mel_idx += processor.num_mel_frames_per_audio_chunk
            s = mel_idx * hop - n_fft // 2

    class Probe(BaseStreamer):
        def put(self, value: Any) -> None:
            ids = value.reshape(-1).tolist()
            if len(ids) != 1 or ids[0] == blank:
                return
            steps = getattr(model, "_step_durations", None)
            frame = int(torch.stack(steps).sum().item()) if steps else 0
            events.append((frame * 0.08, time.perf_counter() - start_wall[0], int(ids[0])))

        def end(self) -> None:
            pass

    first_inputs = dict(feats(audio[: processor.num_samples_first_audio_chunk], True).data)
    # The processor output already carries num_lookahead_tokens; generate()
    # needs it exactly once (first attempt failed with a duplicate kwarg).
    first_inputs.pop("num_lookahead_tokens", None)
    first_inputs["input_features"] = gen()

    def _generate() -> None:
        model.generate(**first_inputs, streamer=Probe(), num_lookahead_tokens=lookahead)

    th = threading.Thread(target=_generate)
    with torch.inference_mode():
        th.start()
        th.join()
    peak_mb = (torch.cuda.max_memory_allocated() - base_alloc) / 2**20

    hyp_text = tok.decode([t for _, _, t in events], skip_special_tokens=True)
    ref_words = words(" ".join(t["text"] for t in truth))
    wer = edit_distance(words(hyp_text), ref_words) / len(ref_words)

    ttfp: list[float] = []
    for t in truth:
        if t["kind"] != "turn":
            continue
        inside = [emit for a, emit, _ in events if t["start"] <= a <= t["end"]]
        if inside:
            ttfp.append(min(inside) - t["start"])
    lags = [emit - a for a, emit, _ in events]
    model.to("cpu")
    torch.cuda.empty_cache()
    return {
        "lookahead_tokens": lookahead,
        "nominal_latency_ms": processor.streaming_latency_ms,
        "load_s": round(load_s, 1),
        "turns_with_partial": f"{len(ttfp)}/{sum(t['kind'] == 'turn' for t in truth)}",
        "ttfp_p50_s": round(pct(ttfp, 50), 2),
        "ttfp_p95_s": round(pct(ttfp, 95), 2),
        "token_lag_p50_s": round(pct(lags, 50), 2),
        "token_lag_p95_s": round(pct(lags, 95), 2),
        "chunk_compute_p50_ms": round(pct(chunk_ms, 50), 1),
        "chunk_compute_p95_ms": round(pct(chunk_ms, 95), 1),
        "wer_vs_script": round(wer * 100, 2),
        "peak_vram_mb": round(peak_mb),
        "paced": pace,
        "hyp": hyp_text,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lookahead", default="6,13", help="comma list of num_lookahead_tokens (0,1,6,13)")
    ap.add_argument("--no-pace", action="store_true", help="feed as fast as possible (compute-only numbers)")
    args = ap.parse_args()
    audio = read_wav(CLIP)
    truth = json.loads(TRUTH.read_text(encoding="utf-8"))
    OUT.mkdir(parents=True, exist_ok=True)
    results = [run(int(la), audio, truth, not args.no_pace) for la in args.lookahead.split(",")]
    (OUT / "nemotron_results.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    for r in results:
        print(json.dumps({k: v for k, v in r.items() if k != "hyp"}))


if __name__ == "__main__":
    main()
