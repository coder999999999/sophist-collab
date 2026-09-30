"""Benchmark Sophist's STT backends on the same VAD-sized segments.

    uv run python scripts/stt_eval/build_eval_set.py      # once
    uv run python scripts/stt_eval/bench_stt.py           # all backends
    uv run python scripts/stt_eval/bench_stt.py --backends parakeet-v3-fp32,whisper-large-v3
    uv run python scripts/stt_eval/bench_stt.py --set accents   # EdAcc, see build_accent_set.py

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
`scripts/stt_eval/out/bench_results.json` (+ per-segment hypotheses), or
`out/accents/bench_results.json` for `--set accents`, which also reports
WER per accent group (native / european / other) and per accent.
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
SETS = {"tts": OUT, "accents": OUT / "accents"}
DEFAULT_CONDITIONS = ["clean", "degraded"]

# name -> TranscriptionConfig overrides
BACKENDS: dict[str, dict[str, Any]] = {
    "whisper-large-v3": {"backend": "faster_whisper", "model": "large-v3", "compute_type": "float16"},
    "parakeet-v3-fp32": {"backend": "parakeet", "parakeet_model": "nemo-parakeet-tdt-0.6b-v3", "parakeet_quantization": "fp32"},
    "parakeet-v3-int8": {"backend": "parakeet", "parakeet_model": "nemo-parakeet-tdt-0.6b-v3", "parakeet_quantization": "int8"},
    "parakeet-v2-fp32": {"backend": "parakeet", "parakeet_model": "nemo-parakeet-tdt-0.6b-v2", "parakeet_quantization": "fp32"},
    "whisper-large-v3-turbo": {"backend": "faster_whisper", "model": "large-v3-turbo", "compute_type": "float16"},
    # Not an app backend (yet): Canary has no token timestamps, so it runs
    # through PlainOnnxTranscriber below instead of the app's Parakeet class.
    "canary-1b-v2": {"onnx_plain": "nemo-canary-1b-v2"},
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


_FILLERS = {"uh", "um", "hmm", "mm", "mhm", "er", "erm", "ah", "oh"}


def normalize_fluent(text: str) -> list[str]:
    """Leaderboard normalizer, then fillers and immediate word repeats
    ("the the") dropped. Verbatim references (EdAcc) keep disfluencies that
    Whisper and Canary tidy away; for notes, tidying isn't an error."""
    out: list[str] = []
    for w in normalize_whisper(text):
        if w in _FILLERS or (out and out[-1] == w):
            continue
        out.append(w)
    return out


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


def set_conditions(data_dir: Path) -> list[str]:
    meta = data_dir / "set.json"
    if meta.exists():
        return list(json.loads(meta.read_text(encoding="utf-8"))["conditions"])
    return list(DEFAULT_CONDITIONS)


def group_wers(manifest: list[dict[str, Any]], hyps: list[str], key: str) -> dict[str, dict[str, float]]:
    """Leaderboard-normalized WER per value of `key` (e.g. accent)."""
    out: dict[str, dict[str, float]] = {}
    for value in sorted({str(m[key]) for m in manifest}):
        idx = [i for i, m in enumerate(manifest) if str(m[key]) == value]
        refs = [str(manifest[i]["text"]) for i in idx]
        out[value] = {
            "wer_whisper": corpus_wer(refs, [hyps[i] for i in idx], normalize_whisper),
            "wer_fluent": corpus_wer(refs, [hyps[i] for i in idx], normalize_fluent),
            "n": len(idx),
        }
    return out


# --------------------------------------------------------------------------- worker


class PlainOnnxTranscriber:
    """Bench-only shim for onnx-asr models without token timestamps (Canary).
    English in, English out, same thread/GPU setup as the app's class."""

    def __init__(self, model: str) -> None:
        self._name = model
        self._model: Any = None

    def info(self) -> dict[str, str]:
        return {"backend": "onnx_plain", "model": self._name, "provider": "CUDAExecutionProvider"}

    async def load(self) -> None:
        import numpy as np
        import onnx_asr
        import onnxruntime as ort

        from sophist.transcription.parakeet_onnx import _limit_threads, _preload_cuda_dlls

        _preload_cuda_dlls()
        so = ort.SessionOptions()
        _limit_threads(so)
        so.log_severity_level = 3
        self._model = onnx_asr.load_model(self._name, sess_options=so, providers=["CUDAExecutionProvider"])
        self._model.recognize(np.zeros(16000, dtype=np.float32), language="en")

    async def transcribe(self, pcm: bytes) -> list[Any]:
        import numpy as np

        audio = np.frombuffer(pcm, dtype=np.float32)
        text = str(self._model.recognize(audio, language="en", pnc=True))

        class _Seg:
            pass

        seg = _Seg()
        seg.text = text  # type: ignore[attr-defined]
        return [seg]

    async def unload(self) -> None:
        self._model = None


