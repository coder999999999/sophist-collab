"""Build the accented-English STT evaluation set from EdAcc.

    uv run --no-project --with pyarrow --with huggingface_hub --with fsspec ^
        --with soundfile --with numpy python scripts/stt_eval/build_accent_set.py

(`--no-project` because pyarrow isn't a Sophist dependency; the bench itself
runs in the project env.) Needs ffmpeg on PATH (`choco install ffmpeg`).

The synthetic set (`build_eval_set.py`) is all native-speaker Windows TTS, so
it can't say how a backend copes with the European and other non-native
speakers who come through on Discord. EdAcc (Edinburgh International Accents
of English Corpus, CC BY-SA 4.0, https://huggingface.co/datasets/edinburghcstr/edacc)
is real conversational English between speakers with dozens of accents,
with human reference transcripts. Nothing from the user's calls is used.

Sampling (deterministic, seed 1234), from the test split:
- up to PER_ACCENT utterances per accent, from up to SPEAKERS_PER_ACCENT
  speakers, each speaker's lines taken from a single parquet row group so
  only those row groups' audio is downloaded (~1-2 GB, cached by HF);
- references with at least MIN_WORDS words after dropping <TAG> markers,
  none with unclear-speech markers, 1.5 to 20 s of audio.

Two conditions:
- `clean`   - EdAcc audio resampled to 16 kHz mono.
- `discord` - round-tripped through Opus at 64 kbps / 48 kHz (Discord's
              default voice bitrate), then back to 16 kHz.

Outputs (gitignored) in `scripts/stt_eval/out/accents/`:

    segments.json   id, speaker, accent, group, text (reference), seconds
    set.json        {"conditions": ["clean", "discord"], "source": ...}
    clean/*.wav, discord/*.wav

Then: `uv run --no-sync python scripts/stt_eval/bench_stt.py --set accents`.
"""

from __future__ import annotations

import collections
import json
import random
import re
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.parquet as pq
import soundfile as sf
from huggingface_hub import HfFileSystem

HERE = Path(__file__).resolve().parent
OUT = HERE / "out" / "accents"
REPO_GLOB = "datasets/edinburghcstr/edacc/data/test-*.parquet"
SAMPLE_RATE = 16000
PER_ACCENT = 20
SPEAKERS_PER_ACCENT = 3
MIN_WORDS = 5
MIN_SECONDS, MAX_SECONDS = 1.5, 20.0
SEED = 1234

# Native-speaker baselines; everything else is a non-native or regional accent.
NATIVE = {"Mainstream US English", "Southern British English"}
EUROPEAN = {
    "Spanish", "Lithuanian", "Italian", "Romanian", "Catalan", "French",
    "Eastern European", "European", "Bulgarian",
}
SKIP_ACCENTS = {"Don't know"}
_TAG = re.compile(r"<[^>]*>")
_UNCLEAR = re.compile(r"\(\(|\[|\bxx+\b", re.IGNORECASE)


def clean_reference(text: str) -> str | None:
    if _UNCLEAR.search(text):
        return None
    words = _TAG.sub(" ", text).split()
    return " ".join(words) if len(words) >= MIN_WORDS else None


def group_of(accent: str) -> str:
    if accent in NATIVE:
        return "native"
    return "european" if accent in EUROPEAN else "other"


