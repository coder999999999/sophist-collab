"""Build a synthetic 3-speaker conversation clip with ground truth.

    uv run python scripts/diar_eval/make_clip.py --seed 1
    uv run python scripts/diar_eval/make_clip.py --seed 2

Writes (gitignored) into scripts/diar_eval/out/:
    clip_s<seed>.wav         16 kHz mono float32, what the eval feeds the VAD
    clip_s<seed>.truth.json  [{speaker, voice, start, end, text, backchannel}]

Speech comes from the three Windows OneCore voices (Microsoft David, Zira,
Mark) via synth.ps1. The seed permutes which voice plays which role, the
gaps between turns (0.15-1.2 s), and whether a backchannel overlaps the end
of the previous turn or follows it.

This is an EASY case for diarization: studio-clean, no codec, no room, no
crosstalk beyond short backchannel overlaps, and TTS voices are far more
self-consistent than people. Treat results as a regression check, not as
an estimate of real-call accuracy.
"""

from __future__ import annotations

import argparse
import itertools
import json
import random
import subprocess
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
SR = 16000
VOICES = ["Microsoft David", "Microsoft Zira", "Microsoft Mark"]

# (role, text). Roles A/B/C map to voices per seed. Lines ending up as
# backchannels are marked with a leading "~".
SCRIPT: list[tuple[str, str]] = [
    ("A", "Okay, let's get started. The main thing today is the storage migration and whether we can still hit the end of the month."),
    ("B", "I think we can, but only if we freeze the schema this week. Every change we make now doubles the backfill work."),
    ("A", "~Right."),
    ("C", "The freeze is fine for my team. What worries me is the read path. We still have two services that talk to the old cluster directly."),
    ("B", "Which two?"),
    ("C", "The billing export and the search indexer. Billing is easy, it's one query. The indexer is a mess."),
    ("A", "~Yeah."),
    ("A", "How long would it take to put the indexer behind the new client library?"),
    ("C", "Realistically a week and a half, and that assumes nobody pulls my people onto incidents."),
    ("B", "~Okay."),
    ("B", "So that's the critical path. If the indexer slips, everything slips."),
    ("A", "Can we run the indexer against both clusters for a while and compare the output?"),
    ("C", "We could. Dual reads would double the load on the old cluster though, and it's already running hot in the evenings."),
    ("B", "~Sure."),
    ("B", "What if we only dual read a sample, say five percent of documents, and alert on any mismatch?"),
    ("C", "That I like. Five percent is cheap and it would catch mapping bugs early."),
    ("A", "~Exactly."),
    ("A", "Good. Let's write that down as the plan for the indexer. Now, the backfill. Where are we on throughput?"),
    ("B", "Last night's test did about forty thousand rows a second before the new cluster started throttling us."),
    ("A", "Is that enough?"),
    ("B", "For the full table it's roughly three days of continuous copying. So yes, but there is no slack if we have to restart."),
    ("C", "~Mm, right."),
    ("C", "Can we make the backfill resumable? If it dies on day two I don't want to start from zero."),
    ("B", "It already checkpoints every million rows. Restarting loses at most a minute or so."),
    ("A", "~Got it."),
    ("A", "Then the real risk is the throttling. Who owns the capacity request with the platform team?"),
    ("C", "I filed it on Monday. They said they'd answer by Thursday, which in practice means next week."),
    ("B", "I can nudge them. I sit in their planning meeting anyway."),
    ("A", "Please do. And ask whether they can raise the write limit just for the migration window."),
    ("B", "~Will do."),
    ("C", "One more thing about cutover. Are we doing it on a weekend?"),
    ("A", "I'd rather not. Weekends mean fewer people around when something breaks."),
    ("B", "~Agreed."),
    ("B", "A Tuesday morning is better. Traffic is low, and everyone is at their desk."),
    ("C", "Fine by me, as long as we have a rollback that we have actually tested, not just written down."),
    ("A", "That's fair. Let's schedule a rollback drill on the staging cluster next Wednesday."),
    ("C", "~Okay."),
    ("C", "I'll bring the runbook. It's mostly done, it just needs the new connection strings."),
    ("B", "And I'll send out the freeze announcement this afternoon so nobody is surprised."),
    ("A", "~Perfect."),
    ("A", "Great. So, to recap: schema freeze this week, sampled dual reads for the indexer, capacity request, and a rollback drill on Wednesday."),
    ("C", "Sounds right."),
    ("B", "Works for me."),
]


