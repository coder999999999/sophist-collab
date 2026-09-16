"""Benchmark Sophist's STT backends on the same VAD-sized segments.

    uv run python scripts/stt_eval/build_eval_set.py      # once
    uv run python scripts/stt_eval/bench_stt.py           # all backends
    uv run python scripts/stt_eval/bench_stt.py --backends parakeet-v3-fp32,whisper-large-v3

Each backend runs in its own subprocess, one after the other, through the
real app classes (`sophist.transcription.build_transcriber`), so:
- only one model is on the GPU at a time (the GPU is shared);
- "load" is an honest first load in a fresh process (imports + CUDA init +
  model read + warm-up), with weights already in the local HF cache;
- VRAM delta is measured around that load with nvidia-smi.

Metrics per backend and acoustic condition:
- WER (corpus-level: total word edits / total reference words), with two
  normalizers: `basic` (lowercase, punctuation stripped) and `whisper` (the
  Open ASR Leaderboard's EnglishTextNormalizer from transformers: also
  canonicalizes numbers, "$", "percent", contractions, British spellings).
- total wall time for all segments, RTFx (audio seconds / wall seconds),
  and per-segment p50 / p95 latency. The warm-up call is excluded. Timing
  passes repeat `--repeats` times (default 3): wall is the median pass,
  p50/p95 pool all passes. WER is from the first pass.

Results: printed as a markdown table and written to
`scripts/stt_eval/out/bench_results.json` (+ per-segment hypotheses).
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
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
OUT = HERE / "out"
CONDITIONS = ("clean", "degraded")

# name -> TranscriptionConfig overrides
BACKENDS: dict[str, dict[str, Any]] = {
    "whisper-large-v3": {"backend": "faster_whisper", "model": "large-v3", "compute_type": "float16"},
    "parakeet-v3-fp32": {"backend": "parakeet", "parakeet_model": "nemo-parakeet-tdt-0.6b-v3", "parakeet_quantization": "fp32"},
    "parakeet-v3-int8": {"backend": "parakeet", "parakeet_model": "nemo-parakeet-tdt-0.6b-v3", "parakeet_quantization": "int8"},
    "parakeet-v2-fp32": {"backend": "parakeet", "parakeet_model": "nemo-parakeet-tdt-0.6b-v2", "parakeet_quantization": "fp32"},
}


# --------------------------------------------------------------------------- WER


def normalize_basic(text: str) -> list[str]:
    text = text.lower().replace("’", "'")
    text = re.sub(r"[^a-z0-9' ]+", " ", text)
    text = text.replace("'", "")
    return text.split()


_whisper_norm: Any = None


def normalize_whisper(text: str) -> list[str]:
    global _whisper_norm
    if _whisper_norm is None:
        try:
            from transformers.models.whisper.english_normalizer import EnglishTextNormalizer
        except ImportError:  # transformers comes with sentence-transformers
            raise SystemExit("transformers not installed; run `uv sync`") from None
        _whisper_norm = EnglishTextNormalizer({})
    return str(_whisper_norm(text)).split()


def edit_distance(ref: list[str], hyp: list[str]) -> int:
    """Word-level Levenshtein distance (substitutions + deletions + insertions)."""
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i] + [0] * len(hyp)
        for j, h in enumerate(hyp, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r != h))
        prev = cur
    return prev[-1]


def corpus_wer(refs: list[str], hyps: list[str], norm: Any) -> float:
    edits = words = 0
    for r, h in zip(refs, hyps, strict=True):
        rw, hw = norm(r), norm(h)
        edits += edit_distance(rw, hw)
        words += len(rw)
    return edits / max(words, 1)


# --------------------------------------------------------------------------- GPU memory


def gpu_used_mib() -> float | None:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits", "-i", "0"],
            capture_output=True, text=True, check=True, timeout=10,
        ).stdout
        return float(out.strip().splitlines()[0])
    except Exception:
        return None


def percentile(values: list[float], q: float) -> float:
    s = sorted(values)
    if not s:
        return float("nan")
    k = (len(s) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


# --------------------------------------------------------------------------- worker


async def run_worker(name: str, repeats: int) -> dict[str, Any]:
    sys.path.insert(0, str(REPO / "src"))
    import numpy as np
    import soundfile as sf

    from sophist.config import TranscriptionConfig
    from sophist.transcription import build_transcriber

    manifest = json.loads((OUT / "segments.json").read_text(encoding="utf-8"))
    audio: dict[str, list[bytes]] = {}
    for cond in CONDITIONS:
        audio[cond] = []
        for seg in manifest:
            data, sr = sf.read(OUT / cond / f"{seg['id']}.wav", dtype="float32")
            assert sr == 16000 and data.ndim == 1
            audio[cond].append(np.ascontiguousarray(data, dtype=np.float32).tobytes())

    cfg = TranscriptionConfig(**BACKENDS[name])
    transcriber = build_transcriber(cfg)

    vram_before = gpu_used_mib()
    t0 = time.perf_counter()
    await transcriber.load()
    load_s = time.perf_counter() - t0
    t0 = time.perf_counter()
    await transcriber.transcribe(audio["clean"][0])  # warm-up, excluded
    warmup_s = time.perf_counter() - t0
    vram_after = gpu_used_mib()

    result: dict[str, Any] = {
        "backend": name,
        "info": transcriber.info(),
        "load_s": load_s,
        "first_call_s": warmup_s,
        "vram_delta_mib": (vram_after - vram_before) if vram_before is not None and vram_after is not None else None,
        "conditions": {},
    }
    audio_seconds = sum(float(s["seconds"]) for s in manifest)
    for cond in CONDITIONS:
        # Both backends decode greedily/beam deterministically, so WER comes
        # from pass 1; timing is repeated because the GPU may be shared.
        walls: list[float] = []
        latencies: list[float] = []
        first_latencies: list[float] = []
        hyps: list[str] = []
        for rep in range(repeats):
            t_all = time.perf_counter()
            for pcm in audio[cond]:
                t = time.perf_counter()
                segs = await transcriber.transcribe(pcm)
                lat = time.perf_counter() - t
                latencies.append(lat)
                if rep == 0:
                    first_latencies.append(lat)
                    hyps.append(" ".join(s.text.strip() for s in segs).strip())
            walls.append(time.perf_counter() - t_all)
        wall = percentile(walls, 0.5)
        refs = [str(s["text"]) for s in manifest]
        result["conditions"][cond] = {
            "wer_basic": corpus_wer(refs, hyps, normalize_basic),
            "wer_whisper": corpus_wer(refs, hyps, normalize_whisper),
            "wall_s": wall,
            "wall_s_all": walls,
            "rtfx": audio_seconds / wall,
            "p50_ms": percentile(latencies, 0.50) * 1000,
            "p95_ms": percentile(latencies, 0.95) * 1000,
            "segments": [
                {"id": s["id"], "ref": s["text"], "hyp": h, "latency_ms": round(lat * 1000, 1)}
                for s, h, lat in zip(manifest, hyps, first_latencies, strict=True)
            ],
        }
    result["audio_seconds"] = audio_seconds
    result["n_segments"] = len(manifest)
    await transcriber.unload()
    return result


# --------------------------------------------------------------------------- parent


def print_table(results: list[dict[str, Any]]) -> None:
    print()
    print("| Backend | Condition | WER (basic) | WER (whisper norm) | Wall (s) | RTFx | p50 (ms) | p95 (ms) | Load (s) | First call (s) | VRAM delta (MiB) |")
    print("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in results:
        for cond in CONDITIONS:
            c = r["conditions"][cond]
            vram = f"{r['vram_delta_mib']:.0f}" if r["vram_delta_mib"] is not None else "n/a"
            print(
                f"| {r['backend']} | {cond} | {c['wer_basic'] * 100:.2f}% | {c['wer_whisper'] * 100:.2f}% "
                f"| {c['wall_s']:.2f} | {c['rtfx']:.0f} | {c['p50_ms']:.0f} | {c['p95_ms']:.0f} "
                f"| {r['load_s']:.1f} | {r['first_call_s']:.2f} | {vram} |"
            )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--backends", default=",".join(BACKENDS), help="comma-separated: " + ", ".join(BACKENDS))
    ap.add_argument("--repeats", type=int, default=3, help="timed passes per condition (median wall reported)")
    ap.add_argument("--worker", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.worker:
        result = asyncio.run(run_worker(args.worker, args.repeats))
        (OUT / f"bench_{args.worker}.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        return

    if not (OUT / "segments.json").exists():
        raise SystemExit("No eval set. Run: uv run python scripts/stt_eval/build_eval_set.py")
    names = [n.strip() for n in args.backends.split(",") if n.strip()]
    unknown = [n for n in names if n not in BACKENDS]
    if unknown:
        raise SystemExit(f"Unknown backend(s) {unknown}. Choose from: {', '.join(BACKENDS)}")

    results: list[dict[str, Any]] = []
    for name in names:
        print(f"== {name}", flush=True)
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        cmd = [sys.executable, __file__, "--worker", name, "--repeats", str(args.repeats)]
        proc = subprocess.run(cmd, env=env)
        if proc.returncode != 0:
            raise SystemExit(f"{name} worker failed (exit {proc.returncode})")
        results.append(json.loads((OUT / f"bench_{name}.json").read_text(encoding="utf-8")))

    (OUT / "bench_results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    print_table(results)


if __name__ == "__main__":
    main()
