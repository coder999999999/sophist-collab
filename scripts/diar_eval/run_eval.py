"""Run one diarization configuration over the synthetic clips.

Feeds each clip through the real VadSegmenter (20 ms frames, same chunking
rules as a live session), then replays exactly what the orchestrator does
per chunk, minus STT:

  normal chunk  -> PyannoteDiarizer.diarize -> drop segments < 0.6 s
                -> SpeakerEmbedder.embed(segment) -> SpeakerRegistry.resolve_segment
  bypass chunk  -> SpeakerEmbedder.embed(chunk) -> resolve_segment(noisy=True)

The registry uses DiarizationConfig defaults and a clock driven by audio time
(chunk end), so recency fallback behaves as it would live.

    uv run python scripts/diar_eval/run_eval.py --label c1 \
        --pipeline pyannote/speaker-diarization-community-1
    uv run python scripts/diar_eval/run_eval.py --label 31 \
        --pipeline pyannote/speaker-diarization-3.1
    uv run python scripts/diar_eval/run_eval.py --table     # markdown summary

One configuration per process, so the GPU is fully released between runs.
Results append to scripts/diar_eval/out/results.jsonl. Needs
config/config.yaml with diarization.hf_token.

It also runs against older checkouts of src/ (e.g. pyannote 3.x code with a
3.x venv) via PYTHONPATH; constructor differences are feature-detected.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
SR = 16000
FRAME = 320  # 20 ms
ORCH_MIN_SEGMENT_SAMPLES = 9600  # orchestrator skips segments under 0.6 s


class AudioClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


async def vad_chunks(clip: np.ndarray) -> list[dict[str, Any]]:
    """Chunk a clip with the real VadSegmenter; return sample offsets."""
    from sophist.capture.base import AudioFrame
    from sophist.capture.vad import VadSegmenter
    from sophist.config import TranscriptionConfig

    tc = TranscriptionConfig()
    vad = VadSegmenter(
        silence_threshold_seconds=tc.vad_silence_seconds,
        min_chunk_seconds=tc.min_chunk_seconds,
        min_bypass_seconds=tc.min_bypass_seconds,
    )
    vad.load()
    raw = clip.astype(np.float32).tobytes()

    async def frames() -> Any:
        for i in range(0, len(clip), FRAME):
            yield AudioFrame(
                pcm=clip[i: i + FRAME].astype(np.float32).tobytes(),
                sample_rate=SR, channels=1, timestamp_seconds=i / SR,
            )

    chunks: list[dict[str, Any]] = []
    search_from = 0
    async for chunk in vad.segment(frames()):
        pos = raw.find(chunk.pcm, search_from)
        while pos != -1 and pos % 4:
            pos = raw.find(chunk.pcm, pos + 1)
        if pos == -1:
            raise RuntimeError("could not locate VAD chunk in clip")
        start = pos // 4
        end = start + len(chunk.pcm) // 4
        chunks.append({"start": start, "end": end, "bypass": chunk.bypass_diarize})
        search_from = pos + len(chunk.pcm)
    return chunks


def random_chunks(n_samples: int, seed: str) -> list[dict[str, Any]]:
    """Contiguous 3-8 s windows cut at arbitrary points (no VAD).

    Harsher than the VAD: cuts land mid-word, so both sides of a turn change
    are often in different chunks with little context.
    """
    import random

    rng = random.Random(seed)
    chunks: list[dict[str, Any]] = []
    pos = 0
    while pos < n_samples:
        end = min(n_samples, pos + int(rng.uniform(3.0, 8.0) * SR))
        if end - pos >= 3 * SR:
            chunks.append({"start": pos, "end": end, "bypass": False})
        pos = end
    return chunks


def overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def score(emitted: list[dict[str, Any]], turns: list[dict[str, Any]]) -> dict[str, Any]:
    from scipy.optimize import linear_sum_assignment

    labels = sorted({e["label"] for e in emitted})
    speakers = sorted({t["speaker"] for t in turns})
    ov = np.zeros((len(labels), len(speakers)))
    for e in emitted:
        li = labels.index(e["label"])
        for t in turns:
            ov[li, speakers.index(t["speaker"])] += overlap(e["start"], e["end"], t["start"], t["end"])

    # 1:1 mapping (Hungarian): extra labels count as wrong (fragmentation).
    rows, cols = linear_sum_assignment(-ov)
    one_to_one = {labels[r]: speakers[c] for r, c in zip(rows, cols, strict=True)}
    # Many:1 mapping: each label -> its majority speaker (purity).
    majority = {labels[i]: speakers[int(np.argmax(ov[i]))] for i in range(len(labels))}

    def speech_time(seg: dict[str, Any]) -> float:
        # Union of truth speech inside the segment (turns may overlap).
        pts = sorted(
            (max(seg["start"], t["start"]), min(seg["end"], t["end"]))
            for t in turns if overlap(seg["start"], seg["end"], t["start"], t["end"]) > 0
        )
        total, cur0, cur1 = 0.0, None, None
        for a, b in pts:
            if cur1 is None or a > cur1:
                if cur1 is not None:
                    total += cur1 - cur0
                cur0, cur1 = a, b
            else:
                cur1 = max(cur1, b)
        if cur1 is not None:
            total += cur1 - cur0
        return total

    def correct_time(seg: dict[str, Any], who: str | None) -> float:
        spans = [t for t in turns if t["speaker"] == who]
        return min(
            sum(overlap(seg["start"], seg["end"], t["start"], t["end"]) for t in spans),
            speech_time(seg),
        )

    speech = sum(speech_time(e) for e in emitted)
    acc_11 = sum(correct_time(e, one_to_one.get(e["label"])) for e in emitted) / max(speech, 1e-9)
    purity = sum(correct_time(e, majority[e["label"]]) for e in emitted) / max(speech, 1e-9)
    seg_hits = 0
    for e in emitted:
        per = {s: sum(overlap(e["start"], e["end"], t["start"], t["end"]) for t in turns if t["speaker"] == s) for s in speakers}
        best = max(per, key=lambda s: per[s])
        if per[best] > 0 and one_to_one.get(e["label"]) == best:
            seg_hits += 1

    from pyannote.core import Annotation, Segment
    from pyannote.metrics.diarization import DiarizationErrorRate

    ref, hyp = Annotation(), Annotation()
    for i, t in enumerate(turns):
        ref[Segment(t["start"], t["end"]), i] = t["speaker"]
    for i, e in enumerate(emitted):
        hyp[Segment(e["start"], e["end"]), i] = e["label"]
    der = DiarizationErrorRate(collar=0.25, skip_overlap=False)(ref, hyp, detailed=True)
    total_ref = der["total"]
    return {
        "labels": len(labels),
        "true_speakers": len(speakers),
        "acc_time_1to1": acc_11,
        "purity_time": purity,
        "seg_acc_1to1": seg_hits / max(len(emitted), 1),
        "segments": len(emitted),
        "der": der["diarization error rate"],
        "missed": der["missed detection"] / total_ref,
        "false_alarm": der["false alarm"] / total_ref,
        "confusion": der["confusion"] / total_ref,
    }


async def run(args: argparse.Namespace) -> dict[str, Any]:
    import soundfile as sf
    import torch

    from sophist.config import DiarizationConfig, load_config
    from sophist.diarization import pyannote as pyannote_mod
    from sophist.diarization.base import SpeakerSegment
    from sophist.diarization.embedder import SpeakerEmbedder
    from sophist.diarization.pyannote import PyannoteDiarizer
    from sophist.diarization.speaker_registry import SpeakerRegistry

    user_cfg = load_config(args.config).diarization
    cfg = DiarizationConfig(hf_token=user_cfg.hf_token, pipeline=args.pipeline)
    if args.min_seg is not None:
        pyannote_mod._MIN_SEGMENT_DURATION = args.min_seg
    if args.merge_gap is not None:
        pyannote_mod._MERGE_GAP_SECONDS = args.merge_gap

    torch.cuda.reset_peak_memory_stats()
    base_alloc = torch.cuda.memory_allocated()
    dkw: dict[str, Any] = {}
    if "exclusive" in inspect.signature(PyannoteDiarizer.__init__).parameters:
        dkw["exclusive"] = not args.no_exclusive
    elif args.no_exclusive is False and args.expect_exclusive:
        raise SystemExit("this checkout has no exclusive support")
    diarizer = PyannoteDiarizer(cfg, **dkw)
    await diarizer.load()
    ekw: dict[str, Any] = {}
    if "shared_from" in inspect.signature(SpeakerEmbedder.__init__).parameters and not args.standalone_embedder:
        ekw["shared_from"] = diarizer
    embedder = SpeakerEmbedder(cfg, **ekw)
    await embedder.load()
    vram_loaded = (torch.cuda.memory_allocated() - base_alloc) / 2**20

    per_clip: list[dict[str, Any]] = []
    diar_lat: list[float] = []
    resolve_lat: list[float] = []
    embed_lat: list[float] = []
    chunk_secs: list[float] = []
    for clip_path in args.clips:
        clip_path = Path(clip_path)
        truth = json.loads(clip_path.with_suffix(".truth.json").read_text(encoding="utf-8"))
        turns = truth["turns"]
        clip, sr = sf.read(clip_path, dtype="float32")
        assert sr == SR
        cache = clip_path.with_suffix(f".chunks-{args.chunking}.json")
        if cache.exists():
            chunks = json.loads(cache.read_text(encoding="utf-8"))
        else:
            if args.chunking == "vad":
                chunks = await vad_chunks(clip)
            else:
                chunks = random_chunks(len(clip), seed=clip_path.name)
            cache.write_text(json.dumps(chunks), encoding="utf-8")

        clock = AudioClock()
        dc = DiarizationConfig()
        registry = SpeakerRegistry(
            threshold=dc.embedding_threshold,
            threshold_short=dc.embedding_threshold_short,
            short_segment_seconds=dc.short_segment_seconds,
            recent_fallback_seconds=dc.recent_fallback_seconds,
            centroid_update_threshold=dc.centroid_update_threshold,
            clock=clock,
        )

        # Warm-up (not timed, registry untouched).
        first = next(c for c in chunks if not c["bypass"])
        await diarizer.diarize(clip[first["start"]: first["end"]].tobytes())

        emitted: list[dict[str, Any]] = []
        for c in chunks:
            audio = clip[c["start"]: c["end"]]
            c0 = c["start"] / SR
            clock.t = c["end"] / SR
            chunk_secs.append(len(audio) / SR)
            t_chunk = time.perf_counter()
            if c["bypass"]:
                t = time.perf_counter()
                emb = await embedder.embed(audio, SR)
                embed_lat.append(time.perf_counter() - t)
                seg = SpeakerSegment("BYPASS", 0.0, len(audio) / SR)
                label = registry.resolve_segment(seg, emb, noisy=True)
                emitted.append({"start": c0, "end": c["end"] / SR, "label": label, "bypass": True})
                continue
            t = time.perf_counter()
            diar = await diarizer.diarize(audio.tobytes())
            diar_lat.append(time.perf_counter() - t)
            for seg in diar.segments:
                s0 = int(seg.start_seconds * SR)
                s1 = int(seg.end_seconds * SR)
                seg_audio = audio[s0:s1]
                if len(seg_audio) < ORCH_MIN_SEGMENT_SAMPLES:
                    continue
                t = time.perf_counter()
                emb = await embedder.embed(seg_audio, SR)
                embed_lat.append(time.perf_counter() - t)
                label = registry.resolve_segment(seg, emb)
                emitted.append({
                    "start": c0 + seg.start_seconds,
                    "end": c0 + seg.end_seconds,
                    "label": label,
                    "bypass": False,
                })
            resolve_lat.append(time.perf_counter() - t_chunk)
        s = score(emitted, turns)
        s["clip"] = clip_path.name
        s["chunks"] = len(chunks)
        s["bypass_chunks"] = sum(1 for c in chunks if c["bypass"])
        per_clip.append(s)
        print(json.dumps(s))

    vram_peak = (torch.cuda.max_memory_allocated() - base_alloc) / 2**20

    def pct(xs: list[float], q: float) -> float:
        return float(np.percentile(np.array(xs) * 1000, q)) if xs else float("nan")

    import pyannote.audio

    import sophist

    result = {
        "label": args.label,
        "src": str(Path(sophist.__file__).parent),
        "pipeline": args.pipeline,
        "pyannote": pyannote.audio.__version__,
        "torch": torch.__version__,
        "exclusive": dkw.get("exclusive", False),
        "chunking": args.chunking,
        "embedder": getattr(embedder, "source", "standalone:pyannote/wespeaker-voxceleb-resnet34-LM"),
        "min_seg": pyannote_mod._MIN_SEGMENT_DURATION,
        "merge_gap": pyannote_mod._MERGE_GAP_SECONDS,
        "clips": per_clip,
        "mean": {
            k: statistics.fmean(c[k] for c in per_clip)
            for k in ("labels", "acc_time_1to1", "purity_time", "seg_acc_1to1", "der", "missed", "false_alarm", "confusion", "segments")
        },
        "max_labels": max(c["labels"] for c in per_clip),
        "diarize_ms_p50": pct(diar_lat, 50),
        "diarize_ms_p95": pct(diar_lat, 95),
        "chunk_resolve_ms_p50": pct(resolve_lat, 50),
        "chunk_resolve_ms_p95": pct(resolve_lat, 95),
        "embed_ms_p50": pct(embed_lat, 50),
        "chunk_s_p50": float(np.percentile(chunk_secs, 50)),
        "chunk_s_max": float(max(chunk_secs)),
        "vram_loaded_mb": vram_loaded,
        "vram_peak_mb": vram_peak,
    }
    await embedder.unload()
    await diarizer.unload()
    return result


def table(path: Path) -> None:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    print("| run | chunking | pyannote | pipeline | exclusive | min_seg / merge_gap | labels (mean / max, true 3) | attribution acc (time, 1:1) | purity (time) | segment acc (1:1) | DER (collar 0.25) | missed / FA / confusion | diarize ms p50 / p95 | chunk total ms p50 / p95 | VRAM loaded / peak MB |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        m = r["mean"]
        print(
            f"| {r['label']} | {r.get('chunking', 'vad')} | {r['pyannote']} | {r['pipeline'].split('/')[-1]} | {'yes' if r['exclusive'] else 'no'} "
            f"| {r['min_seg']} / {r['merge_gap']} | {m['labels']:.1f} / {r['max_labels']} "
            f"| {m['acc_time_1to1']:.1%} | {m['purity_time']:.1%} | {m['seg_acc_1to1']:.1%} | {m['der']:.1%} "
            f"| {m['missed']:.1%} / {m['false_alarm']:.1%} / {m['confusion']:.1%} "
            f"| {r['diarize_ms_p50']:.0f} / {r['diarize_ms_p95']:.0f} "
            f"| {r['chunk_resolve_ms_p50']:.0f} / {r['chunk_resolve_ms_p95']:.0f} "
            f"| {r['vram_loaded_mb']:.0f} / {r['vram_peak_mb']:.0f} |"
        )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="run")
    ap.add_argument("--pipeline", default="pyannote/speaker-diarization-community-1")
    ap.add_argument("--no-exclusive", action="store_true")
    ap.add_argument("--expect-exclusive", action="store_true")
    ap.add_argument("--standalone-embedder", action="store_true")
    ap.add_argument(
        "--chunking", choices=["vad", "random"], default="vad",
        help="vad: real VadSegmenter (3-10 s, cut at pauses); random: 3-8 s windows cut anywhere",
    )
    ap.add_argument("--min-seg", type=float, default=None)
    ap.add_argument("--merge-gap", type=float, default=None)
    ap.add_argument("--config", default="config/config.yaml")
    ap.add_argument("--clips", nargs="*", default=sorted(str(p) for p in OUT.glob("clip_s*.wav")))
    ap.add_argument("--results", default=str(OUT / "results.jsonl"))
    ap.add_argument("--table", action="store_true")
    args = ap.parse_args()
    if args.table:
        table(Path(args.results))
        return
    if not args.clips:
        sys.exit("no clips: run scripts/diar_eval/make_clip.py --seed 1 (2, 3) first")
    import logging

    import structlog
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    result = asyncio.run(run(args))
    with open(args.results, "a", encoding="utf-8") as fp:
        fp.write(json.dumps(result) + "\n")
    print(json.dumps({k: v for k, v in result.items() if k != "clips"}, indent=1))


if __name__ == "__main__":
    main()
