"""Exercise src/sophist/diarization/sortformer_stream.py end to end on the synthetic clip.

  PYTHONPATH=src python scripts/sortformer_spike/smoke_prototype.py --backend nemo_cpp --mode low \
      --bin %LOCALAPPDATA%/Programs/NeMoSpeech/bin [--gguf path] [--clip clip]

1. push() path: 80 ms pushes, like live capture; measures label lag.
2. diarize() path: silence-delimited chunks (>= 3 s, split on >= 0.25 s quiet), like the VAD orchestrator.
Both are scored with metrics.py against clip.truth.json.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import wave
from pathlib import Path

import numpy as np
from metrics import FRAME, load_truth, score

from sophist.diarization.base import SpeakerSegment
from sophist.diarization.sortformer_stream import SortformerStreamDiarizer

OUT = Path(__file__).resolve().parent / "out"


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0


def to_probs(segs: list[tuple[float, float, str]], n: int) -> np.ndarray:
    p = np.zeros((n, 4), dtype=np.float32)
    for a, b, lab in segs:
        p[int(round(a / FRAME)):int(round(b / FRAME)), "ABCD".index(lab[-1])] = 1.0
    return p


def silence_chunks(x: np.ndarray, min_len: float = 3.0, gap: float = 0.25) -> list[tuple[int, int]]:
    hop = 160
    energy = np.array([np.abs(x[i:i + hop]).max() for i in range(0, len(x), hop)])
    quiet = energy < 0.01
    chunks, start, run = [], 0, 0
    for i, q in enumerate(quiet):
        run = run + 1 if q else 0
        if run == int(gap * 100) and (i * hop - start) / 16000 >= min_len:
            chunks.append((start, i * hop))
            start = i * hop
    chunks.append((start, len(x)))
    return chunks


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", default="nemo_cpp")
    ap.add_argument("--mode", default="low")
    ap.add_argument("--bin", type=Path)
    ap.add_argument("--gguf", type=Path)
    ap.add_argument("--clip", default="clip")
    args = ap.parse_args()

    clip = read_wav(OUT / f"{args.clip}.wav")
    truth = load_truth(OUT / "clip.truth.json")
    n = int(len(clip) / 16000 / FRAME)

    d = SortformerStreamDiarizer(backend=args.backend, latency_mode=args.mode,
                                 nemo_speech_bin=args.bin, gguf_path=args.gguf)
    t0 = time.perf_counter()
    await d.load()
    load_s = time.perf_counter() - t0

    # 1. streaming push()
    push = 1280
    stream_segs: list[tuple[float, float, str]] = []
    lags, call_ms = [], []
    audio = np.concatenate([clip, np.zeros(16000 * 3, dtype=np.float32)])
    for i in range(0, len(audio), push):
        t = time.perf_counter()
        out: list[SpeakerSegment] = await d.push(audio[i:i + push].tobytes())
        call_ms.append((time.perf_counter() - t) * 1000)
        now = (i + push) / 16000
        for s in out:
            stream_segs.append((s.start_seconds, s.end_seconds, s.speaker_label))
            lags.append(now - s.end_seconds)
    r1 = score(to_probs(stream_segs, n), truth)
    r1.update({"segments": len(stream_segs), "labels": sorted({s[2] for s in stream_segs}),
               "segment_close_lag_s_median": round(float(np.median(lags)), 2),
               "push_call_ms_median": round(float(np.median(call_ms)), 1),
               "push_call_ms_p95": round(float(np.percentile(call_ms, 95)), 1)})

    # 2. Diarizer.diarize() on VAD-like chunks
    d.reset()
    chunk_segs: list[tuple[float, float, str]] = []
    chunk_ms = []
    chunks = silence_chunks(clip)
    for a, b in chunks:
        t = time.perf_counter()
        res = await d.diarize(clip[a:b].tobytes())
        chunk_ms.append((time.perf_counter() - t) * 1000)
        assert res.embeddings == {}
        for s in res.segments:
            chunk_segs.append((a / 16000 + s.start_seconds, a / 16000 + s.end_seconds, s.speaker_label))
    r2 = score(to_probs(chunk_segs, n), truth)
    r2.update({"chunks": len(chunks), "segments": len(chunk_segs), "labels": sorted({s[2] for s in chunk_segs}),
               "diarize_call_ms_median": round(float(np.median(chunk_ms)), 1)})
    await d.unload()

    for name, r in (("push", r1), ("diarize", r2)):
        print(name, json.dumps({k: v for k, v in r.items() if k != "misattributed"}), r["misattributed"])
    print(json.dumps({"backend": args.backend, "mode": args.mode, "load_s": round(load_s, 2)}))


if __name__ == "__main__":
    asyncio.run(main())
