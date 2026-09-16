"""Build a 3-speaker synthetic conversation clip with ground-truth turns.

Voices: Windows OneCore David / Zira / Mark via tts.ps1 (WinRT). Output:
  out/clip.wav         16 kHz mono int16
  out/clip.truth.json  [{speaker, start, end, kind, text}]
  out/clip.rttm        same, RTTM
  out/clip_hard.wav    same turns; gain spread, telephone band, 15 dB SNR noise

Only numpy + stdlib. Run from anywhere:
  python scripts/sortformer_spike/make_clip.py
"""

from __future__ import annotations

import json
import subprocess
import wave
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
SR = 16000

VOICE = {"A": "Microsoft David", "B": "Microsoft Zira", "C": "Microsoft Mark"}

# (speaker, kind, gap_before_seconds, text). Negative gap = overlap with the
# previous turn's tail (backchannels talking over the end of a sentence).
SCRIPT: list[tuple[str, str, float, str]] = [
    ("A", "turn", 0.5, "Okay, let's get started. The goal today is to decide whether we ship the new onboarding flow this sprint or push it to October."),
    ("B", "turn", 0.6, "I looked at the funnel numbers from last week. Completion went from forty one percent to fifty three percent in the test group."),
    ("A", "back", 0.3, "Nice."),
    ("B", "turn", 0.4, "But the sample was small, about eight hundred users, so I would not bet the whole quarter on it yet."),
    ("C", "turn", 0.7, "From the engineering side we are mostly done. The risky part is the migration for accounts created before twenty twenty two."),
    ("B", "back", -0.25, "Right."),
    ("C", "turn", 0.5, "Those accounts still use the legacy profile table, and the new flow assumes the unified schema."),
    ("A", "turn", 0.6, "How long would the migration take if we started tomorrow?"),
    ("C", "turn", 0.5, "Realistically four days, plus a day of verification on the staging copy."),
    ("A", "back", 0.3, "Mm-hmm."),
    ("C", "turn", 0.3, "And I would want a feature flag so we can roll back without a deploy."),
    ("B", "turn", 0.8, "Could we ship the flow only to new signups first? Then the legacy accounts do not matter for the first two weeks."),
    ("C", "back", 0.3, "Yeah."),
    ("A", "turn", 0.5, "I like that. It also gives us a cleaner experiment, because new signups never saw the old flow."),
    ("C", "turn", 0.6, "That works for me. The flag already supports targeting by account creation date."),
    ("B", "turn", 0.5, "Then my only ask is that we keep the old analytics events firing, so the dashboards do not break."),
    ("A", "back", -0.2, "Okay."),
    ("C", "turn", 0.4, "Sure, we can dual write the events for a month and then remove the old ones."),
    ("A", "turn", 0.7, "Great. So the decision is: ship to new signups this sprint behind the flag, migrate legacy accounts in October."),
    ("B", "back", 0.3, "Sounds good."),
    ("C", "back", 0.4, "Agreed."),
    ("A", "turn", 0.6, "Who owns the dashboard check?"),
    ("B", "turn", 0.5, "I will take it. I will compare the event counts on Thursday and post the numbers in the channel."),
    ("A", "turn", 0.6, "And the migration plan document?"),
    ("C", "turn", 0.4, "Mine. I will have a draft by Monday with the rollback steps and the verification queries."),
    ("A", "back", 0.3, "Perfect."),
    ("B", "turn", 0.6, "One more thing. Support needs a heads up, because the new flow changes the password reset screen."),
    ("C", "back", -0.3, "Oh, good point."),
    ("A", "turn", 0.5, "I will email the support lead this afternoon. Anything else before we wrap up?"),
    ("C", "turn", 0.8, "No, that is everything from me."),
    ("B", "turn", 0.4, "Nothing else. Thanks everyone."),
]


def read_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as w:
        sr = w.getframerate()
        ch = w.getnchannels()
        sw = w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if sw != 2:
        raise RuntimeError(f"{path}: expected 16-bit PCM, got {sw * 8}-bit")
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return x, sr