def decode(audio_bytes: bytes, *, opus: bool) -> np.ndarray:
    """Any audio -> 16 kHz mono float32 via ffmpeg, optionally via Opus."""
    def run(args: list[str], data: bytes) -> bytes:
        return subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", *args, "pipe:1"],
            input=data, capture_output=True, check=True,
        ).stdout

    if opus:
        audio_bytes = run(["-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "64k", "-f", "ogg"], audio_bytes)
    raw = run(["-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le"], audio_bytes)
    return np.frombuffer(raw, dtype=np.float32).copy()


def main() -> None:
    fs = HfFileSystem()
    files = sorted(fs.glob(REPO_GLOB))
    rng = random.Random(SEED)

    # Pass 1: metadata only (no audio column), remembering each row's row group.
    by_speaker: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for f in files:
        with fs.open(f, "rb") as fh:
            pf = pq.ParquetFile(fh)
            for rg in range(pf.num_row_groups):
                rows = pf.read_row_group(rg, columns=["speaker", "text", "accent"]).to_pylist()
                for i, r in enumerate(rows):
                    ref = clean_reference(r["text"] or "")
                    if ref is None or r["accent"] in SKIP_ACCENTS or not r["accent"]:
                        continue
                    by_speaker[(r["accent"], r["speaker"])].append(
                        {**r, "ref": ref, "file": f, "rg": rg, "i": i}
                    )

    # Pick speakers and, per speaker, the row group with the most usable lines.
    picks: list[dict[str, Any]] = []
    accents = sorted({a for a, _ in by_speaker})
    for accent in accents:
        speakers = sorted(s for a, s in by_speaker if a == accent)
        rng.shuffle(speakers)
        speakers = speakers[:SPEAKERS_PER_ACCENT]
        quota = PER_ACCENT // max(len(speakers), 1) + 2  # spare for length filtering
        for spk in speakers:
            lines = by_speaker[(accent, spk)]
            groups = collections.Counter((ln["file"], ln["rg"]) for ln in lines)
            best = groups.most_common(1)[0][0]
            chosen = [ln for ln in lines if (ln["file"], ln["rg"]) == best]
            rng.shuffle(chosen)
            picks.extend(chosen[:quota])

    # Pass 2: fetch audio for the chosen row groups only.
    needed: dict[tuple[str, int], list[dict[str, Any]]] = collections.defaultdict(list)
    for p in picks:
        needed[(p["file"], p["rg"])].append(p)
    for d in ("clean", "discord"):
        (OUT / d).mkdir(parents=True, exist_ok=True)

    kept: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for n, ((f, rg), rows) in enumerate(sorted(needed.items()), 1):
        print(f"[{n}/{len(needed)}] {f.rsplit('/', 1)[-1]} row group {rg}: {len(rows)} lines", flush=True)
        with fs.open(f, "rb") as fh:
            audio_col = pq.ParquetFile(fh).read_row_group(rg, columns=["audio"]).column("audio").to_pylist()
        for p in rows:
            clean = decode(audio_col[p["i"]]["bytes"], opus=False)
            seconds = clean.size / SAMPLE_RATE
            if not MIN_SECONDS <= seconds <= MAX_SECONDS:
                continue
            p["audio"] = (clean, audio_col[p["i"]]["bytes"])
            p["seconds"] = round(seconds, 3)
            kept[p["accent"]].append(p)

    manifest: list[dict[str, Any]] = []
    for accent in accents:
        rows = kept[accent]
        # Round-robin across speakers so no one voice dominates an accent.
        per_spk: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        for r in rows:
            per_spk[r["speaker"]].append(r)
        ordered: list[dict[str, Any]] = []
        while any(per_spk.values()) and len(ordered) < PER_ACCENT:
            for spk in sorted(per_spk):
                if per_spk[spk] and len(ordered) < PER_ACCENT:
                    ordered.append(per_spk[spk].pop(0))
        for r in ordered:
            seg_id = f"acc_{len(manifest):03d}"
            clean, original = r.pop("audio")
            sf.write(OUT / "clean" / f"{seg_id}.wav", clean, SAMPLE_RATE, subtype="FLOAT")
            sf.write(OUT / "discord" / f"{seg_id}.wav", decode(original, opus=True), SAMPLE_RATE, subtype="FLOAT")
            manifest.append({
                "id": seg_id,
                "speaker": r["speaker"],
                "accent": accent,
                "group": group_of(accent),
                "text": r["ref"],
                "seconds": r["seconds"],
            })

    (OUT / "segments.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (OUT / "set.json").write_text(json.dumps({
        "conditions": ["clean", "discord"],
        "source": "EdAcc test split (edinburghcstr/edacc, CC BY-SA 4.0)",
    }, indent=2), encoding="utf-8")
    counts = collections.Counter(m["accent"] for m in manifest)
    total = sum(float(m["seconds"]) for m in manifest)
    print(f"{len(manifest)} segments, {total / 60:.1f} min, {len(counts)} accents")
    for accent, n in sorted(counts.items()):
        print(f"  {n:3d}  {accent}")


if __name__ == "__main__":
    main()
