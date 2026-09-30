"""Beat-break threshold experiment for the Jev gate (follows jev_spike.py).

1. Reference: a strong judge model splits each recorded transcript into
   topic segments once (cached in truth.json next to rounds.json).
2. Closed loop: replay the recorded rounds keeping OUR OWN topic. Each round
   Jev scores "did new_lines move to a different subject than the topic?";
   when it fires (score > threshold and the rewrite cooldown has passed) the
   text model rewrites the topic, and later rounds compare against that.
3. Grid: wording x threshold x cooldown, scored against the reference
   boundaries (precision / recall / rewrites per hour).
   `--grid guard` instead compares the fast lane's same-subject guard
   (a rewrite naming the same subject is dropped and doesn't use the gap).

  uv run python scripts/jev_spike/beat_break.py bench\\jev-spike\\<run> [<run> ...]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jev_spike as js  # noqa: E402

from sophist.collab.fastlane import same_subject  # noqa: E402
from sophist.collab.providers import build_providers  # noqa: E402
from sophist.config import load_config  # noqa: E402

JUDGE = "anthropic/claude-opus-5"
WRITER = "openai/gpt-oss-120b"
# A reference boundary counts as caught when a rewrite fires within this
# many lines after it (a round usually carries 1-3 new lines).
TOLERANCE_LINES = 6
# Second, lenient score: a change named up to this many lines late is a
# late catch, not a false change.
LATE_LINES = 20

WORDINGS: dict[str, dict[str, Any]] = {
    "v1": {
        "instructions": "Do `new_lines` move to a clearly different subject than `current_topic`?",
        "criteria": {
            "true": "The new lines are about a different subject than current_topic.",
            "false": "The new lines continue current_topic.",
        },
    },
    "v2": {
        "instructions": (
            "Have the speakers left `current_topic` and started talking about a different subject in `new_lines`?"
        ),
        "criteria": {
            "true": "The speakers are now discussing a different subject and are not coming back to current_topic.",
            "false": (
                "The new lines continue current_topic, add detail to it, or are a short aside: a joke, "
                "greeting, filler, a song lyric, a mic check or a one-line interruption."
            ),
        },
    },
}
THRESHOLDS = (0.6, 0.7, 0.8)
COOLDOWNS = (0.0, 30.0)
WRITER_SET = ("recent",)

JUDGE_SYSTEM = """You segment a conversation transcript into topics. Start a new segment only where the conversation moves to a clearly different subject that lasts at least 3 lines. Sub-points, follow-ups and details of the same subject stay in one segment. Short asides (a joke, greeting, one-line interruption) that return to the same subject are not new segments. Reply with JSON: {"segments": [{"start": "L<n>", "label": "short topic label"}]} in order; the first segment starts at the first line."""

WRITERS = {
    "new": None,  # filled below: focus on the NEW lines
    "recent": (
        "You name what a live conversation is about right now. Reply with JSON {\"topic\": \"...\"}: one short "
        "sentence naming the subject the speakers have been discussing over the recent lines as a whole (not a "
        "single remark), built only from words in the transcript. Name the subject, not a speaker's single line; "
        "no filler words, greetings or jokes as the subject."
    ),
}
WRITER_SYSTEM = """You name what a live conversation is about right now. Reply with JSON {"topic": "..."}: one short sentence built only from words in the transcript, focused on the NEW lines (shape: "Whether to <decision> <thing they named>" or "<Person>'s view on <thing they named>"). Be concrete."""


WRITERS["new"] = WRITER_SYSTEM
# Told what the old topic was, so it doesn't just name it again.
WRITERS["movedon"] = (
    "You name what a live conversation is about right now. The speakers have moved on from the PREVIOUS TOPIC. "
    "Reply with JSON {\"topic\": \"...\"}: one short sentence naming the subject they are discussing now, over the "
    "recent lines as a whole (not a single remark), built only from words in the transcript. Do not repeat the "
    "PREVIOUS TOPIC; no filler words, greetings or jokes as the subject."
)
# After a beat break: the subject just changed, so name the NEW subject
# (the whole-buffer writer tends to name the old one that fills the window).
WRITERS["break"] = (
    "You name what a live conversation is about right now. The speakers just moved to a different subject in the "
    "lines marked <NEW. Reply with JSON {\"topic\": \"...\"}: one short sentence naming that new subject as a "
    "whole (not a single remark), built only from words in the transcript. Use earlier lines only for context; "
    "no filler words, greetings or jokes as the subject."
)


def all_lines(rounds: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for r in rounds:
        for l in r["lines"]:
            seen.setdefault(l["id"], l)
    return list(seen.values())


async def reference(run: Path, rounds: list[dict[str, Any]], provider: Any) -> list[int]:
    """Line indexes where a new topic starts (index 0 excluded)."""
    cache = run / "truth.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))["boundaries"]
    lines = all_lines(rounds)
    text = "\n".join(f"L{i} {l['speaker']}: {l['text']}" for i, l in enumerate(lines))
    res = await provider.complete_json(
        model=JUDGE,
        system=JUDGE_SYSTEM,
        user=text,
        schema={
            "type": "object",
            "properties": {
                "segments": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"start": {"type": "string"}, "label": {"type": "string"}},
                        "required": ["start", "label"],
                    },
                }
            },
            "required": ["segments"],
        },
        schema_name="segments",
        max_tokens=4000,
        temperature=0.0,
    )
    if res.data is None:
        sys.exit(f"Judge failed: {res.usage.error or res.raw[:300]}")
    segs = res.data["segments"]
    bounds = sorted({int(s["start"].lstrip("L")) for s in segs} - {0})
    cache.write_text(
        json.dumps({"judge": JUDGE, "segments": segs, "boundaries": bounds, "cost_usd": res.usage.cost_usd}, indent=1),
        encoding="utf-8",
    )
    return bounds


@dataclass
class Config:
    wording: str
    threshold: float
    cooldown: float
    writer: str = "new"
    guard: bool = False
    # "segment": a beat break opens a pending change at its first new line;
    # the topic is written from the new subject's own lines once it has
    # `min_seg` of them.
    min_seg: int = 0
    # Lines the topic writer sees on a rewrite (the first topic always uses 20).
    window: int = 20

    @property
    def label(self) -> str:
        g = " guard" if self.guard else ""
        seg = f" segment>={self.min_seg}" if self.min_seg else ""
        win = f" window={self.window}" if self.window != 20 else ""
        return f"{self.wording} >{self.threshold:g} gap {self.cooldown:g}s writer={self.writer}{g}{seg}{win}"


def _ts(line: dict[str, Any]) -> float:
    t = line.get("ts") or ""
    if t.startswith("+") and t.endswith("s"):
        return float(t[1:-1])
    try:
        return datetime.fromisoformat(t).timestamp()
    except ValueError:
        return 0.0


SEGMENT_WRITER = (
    "You name what a live conversation is about right now. The speakers moved to a new subject at the lines "
    "marked <SEG. Reply with JSON {\"topic\": \"...\"}: one short sentence naming the subject of the <SEG lines "
    "taken together (not a single remark), built only from words in the transcript. Earlier lines are context "
    "only; no filler words, greetings or jokes as the subject."
)


async def write_segment_topic(
    provider: Any, r: dict[str, Any], line_index: dict[str, int], start: int
) -> tuple[str, float]:
    text = "\n".join(
        f"[{l['id'][:8]}] {l['speaker']}: {l['text']}{' <SEG' if line_index[l['id']] >= start else ''}"
        for l in r["lines"][-20:]
    )
    res = await provider.complete_json(
        model=WRITER,
        system=SEGMENT_WRITER,
        user=text,
        schema={"type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"]},
        schema_name="topic",
        max_tokens=400,
        temperature=0.2,
    )
    return ((res.data or {}).get("topic") or "").strip(), res.usage.cost_usd


async def write_topic(
    provider: Any, r: dict[str, Any], writer: str = "new", window: int = 20, previous: str | None = None
) -> tuple[str, float]:
    new_ids = js._new_ids(r)
    text = "\n".join(
        f"[{l['id'][:8]}] {l['speaker']}: {l['text']}{' <NEW' if l['id'] in new_ids else ''}" for l in r["lines"][-window:]
    )
    if writer == "movedon" and previous:
        text = f"PREVIOUS TOPIC: {previous}\n\n{text}"
    res = await provider.complete_json(
        model=WRITER,
        system=WRITERS[writer],
        user=text,
        schema={"type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"]},
        schema_name="topic",
        max_tokens=400,
        temperature=0.2,
    )
    return ((res.data or {}).get("topic") or "").strip(), res.usage.cost_usd


async def closed_loop(
    cfg: Config,
    rounds: list[dict[str, Any]],
    line_index: dict[str, int],
    provider: Any,
    client: httpx.AsyncClient,
    key: str,
    sem: asyncio.Semaphore,
) -> dict[str, Any]:
    topic: str | None = None
    last_rewrite = -1e18
    fires: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    writer_usd = 0.0
    jev_tokens = 0
    pending: int | None = None
    for r in rounds:
        new_ids = js._new_ids(r)
        last = max(new_ids, key=lambda i: line_index[i])
        now = _ts(next(l for l in r["lines"] if l["id"] == last))
        if topic is None:
            topic, usd = await write_topic(provider, r, "recent" if cfg.writer in ("break", "movedon") else cfg.writer)
            writer_usd += usd
            last_rewrite = now
            continue
        if pending is not None:
            if line_index[last] - pending + 1 >= cfg.min_seg:
                old = topic
                new, usd = await write_segment_topic(provider, r, line_index, pending)
                writer_usd += usd
                fire = {"round": r["i"], "line": line_index[last], "start": pending, "score": None, "from": old, "to": new}
                pending = None
                if cfg.guard and new and same_subject(new, old):
                    blocked.append(fire)
                    continue
                topic = new or old
                last_rewrite = now
                fires.append(fire)
            continue
        body = {
            "model": js.JEV_MODEL,
            "state": {
                "current_topic": topic,
                "earlier_lines": [js._line(l) for l in r["lines"][-12:] if l["id"] not in new_ids],
                "new_lines": [js._line(l) for l in r["lines"] if l["id"] in new_ids],
            },
            "questions": {"beat_break": {"type": "noul", **WORDINGS[cfg.wording]}},
        }
        a = await js._ask(client, key, body, sem)
        if "answers" not in a:
            continue
        jev_tokens += a["usage"]["input_tokens"]
        score = a["answers"]["beat_break"]["noul"]
        if score > cfg.threshold and now - last_rewrite >= cfg.cooldown and cfg.min_seg:
            pending = min(line_index[i] for i in new_ids)
            if line_index[last] - pending + 1 >= cfg.min_seg:
                old = topic
                new, usd = await write_segment_topic(provider, r, line_index, pending)
                writer_usd += usd
                fire = {"round": r["i"], "line": line_index[last], "start": pending, "score": round(score, 2), "from": old, "to": new}
                pending = None
                if cfg.guard and new and same_subject(new, old):
                    blocked.append(fire)
                    continue
                topic = new or old
                last_rewrite = now
                fires.append(fire)
            continue
        if score > cfg.threshold and now - last_rewrite >= cfg.cooldown:
            old = topic
            new, usd = await write_topic(provider, r, cfg.writer, cfg.window, old)
            writer_usd += usd
            fire = {"round": r["i"], "line": line_index[last], "score": round(score, 2), "from": old, "to": new}
            if cfg.guard and new and same_subject(new, old):
                blocked.append(fire)
                continue
            topic = new or old
            last_rewrite = now
            fires.append(fire)
    return {"config": cfg.label, "fires": fires, "blocked": blocked, "writer_usd": writer_usd, "jev_tokens": jev_tokens}


def score(fire_lines: list[int], bounds: list[int], tol: int = TOLERANCE_LINES) -> tuple[int, int, int]:
    """(caught boundaries, false fires, missed boundaries)."""
    used: set[int] = set()
    caught = 0
    for b in bounds:
        hit = next((f for f in fire_lines if f not in used and b <= f <= b + tol), None)
        if hit is not None:
            used.add(hit)
            caught += 1
    return caught, len(fire_lines) - len(used), len(bounds) - caught


async def run_one(run: Path, providers: dict[str, Any], key: str, grid: str = "wording") -> str:
    doc = json.loads((run / "rounds.json").read_text(encoding="utf-8"))
    rounds = doc["rounds"]
    lines = all_lines(rounds)
    line_index = {l["id"]: i for i, l in enumerate(lines)}
    minutes = max(1e-9, (_ts(lines[-1]) - _ts(lines[0])) / 60)
    provider = providers["openrouter"]
    bounds = await reference(run, rounds, provider)
    truth = json.loads((run / "truth.json").read_text(encoding="utf-8"))

    if grid == "replicate":
        base = [
            Config("v1", 0.6, 30.0, "recent"),
            Config("v1", 0.6, 30.0, "recent", guard=True),
            Config("v1", 0.6, 60.0, "recent", guard=True),
            Config("v1", 0.6, 30.0, "break", guard=True),
            Config("v1", 0.6, 30.0, "recent", guard=True, min_seg=4),
        ]
        configs = base * 3
    elif grid == "window":
        configs = [
            Config("v1", 0.6, 60.0, "recent", guard=True),
            Config("v1", 0.6, 60.0, "recent", guard=True, window=12),
            Config("v1", 0.6, 60.0, "recent", guard=True, window=8),
            Config("v1", 0.6, 60.0, "movedon", guard=True, window=12),
            Config("v1", 0.6, 60.0, "movedon", guard=True),
        ]
    elif grid == "segment":
        configs = [
            Config("v1", 0.6, 60.0, "recent", guard=True),
            Config("v1", 0.6, 60.0, "recent", guard=True, min_seg=3),
            Config("v1", 0.6, 60.0, "recent", guard=True, min_seg=4),
            Config("v1", 0.6, 30.0, "recent", guard=True, min_seg=4),
        ]
    elif grid == "writer":
        configs = [
            Config("v1", 0.6, 30.0, "recent"),
            Config("v1", 0.6, 60.0, "recent", guard=True),
            Config("v1", 0.6, 30.0, "break", guard=True),
            Config("v1", 0.6, 60.0, "break", guard=True),
        ]
    elif grid == "guard":
        configs = [
            Config("v1", 0.6, 30.0, "recent"),
            Config("v1", 0.6, 30.0, "recent", guard=True),
            Config("v1", 0.6, 15.0, "recent", guard=True),
            Config("v1", 0.6, 60.0, "recent", guard=True),
            Config("v1", 0.7, 30.0, "recent", guard=True),
        ]
    else:
        configs = [Config(w, t, c, wr) for wr in WRITER_SET for w in WORDINGS for t in THRESHOLDS for c in COOLDOWNS]
    sem = asyncio.Semaphore(16)
    async with httpx.AsyncClient() as client:
        results = await asyncio.gather(
            *(closed_loop(c, rounds, line_index, provider, client, key, sem) for c in configs)
        )
    name = {"guard": "beat_break-guard", "writer": "beat_break-writer", "segment": "beat_break-segment", "window": "beat_break-window", "replicate": "beat_break-replicate"}.get(
        grid, "beat_break-recent"
    )
    (run / f"{name}.json").write_text(json.dumps(results, indent=1), encoding="utf-8")

    # Baseline: the recorded fast lane's own beat_break flags.
    base_fires = [
        max(line_index[i] for i in js._new_ids(r)) for r in rounds if (r["raw"] or {}).get("beat_break")
    ]
    out = [
        f"# Beat-break experiment: {doc['meta']['input']}",
        "",
        f"{len(lines)} lines, {minutes:.0f} min, {len(rounds)} rounds. Reference: {JUDGE} found "
        f"{len(bounds)} topic changes. A change counts as caught when a rewrite fires within "
        f"{TOLERANCE_LINES} lines after it.",
        "",
        f"| config | rewrites | /hour | caught | missed | false | precision | recall | false if {LATE_LINES}-line late catches count |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    rows = [("baseline fast lane", base_fires)] + [(res["config"], [f["line"] for f in res["fires"]]) for res in results]
    for label, fl in rows:
        c, f, m = score(fl, bounds)
        prec = c / (c + f) if c + f else 0.0
        rec = c / len(bounds) if bounds else 0.0
        late_false = score(fl, bounds, LATE_LINES)[1]
        out.append(
            f"| {label} | {len(fl)} | {len(fl) / minutes * 60:.0f} | {c} | {m} | {f} | {prec:.0%} | {rec:.0%} | {late_false} |"
        )
    out += ["", "## Reference segments", ""]
    out += [f"- L{int(s['start'].lstrip('L'))}: {s['label']}" for s in truth["segments"]]
    report = "\n".join(out) + "\n"
    (run / f"{name}.md").write_text(report, encoding="utf-8")
    return report


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("runs", nargs="+")
    ap.add_argument("--config", default="config/config.yaml")
    ap.add_argument("--yes-send-transcript", action="store_true")
    ap.add_argument("--grid", choices=("wording", "guard", "writer", "segment", "window", "replicate"), default="wording")
    args = ap.parse_args()
    cfg = load_config(args.config)
    if not (cfg.brain.cloud_transcript_consent or args.yes_send_transcript):
        sys.exit("Refusing to send transcript text to cloud models without --yes-send-transcript.")
    key = os.environ.get("TYPESAFE_API_KEY")
    if not key:
        sys.exit("TYPESAFE_API_KEY is not set.")
    async with httpx.AsyncClient(timeout=120) as client:
        providers = build_providers(cfg.brain, client=client)
        try:
            for run in args.runs:
                print(await run_one(Path(run), providers, key, args.grid))
        finally:
            for p in providers.values():
                await p.aclose()


if __name__ == "__main__":
    asyncio.run(main())
