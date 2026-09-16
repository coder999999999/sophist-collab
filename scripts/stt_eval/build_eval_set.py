"""Build the synthetic STT evaluation set.

    uv run python scripts/stt_eval/build_eval_set.py

Reads `conversation.txt`, speaks every sentence with a Windows SAPI voice
(via `synthesize.ps1`), then assembles VAD-like segments the way
`orchestrator.py` would receive them: one speaker turn at a time, 16 kHz
float32 mono, cut into chunks of at most ~12 s at sentence boundaries, with
short intra-turn pauses (well under the 0.8 s VAD silence threshold, so the
real VAD would not split there either).

Two acoustic conditions are written:

- `clean`    - straight TTS output.
- `degraded` - 300-3400 Hz band-limited (narrowband VoIP-ish) plus brown
               noise at 12 dB SNR. TTS is unrealistically clean; this is the
               closer proxy for a bad call leg.

Outputs (all gitignored) go to `scripts/stt_eval/out/`:

    out/segments.json            manifest: id, speaker, text (reference), seconds
    out/clean/seg_000.wav ...    per-segment audio
    out/degraded/seg_000.wav ...
    out/conversation_clean.wav   the whole conversation, for listening

Synthetic audio is a stand-in until real recorded sessions exist
(sidekick-plan WP0 `recording.audio`). Re-run the benchmark on real call
audio before trusting small WER differences.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import butter, sosfilt

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
SAMPLE_RATE = 16000

MAX_SEGMENT_SECONDS = 12.0
INTRA_TURN_PAUSE_SECONDS = 0.30
EDGE_PAD_SECONDS = 0.25
INTER_TURN_GAP_SECONDS = 1.0
DEGRADED_SNR_DB = 12.0

# Only two SAPI desktop voices ship with Windows 11 (David, Zira). The third
# speaker reuses David at a faster rate so the set has three distinct
# delivery styles.
VOICES: dict[str, tuple[str, int]] = {
    "PRIYA": ("Microsoft Zira Desktop", 0),
    "MARCUS": ("Microsoft David Desktop", 0),
    "DANA": ("Microsoft David Desktop", 3),
}

# Don't end a sentence on these abbreviations ("10 a.m. Pacific").
_NO_SPLIT_AFTER = ("a.m.", "p.m.", "Dr.", "Mr.", "Ms.", "Mrs.", "vs.", "e.g.", "i.e.")


@dataclass
class Sentence:
    turn: int
    speaker: str
    text: str
    wav: Path


def split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.?!])\s+(?=[A-Z0-9$])", text.strip())
    merged: list[str] = []
    for part in parts:
        if merged and merged[-1].endswith(_NO_SPLIT_AFTER):
            merged[-1] = f"{merged[-1]} {part}"
        else:
            merged.append(part)
    return merged


def parse_conversation(path: Path) -> list[tuple[str, str]]:
    turns: list[tuple[str, str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        speaker, sep, text = line.partition(":")
        if not sep or speaker not in VOICES:
            raise ValueError(f"Bad line in {path.name}: {raw!r} (expected 'SPEAKER: text')")
        turns.append((speaker, text.strip()))
    return turns


def synthesize(sentences: list[Sentence]) -> None:
    with tempfile.NamedTemporaryFile(
        "w", suffix=".tsv", delete=False, encoding="utf-8", newline="\n"
    ) as fh:
        for s in sentences:
            voice, rate = VOICES[s.speaker]
            fh.write(f"{voice}\t{rate}\t{s.wav}\t{s.text}\n")
        manifest = Path(fh.name)
    try:
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(HERE / "synthesize.ps1"),
                "-Manifest",
                str(manifest),
            ],
            check=True,
        )
    finally:
        manifest.unlink(missing_ok=True)


def read_mono16k(path: Path) -> np.ndarray:
    audio, sr = sf.read(path, dtype="float32")
    if sr != SAMPLE_RATE or audio.ndim != 1:
        raise RuntimeError(f"{path} is {sr} Hz / ndim={audio.ndim}; expected 16 kHz mono")
    # SAPI pads clips with a little silence; trim to keep pauses controlled.
    nz = np.flatnonzero(np.abs(audio) > 1e-3)
    return audio[nz[0] : nz[-1] + 1] if nz.size else audio


def silence(seconds: float) -> np.ndarray:
    return np.zeros(int(seconds * SAMPLE_RATE), dtype=np.float32)


def degrade(audio: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    sos = butter(4, [300, 3400], btype="bandpass", fs=SAMPLE_RATE, output="sos")
    band = sosfilt(sos, audio).astype(np.float32)
    brown = np.cumsum(rng.standard_normal(audio.size)).astype(np.float32)
    brown -= np.convolve(brown, np.ones(801, dtype=np.float32) / 801, mode="same")
    speech_power = float(np.mean(band[np.abs(band) > 1e-3] ** 2)) if band.any() else 1e-6
    noise_power = float(np.mean(brown**2)) or 1e-6
    brown *= np.sqrt(speech_power / (noise_power * 10 ** (DEGRADED_SNR_DB / 10)))
    mixed = band + brown
    peak = float(np.max(np.abs(mixed))) or 1.0
    return (mixed / max(peak, 1.0)).astype(np.float32)


def main() -> None:
    turns = parse_conversation(HERE / "conversation.txt")
    clips = OUT / "clips"
    for d in (clips, OUT / "clean", OUT / "degraded"):
        d.mkdir(parents=True, exist_ok=True)

    sentences: list[Sentence] = []
    for t, (speaker, text) in enumerate(turns):
        for sentence in split_sentences(text):
            sentences.append(
                Sentence(t, speaker, sentence, clips / f"clip_{len(sentences):03d}.wav")
            )
    print(f"{len(turns)} turns, {len(sentences)} sentences -> synthesizing with SAPI")
    synthesize(sentences)

    rng = np.random.default_rng(1234)
    manifest: list[dict[str, object]] = []
    conversation: list[np.ndarray] = []

    def flush(speaker: str, texts: list[str], pieces: list[np.ndarray]) -> None:
        if not pieces:
            return
        body: list[np.ndarray] = [silence(EDGE_PAD_SECONDS)]
        for i, p in enumerate(pieces):
            if i:
                body.append(silence(INTRA_TURN_PAUSE_SECONDS))
            body.append(p)
        body.append(silence(EDGE_PAD_SECONDS))
        audio = np.concatenate(body)
        seg_id = f"seg_{len(manifest):03d}"
        sf.write(OUT / "clean" / f"{seg_id}.wav", audio, SAMPLE_RATE, subtype="FLOAT")
        sf.write(
            OUT / "degraded" / f"{seg_id}.wav", degrade(audio, rng), SAMPLE_RATE, subtype="FLOAT"
        )
        manifest.append(
            {
                "id": seg_id,
                "speaker": speaker,
                "text": " ".join(texts),
                "seconds": round(audio.size / SAMPLE_RATE, 3),
            }
        )
        conversation.append(audio)

    for t in range(len(turns)):
        turn_sentences = [s for s in sentences if s.turn == t]
        texts: list[str] = []
        pieces: list[np.ndarray] = []
        length = 0.0
        for s in turn_sentences:
            clip = read_mono16k(s.wav)
            clip_s = clip.size / SAMPLE_RATE
            added = clip_s + (INTRA_TURN_PAUSE_SECONDS if pieces else 0.0)
            if pieces and length + added + 2 * EDGE_PAD_SECONDS > MAX_SEGMENT_SECONDS:
                flush(s.speaker, texts, pieces)
                texts, pieces, length = [], [], 0.0
                added = clip_s
            texts.append(s.text)
            pieces.append(clip)
            length += added
        flush(turn_sentences[0].speaker, texts, pieces)
        conversation.append(silence(INTER_TURN_GAP_SECONDS))

    full = np.concatenate(conversation)
    sf.write(OUT / "conversation_clean.wav", full, SAMPLE_RATE, subtype="PCM_16")
    (OUT / "segments.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    secs = [float(m["seconds"]) for m in manifest]  # type: ignore[arg-type]
    print(
        f"wrote {len(manifest)} segments, {sum(secs):.1f} s of speech "
        f"(min {min(secs):.1f} s, max {max(secs):.1f} s); "
        f"full conversation {full.size / SAMPLE_RATE:.1f} s -> {OUT}"
    )


if __name__ == "__main__":
    main()