def resample(x: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    if sr_in == sr_out:
        return x
    n_out = int(round(len(x) * sr_out / sr_in))
    spec = np.fft.rfft(x)
    keep = n_out // 2 + 1
    spec = spec[:keep] if len(spec) >= keep else np.pad(spec, (0, keep - len(spec)))
    return (np.fft.irfft(spec, n_out) * (n_out / len(x))).astype(np.float32)


def trim(x: np.ndarray, thresh: float = 0.01) -> np.ndarray:
    idx = np.flatnonzero(np.abs(x) > thresh)
    if idx.size == 0:
        return x
    pad = int(0.02 * SR)
    return x[max(0, idx[0] - pad) : idx[-1] + pad]


def write_wav(path: Path, x: np.ndarray) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((x * 32767).astype(np.int16).tobytes())


def main() -> None:
    parts = OUT / "parts"
    parts.mkdir(parents=True, exist_ok=True)
    tsv = OUT / "turns.tsv"
    tsv.write_text(
        "\n".join(f"{i}\t{VOICE[s]}\t{t}" for i, (s, _, _, t) in enumerate(SCRIPT)),
        encoding="utf-8",
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(HERE / "tts.ps1"), "-Turns", str(tsv), "-OutDir", str(parts)],
        check=True,
    )

    clips = []
    for i in range(len(SCRIPT)):
        x, sr = read_wav(parts / f"{i}.wav")
        clips.append(trim(resample(x, sr, SR)))

    total = 0.5 + sum(len(c) / SR + max(g, 0) for c, (_, _, g, _) in zip(clips, SCRIPT, strict=True)) + 1.0
    mix = np.zeros(int(total * SR) + SR, dtype=np.float32)
    truth = []
    cursor = 0.0  # end of previous turn, seconds
    for c, (spk, kind, gap, text) in zip(clips, SCRIPT, strict=True):
        start = max(0.0, cursor + gap)
        s = int(start * SR)
        mix[s : s + len(c)] += c * 0.7
        end = start + len(c) / SR
        truth.append({"speaker": spk, "start": round(start, 3), "end": round(end, 3), "kind": kind, "text": text})
        # overlapping backchannels do not move the floor forward past the main turn
        cursor = max(cursor, end)
    mix = mix[: int((cursor + 1.0) * SR)]
    mix = np.clip(mix, -1.0, 1.0)

    write_wav(OUT / "clip.wav", mix)
    # "Hard" variant, same timing: per-speaker gain spread, 300-3400 Hz
    # telephone band-limit, white noise at 15 dB SNR. Crude stand-in for a
    # compressed Teams/Discord loopback.
    gains = {"A": 1.0, "B": 0.5, "C": 1.4}
    hard = np.zeros_like(mix)
    for c, t in zip(clips, truth, strict=True):
        s = int(t["start"] * SR)
        hard[s:s + len(c)] += c * 0.7 * gains[t["speaker"]]
    spec = np.fft.rfft(hard)
    freqs = np.fft.rfftfreq(len(hard), 1 / SR)
    spec[(freqs < 300) | (freqs > 3400)] = 0
    hard = np.fft.irfft(spec, len(hard)).astype(np.float32)
    rng = np.random.default_rng(0)
    speech_rms = float(np.sqrt(np.mean(hard[np.abs(hard) > 1e-3] ** 2)))
    hard += rng.normal(0, speech_rms / (10 ** (15 / 20)), len(hard)).astype(np.float32)
    write_wav(OUT / "clip_hard.wav", np.clip(hard, -1.0, 1.0))
    (OUT / "clip.truth.json").write_text(json.dumps(truth, indent=1), encoding="utf-8")
    with open(OUT / "clip.rttm", "w", encoding="utf-8") as f:
        for t in truth:
            f.write(f"SPEAKER clip 1 {t['start']:.3f} {t['end'] - t['start']:.3f} <NA> <NA> {t['speaker']} <NA> <NA>\n")
    print(f"clip.wav {len(mix) / SR:.1f}s, {len(truth)} turns "
          f"({sum(t['kind'] == 'back' for t in truth)} backchannels), src sr={sr}")


if __name__ == "__main__":
    main()