async def run_worker(name: str, repeats: int, data_dir: Path) -> dict[str, Any]:
    sys.path.insert(0, str(REPO / "src"))
    import numpy as np
    import soundfile as sf

    from sophist.config import TranscriptionConfig
    from sophist.transcription import build_transcriber

    manifest = json.loads((data_dir / "segments.json").read_text(encoding="utf-8"))
    conditions = set_conditions(data_dir)
    audio: dict[str, list[bytes]] = {}
    for cond in conditions:
        audio[cond] = []
        for seg in manifest:
            data, sr = sf.read(data_dir / cond / f"{seg['id']}.wav", dtype="float32")
            assert sr == 16000 and data.ndim == 1
            audio[cond].append(np.ascontiguousarray(data, dtype=np.float32).tobytes())

    spec = BACKENDS[name]
    transcriber: Any = (
        PlainOnnxTranscriber(spec["onnx_plain"])
        if "onnx_plain" in spec
        else build_transcriber(TranscriptionConfig(**spec))
    )

    vram_before = gpu_used_mib()
    t0 = time.perf_counter()
    await transcriber.load()
    load_s = time.perf_counter() - t0
    t0 = time.perf_counter()
    await transcriber.transcribe(audio[conditions[0]][0])  # warm-up, excluded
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
    for cond in conditions:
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
            "wer_fluent": corpus_wer(refs, hyps, normalize_fluent),
            "wall_s": wall,
            "wall_s_all": walls,
            "rtfx": audio_seconds / wall,
            "p50_ms": percentile(latencies, 0.50) * 1000,
            "p95_ms": percentile(latencies, 0.95) * 1000,
            **(
                {
                    "by_group": group_wers(manifest, hyps, "group"),
                    "by_accent": group_wers(manifest, hyps, "accent"),
                }
                if manifest and "accent" in manifest[0]
                else {}
            ),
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


def print_table(results: list[dict[str, Any]], conditions: list[str]) -> None:
    print()
    print("| Backend | Condition | WER (basic) | WER (whisper norm) | WER (fluent) | Wall (s) | RTFx | p50 (ms) | p95 (ms) | Load (s) | First call (s) | VRAM delta (MiB) |")
    print("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in results:
        for cond in conditions:
            c = r["conditions"][cond]
            vram = f"{r['vram_delta_mib']:.0f}" if r["vram_delta_mib"] is not None else "n/a"
            print(
                f"| {r['backend']} | {cond} | {c['wer_basic'] * 100:.2f}% | {c['wer_whisper'] * 100:.2f}% "
                f"| {c['wer_fluent'] * 100:.2f}% "
                f"| {c['wall_s']:.2f} | {c['rtfx']:.0f} | {c['p50_ms']:.0f} | {c['p95_ms']:.0f} "
                f"| {r['load_s']:.1f} | {r['first_call_s']:.2f} | {vram} |"
            )
    first = results[0]["conditions"][conditions[0]] if results else {}
    if "by_group" not in first:
        return
    cols = [(r, cond) for r in results for cond in conditions]
    for key, title in (("by_group", "Group"), ("by_accent", "Accent")):
        print()
        print(f"Fluent WER by {title.lower()}:")
        print(f"| {title} | n | " + " | ".join(f"{r['backend']} {c}" for r, c in cols) + " |")
        print("|---|---:|" + "---:|" * len(cols))
        for v, stats in first[key].items():
            cells = [f"{r['conditions'][c][key][v]['wer_fluent'] * 100:.1f}%" for r, c in cols]
            print(f"| {v} | {stats['n']} | " + " | ".join(cells) + " |")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--backends", default=",".join(BACKENDS), help="comma-separated: " + ", ".join(BACKENDS))
    ap.add_argument("--repeats", type=int, default=3, help="timed passes per condition (median wall reported)")
    ap.add_argument("--set", default="tts", choices=sorted(SETS), help="tts (synthetic, default) or accents (EdAcc)")
    ap.add_argument("--worker", help=argparse.SUPPRESS)
    args = ap.parse_args()
    data_dir = SETS[args.set]

    if args.worker:
        result = asyncio.run(run_worker(args.worker, args.repeats, data_dir))
        (data_dir / f"bench_{args.worker}.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        return

    if not (data_dir / "segments.json").exists():
        builder = "build_accent_set.py" if args.set == "accents" else "build_eval_set.py"
        raise SystemExit(f"No eval set. Run: uv run python scripts/stt_eval/{builder}")
    names = [n.strip() for n in args.backends.split(",") if n.strip()]
    unknown = [n for n in names if n not in BACKENDS]
    if unknown:
        raise SystemExit(f"Unknown backend(s) {unknown}. Choose from: {', '.join(BACKENDS)}")

    results: list[dict[str, Any]] = []
    for name in names:
        print(f"== {name}", flush=True)
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        cmd = [sys.executable, __file__, "--worker", name, "--repeats", str(args.repeats), "--set", args.set]
        proc = subprocess.run(cmd, env=env)
        if proc.returncode != 0:
            raise SystemExit(f"{name} worker failed (exit {proc.returncode})")
        results.append(json.loads((data_dir / f"bench_{name}.json").read_text(encoding="utf-8")))

    (data_dir / "bench_results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    print_table(results, set_conditions(data_dir))


if __name__ == "__main__":
    main()
