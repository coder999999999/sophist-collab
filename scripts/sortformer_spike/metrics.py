"""Frame-level scoring of streaming speaker-activity predictions vs clip.truth.json.

All inputs are 80 ms frames (Sortformer's native resolution). numpy only.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path

import numpy as np

FRAME = 0.08
SPEAKERS = ["A", "B", "C"]  # arrival order in make_clip.py


def load_truth(path: Path) -> list[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def truth_frames(truth: list[dict], n_frames: int) -> np.ndarray:
    """(T, 3) bool activity matrix, speakers in arrival order."""
    y = np.zeros((n_frames, len(SPEAKERS)), dtype=bool)
    for t in truth:
        k = SPEAKERS.index(t["speaker"])
        a = int(round(t["start"] / FRAME))
        b = int(round(t["end"] / FRAME))
        y[a:min(b, n_frames), k] = True
    return y


def best_mapping(y: np.ndarray, p: np.ndarray) -> tuple[int, ...]:
    """Output index for each truth speaker maximising frame agreement."""
    n_out = p.shape[1]
    best, best_score = tuple(range(y.shape[1])), -1.0
    for perm in itertools.permutations(range(n_out), y.shape[1]):
        score = sum(float(np.sum(y[:, i] & p[:, j])) for i, j in enumerate(perm))
        if score > best_score:
            best, best_score = perm, score
    return best


def score(probs: np.ndarray, truth: list[dict], thresh: float = 0.5) -> dict:
    """probs: (T, 4) speaker probabilities from the model."""
    n = probs.shape[0]
    y = truth_frames(truth, n)
    p = probs > thresh
    arrival = tuple(range(len(SPEAKERS)))
    opt = best_mapping(y, p)

    def der(mapping: tuple[int, ...]) -> dict:
        # Standard frame DER (no collar, overlap scored): miss / FA / confusion.
        ref_n = y.sum(axis=1)
        mapped = np.zeros_like(y)
        for i, j in enumerate(mapping):
            mapped[:, i] = p[:, j]
        extra = np.delete(p, list(mapping), axis=1).sum(axis=1)  # outputs with no truth speaker
        sys_n = mapped.sum(axis=1) + extra
        correct = (y & mapped).sum(axis=1)
        miss = np.maximum(ref_n - sys_n, 0).sum()
        fa = np.maximum(sys_n - ref_n, 0).sum()
        conf = (np.minimum(ref_n, sys_n) - correct).sum()
        total = max(ref_n.sum(), 1)
        return {"der": round(float((miss + fa + conf) / total), 4),
                "miss": round(float(miss / total), 4),
                "fa": round(float(fa / total), 4),
                "confusion": round(float(conf / total), 4)}

    # Single-speaker frames: is the argmax the right speaker (arrival mapping)?
    single = y.sum(axis=1) == 1
    speech_pred = p.any(axis=1)
    arg = probs.argmax(axis=1)
    truth_idx = y.argmax(axis=1)
    frame_acc = float(np.mean(arg[single & speech_pred] == truth_idx[single & speech_pred])) if np.any(single & speech_pred) else 0.0

    # Per-turn majority attribution.
    turns = {"turn": [0, 0], "back": [0, 0]}
    wrong = []
    for t in truth:
        a = int(round(t["start"] / FRAME))
        b = min(int(round(t["end"] / FRAME)), n)
        if b <= a:
            continue
        seg = probs[a:b]
        k = SPEAKERS.index(t["speaker"])
        # mean activity per output over the turn; pick the strongest
        guess = int(seg.mean(axis=0).argmax())
        ok = guess == k
        turns[t["kind"]][0] += int(ok)
        turns[t["kind"]][1] += 1
        if not ok:
            wrong.append(f"{t['kind']} {t['speaker']}@{t['start']:.1f}s -> spk{guess} '{t['text'][:30]}'")

    # Stability: optimal mapping in 20 s windows vs arrival order.
    win = int(20 / FRAME)
    window_maps = []
    for s in range(0, n, win):
        ys, ps = y[s:s + win], p[s:s + win]
        present = [i for i in range(y.shape[1]) if ys[:, i].any()]
        if not present:
            continue
        m = best_mapping(ys, ps)
        window_maps.append(all(m[i] == i for i in present))
    used = [int(j) for j in range(probs.shape[1]) if p[:, j].sum() >= 3]

    return {
        "frames": n,
        "der_arrival_mapping": der(arrival),
        "der_optimal_mapping": der(opt),
        "optimal_mapping": opt,
        "arrival_order_is_optimal": opt == arrival,
        "single_speaker_frame_acc": round(frame_acc, 4),
        "turn_acc": f"{turns['turn'][0]}/{turns['turn'][1]}",
        "backchannel_acc": f"{turns['back'][0]}/{turns['back'][1]}",
        "windows_consistent_with_arrival": f"{sum(window_maps)}/{len(window_maps)}",
        "outputs_used": used,
        "misattributed": wrong,
    }