def _synthesize(lines: list[dict[str, str]], tts_dir: Path) -> None:
    lines_json = tts_dir / "lines.json"
    tts_dir.mkdir(parents=True, exist_ok=True)
    lines_json.write_text(json.dumps(lines), encoding="utf-8")
    subprocess.run(
        [
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(HERE / "synth.ps1"),
            "-LinesJson", str(lines_json), "-OutDir", str(tts_dir),
        ],
        check=True,
    )


def _load_trimmed(path: Path) -> np.ndarray:
    audio, sr = sf.read(path, dtype="float32", always_2d=True)
    mono = audio.mean(axis=1)
    if sr != SR:
        mono = resample_poly(mono, SR, sr).astype(np.float32)
    active = np.flatnonzero(np.abs(mono) > 0.01)
    if active.size == 0:
        raise RuntimeError(f"{path} is silent")
    # Keep 30 ms of padding so consonant onsets are not clipped.
    pad = int(0.03 * SR)
    return mono[max(0, active[0] - pad): active[-1] + pad]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()
    rng = random.Random(args.seed)

    # Distinct voice-to-role assignment per seed (6 permutations).
    voices = list(itertools.permutations(VOICES))[args.seed % 6]
    role_voice = dict(zip("ABC", voices, strict=True))

    lines = [
        {"id": f"{i:03d}", "voice": role_voice[role], "text": text.lstrip("~")}
        for i, (role, text) in enumerate(SCRIPT)
    ]
    tts_dir = OUT / f"tts_s{args.seed}"
    _synthesize(lines, tts_dir)

    placed: list[tuple[int, np.ndarray]] = []
    truth: list[dict[str, object]] = []
    t = 0.5  # lead-in silence (seconds)
    prev_end = t
    for i, (role, text) in enumerate(SCRIPT):
        backchannel = text.startswith("~")
        audio = _load_trimmed(tts_dir / f"{i:03d}.wav")
        # Loudness: normalise RMS, then +-3 dB per line so levels vary a bit.
        rms = float(np.sqrt(np.mean(audio**2))) or 1.0
        audio = audio * (0.1 / rms) * 10 ** (rng.uniform(-3, 3) / 20)
        dur = len(audio) / SR
        if backchannel and rng.random() < 0.5:
            # Overlap the tail of the previous turn.
            start = max(prev_end - min(0.5, dur * 0.8), 0.0)
        elif backchannel:
            start = prev_end + rng.uniform(0.15, 0.4)
        else:
            start = prev_end + rng.choice([rng.uniform(0.15, 0.5), rng.uniform(0.5, 1.2)])
        placed.append((int(round(start * SR)), audio))
        end = start + dur
        truth.append({
            "speaker": role,
            "voice": role_voice[role],
            "start": round(start, 3),
            "end": round(end, 3),
            "text": text.lstrip("~"),
            "backchannel": backchannel,
        })
        prev_end = max(prev_end, end)

    total = int((prev_end + 1.0) * SR)
    mix = np.zeros(total, dtype=np.float32)
    for offset, audio in placed:
        mix[offset: offset + len(audio)] += audio
    # Low noise floor (about -60 dBFS) so the VAD is not fed digital silence.
    mix += np.random.default_rng(args.seed).normal(0, 0.001, total).astype(np.float32)
    peak = float(np.max(np.abs(mix)))
    if peak > 0.99:
        mix *= 0.99 / peak

    OUT.mkdir(exist_ok=True)
    wav = OUT / f"clip_s{args.seed}.wav"
    sf.write(wav, mix, SR, subtype="FLOAT")
    (OUT / f"clip_s{args.seed}.truth.json").write_text(
        json.dumps({"voices": role_voice, "turns": truth}, indent=1), encoding="utf-8"
    )
    n_bc = sum(1 for x in truth if x["backchannel"])
    print(f"wrote {wav} ({total / SR:.1f} s, {len(truth)} turns, {n_bc} backchannels) voices={role_voice}")


if __name__ == "__main__":
    main()
