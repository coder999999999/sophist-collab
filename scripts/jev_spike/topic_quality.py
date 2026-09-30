"""Score topic-line QUALITY for beat_break.py results (follows beat_break.py).

beat_break.py scores timing: did a rewrite fire within a few lines of a
reference boundary. That counts "freedom units" at a change as a catch.
This scores what the user sees: for every transcript line, does the topic
line on screen name that line's reference segment? A judge model checks
each distinct (topic, segment) pair once.

  uv run python scripts/jev_spike/topic_quality.py bench\\jev-spike\\<run> beat_break-guard.json [...]

Reports per config: % of lines with a correct topic, and per reference
change how many lines until a correct topic is shown (— = never within
the segment).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx

from sophist.collab.providers import build_providers
from sophist.config import load_config

JUDGE = "anthropic/claude-opus-5"
JUDGE_SYSTEM = (
    "You check a live conversation's topic line against a reference label for the part of the conversation it was "
    "shown during. For each pair, answer true when the topic line names the reference subject or a central part "
    "of it, false when it names something else (an earlier subject, a passing remark, or nothing specific). "
    'Reply with JSON {"answers": [true|false, ...]} in the order given.'
)


def timeline(result: dict[str, Any], n_lines: int) -> list[str]:
    """The topic shown at each line index."""
    fires = sorted(result["fires"], key=lambda f: f["line"])
    shown = [fires[0]["from"] if fires else ""] * n_lines
    for f in fires:
        for i in range(f["line"], n_lines):
            shown[i] = f["to"]
    return shown


async def judge(provider: Any, pairs: list[tuple[str, str]]) -> dict[tuple[str, str], bool]:
    listing = "\n".join(f"{i + 1}. reference: {seg} | topic line: {topic}" for i, (topic, seg) in enumerate(pairs))
    res = await provider.complete_json(
        model=JUDGE,
        system=JUDGE_SYSTEM,
        user=listing,
        schema={
            "type": "object",
            "properties": {"answers": {"type": "array", "items": {"type": "boolean"}}},
            "required": ["answers"],
        },
        schema_name="answers",
        max_tokens=4000,
        temperature=0.0,
    )
    answers = (res.data or {}).get("answers") or []
    if len(answers) != len(pairs):
        sys.exit(f"Judge returned {len(answers)} answers for {len(pairs)} pairs: {res.usage.error or res.raw[:300]}")
    return {p: bool(a) for p, a in zip(pairs, answers, strict=True)}


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run")
    ap.add_argument("results", nargs="+", help="beat_break-*.json files inside the run dir")
    ap.add_argument("--config", default="config/config.yaml")
    args = ap.parse_args()
    run = Path(args.run)
    truth = json.loads((run / "truth.json").read_text(encoding="utf-8"))
    starts = [int(s["start"].lstrip("L")) for s in truth["segments"]]
    labels = [s["label"] for s in truth["segments"]]
    rounds = json.loads((run / "rounds.json").read_text(encoding="utf-8"))["rounds"]
    n_lines = len({l["id"] for r in rounds for l in r["lines"]})  # noqa: E741
    seg_of = [max(k for k, s in enumerate(starts) if s <= i) for i in range(n_lines)]

    configs: list[dict[str, Any]] = []
    for name in args.results:
        for res in json.loads((run / name).read_text(encoding="utf-8")):
            configs.append({**res, "file": name})

    cfg = load_config(args.config)
    async with httpx.AsyncClient(timeout=180) as client:
        provider = build_providers(cfg.brain, client=client)["openrouter"]
        shown = [timeline(c, n_lines) for c in configs]
        pairs = sorted({(s[i], labels[seg_of[i]]) for s in shown for i in range(n_lines)})
        verdict: dict[tuple[str, str], bool] = {}
        for i in range(0, len(pairs), 60):
            verdict |= await judge(provider, pairs[i : i + 60])

    out = [
        f"# Topic quality: {run.name}",
        "",
        f"{n_lines} lines, {len(starts) - 1} reference changes. Judge: {JUDGE}. `lines to correct`: after each "
        "reference change, lines until the topic line names the new segment (— = not within the segment).",
        "",
        "| file | config | changes | correct lines | lines to correct (per change) | never |",
        "|---|---|---|---|---|---|",
    ]
    for c, s in zip(configs, shown, strict=True):
        ok = [verdict[(s[i], labels[seg_of[i]])] for i in range(n_lines)]
        lags: list[str] = []
        never = 0
        for k, b in enumerate(starts[1:], start=1):
            end = starts[k + 1] if k + 1 < len(starts) else n_lines
            lag = next((i - b for i in range(b, end) if ok[i]), None)
            never += lag is None
            lags.append("—" if lag is None else str(lag))
        out.append(
            f"| {c['file']} | {c['config']} | {len(c['fires'])} | {sum(ok) / n_lines:.0%} | {' '.join(lags)} | {never} |"
        )
    report = "\n".join(out) + "\n"
    (run / "topic_quality.md").write_text(report, encoding="utf-8")
    print(report)


if __name__ == "__main__":
    asyncio.run(main())
