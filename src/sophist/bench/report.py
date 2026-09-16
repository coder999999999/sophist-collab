"""Bench math + output: per-combo stats, the recommendation, the rich
terminal table, bench/<ts>/report.md and results.json."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from rich.table import Table

from ..event_bus import Topics
from .replay import BenchEvent, ComboResult

# A combo is "acceptable" when its judged quality reaches this (1-5 scale)
# and at most this share of its fast-lane calls failed.
ACCEPTABLE_QUALITY = 3.5
MAX_FAST_FAILURE_RATE = 0.2


def percentile(values: Sequence[float], q: float) -> float | None:
    """Linear-interpolation percentile (numpy's default). None when empty."""
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return float(s[0])
    pos = min(max(q, 0.0), 1.0) * (len(s) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(s) - 1)
    return float(s[lo] + (s[hi] - s[lo]) * (pos - lo))


def cost_per_hour(cost_usd: float, duration_seconds: float) -> float | None:
    """Extrapolate a run's dollars to one hour of conversation."""
    if duration_seconds <= 0:
        return None
    return cost_usd * 3600.0 / duration_seconds


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


@dataclass
class ComboStats:
    combo: str
    fast: str
    deep: str
    duration_s: float
    topic_lock_s: float | None = None
    fast_p50_ms: float | None = None
    fast_p95_ms: float | None = None
    deep_p50_ms: float | None = None
    deep_p95_ms: float | None = None
    fast_calls: int = 0
    fast_failed: int = 0
    deep_calls: int = 0
    deep_failed: int = 0
    rounds: int = 0
    topics: int = 0
    plays_auto: int = 0
    plays_tap: int = 0
    taps_requested: int = 0
    taps_ok: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    cost_per_hour: float | None = None
    grounded: float | None = None
    useful: float | None = None
    non_redundant: float | None = None
    topic_accuracy: float | None = None
    quality: float | None = None
    judged_plays: int = 0
    judged_topics: int = 0
    agree_pct: float | None = None
    agree_n: int = 0
    interrupted: bool = False
    wall_seconds: float = 0.0

    @property
    def plays(self) -> int:
        return self.plays_auto + self.plays_tap

    @property
    def fast_failure_rate(self) -> float:
        return self.fast_failed / self.fast_calls if self.fast_calls else 1.0


def topic_items(result: ComboResult, max_items: int) -> list[tuple[str, BenchEvent]]:
    """Distinct consecutive topic lines, evenly sampled down to max_items
    (always keeping the first). Ids t1..tN follow publish order."""
    distinct: list[BenchEvent] = []
    last = None
    for ev in result.of(Topics.COLLAB_TOPIC):
        text = str(ev.payload.get("topic") or "")
        if text and text != last:
            distinct.append(ev)
        last = text
    numbered = [(f"t{i + 1}", ev) for i, ev in enumerate(distinct)]
    if len(numbered) <= max_items:
        return numbered
    step = (len(numbered) - 1) / max(1, max_items - 1)
    picks = sorted({round(i * step) for i in range(max_items)})
    return [numbered[i] for i in picks]


def mode_at(result: ComboResult, t: float) -> str:
    mode = "unknown"
    for ev in result.of(Topics.COLLAB_TOPIC):
        if ev.t > t:
            break
        mode = str(ev.payload.get("mode") or mode)
    return mode


def vote_agreement(
    plays: Sequence[dict[str, Any]],
    play_scores: dict[str, dict[str, int]],
    votes: dict[str, dict[str, Any]],
) -> tuple[float | None, int]:
    """Judge vs. human: a play counts as agreeing when (useful ≥ 3) matches
    the user's up/down vote on a recorded play with the same anchor line and
    kind. Returns (agreement %, matched plays)."""
    by_anchor: dict[tuple[str, str], str] = {}
    for v in votes.values():
        snap = v.get("play") or {}
        if snap.get("anchor_utterance_id") and snap.get("kind"):
            by_anchor[(str(snap["anchor_utterance_id"]), str(snap["kind"]))] = str(v["vote"])
    agree = total = 0
    for p in plays:
        vote = by_anchor.get((str(p.get("anchor_utterance_id")), str(p.get("kind"))))
        useful = play_scores.get(str(p.get("id")), {}).get("useful")
        if vote is None or useful is None:
            continue
        total += 1
        agree += int((useful >= 3) == (vote == "up"))
    return (100.0 * agree / total if total else None), total


def compute_stats(
    result: ComboResult,
    *,
    duration_s: float,
    play_scores: dict[str, dict[str, int]] | None = None,
    topic_scores: dict[str, dict[str, int]] | None = None,
    votes: dict[str, dict[str, Any]] | None = None,
) -> ComboStats:
    combo = result.combo
    s = ComboStats(combo=combo.label, fast=str(combo.fast), deep=str(combo.deep), duration_s=duration_s)
    calls = [e.payload for e in result.of(Topics.BRAIN_CALL)]
    fast_ok = [float(c["total_ms"]) for c in calls if c.get("lane") == "fast" and c.get("ok")]
    deep_ok = [float(c["total_ms"]) for c in calls if c.get("lane") == "deep" and c.get("ok")]
    s.fast_calls = sum(1 for c in calls if c.get("lane") == "fast")
    s.deep_calls = sum(1 for c in calls if c.get("lane") == "deep")
    s.fast_failed = s.fast_calls - len(fast_ok)
    s.deep_failed = s.deep_calls - len(deep_ok)
    s.fast_p50_ms, s.fast_p95_ms = percentile(fast_ok, 0.5), percentile(fast_ok, 0.95)
    s.deep_p50_ms, s.deep_p95_ms = percentile(deep_ok, 0.5), percentile(deep_ok, 0.95)
    s.input_tokens = sum(int(c.get("input_tokens") or 0) for c in calls)
    s.output_tokens = sum(int(c.get("output_tokens") or 0) for c in calls)
    s.cost_usd = sum(float(c.get("cost_usd") or 0.0) for c in calls)
    s.cost_per_hour = cost_per_hour(s.cost_usd, duration_s)

    topics = result.of(Topics.COLLAB_TOPIC)
    s.topics = len(topics)
    s.topic_lock_s = topics[0].t if topics else None
    plays = [e.payload for e in result.of(Topics.COLLAB_PLAY)]
    s.plays_tap = sum(1 for p in plays if p.get("origin") == "tap")
    s.plays_auto = len(plays) - s.plays_tap
    s.rounds = result.rounds_run
    s.taps_requested = len(result.taps)
    done = {
        e.payload.get("request_id")
        for e in result.of(Topics.BRAIN_ACT_STATE)
        if e.payload.get("state") == "done"
    }
    s.taps_ok = sum(1 for t in result.taps if t["request_id"] in done)
    s.interrupted = result.interrupted
    s.wall_seconds = result.wall_seconds

    play_scores = play_scores or {}
    topic_scores = topic_scores or {}
    judged = [play_scores[str(p["id"])] for p in plays if str(p.get("id")) in play_scores]
    s.judged_plays = len(judged)
    s.grounded = _mean([j["grounded"] for j in judged if "grounded" in j])
    s.useful = _mean([j["useful"] for j in judged if "useful" in j])
    s.non_redundant = _mean([j["non_redundant"] for j in judged if "non_redundant" in j])
    acc = [v["accuracy"] for v in topic_scores.values() if "accuracy" in v]
    s.judged_topics = len(acc)
    s.topic_accuracy = _mean(acc)
    parts = [x for x in (s.topic_accuracy, s.grounded, s.useful) if x is not None]
    s.quality = _mean(parts)
    if votes:
        s.agree_pct, s.agree_n = vote_agreement(plays, play_scores, votes)
    return s


# ── Recommendation ────────────────────────────────────────────────────────


@dataclass
class Recommendation:
    fastest_acceptable: str | None = None
    best_quality: str | None = None
    best_value: str | None = None
    line: str = ""
    notes: list[str] = field(default_factory=list)


def _secs(ms: float | None) -> str:
    if ms is None:
        return "—"
    return f"{ms / 1000:.2f}s" if ms < 1000 else f"{ms / 1000:.1f}s"


def _usd(v: float | None) -> str:
    if v is None:
        return "—"
    if v == 0:
        return "$0"
    return f"${v:.4f}" if v < 0.01 else f"${v:.2f}"


def recommend(stats: Sequence[ComboStats]) -> Recommendation:
    rec = Recommendation()
    healthy = [
        s
        for s in stats
        if not s.interrupted and s.fast_calls and s.fast_failure_rate <= MAX_FAST_FAILURE_RATE and s.topic_lock_s is not None
    ]
    if not healthy:
        rec.line = "No recommendation: no combo finished with a working fast lane (see the Fail column)."
        return rec
    judged = any(s.quality is not None for s in healthy)
    inf = float("inf")
    acceptable = [s for s in healthy if s.quality is None or s.quality >= ACCEPTABLE_QUALITY]

    parts: list[str] = []
    if acceptable:
        fastest = min(acceptable, key=lambda s: (s.fast_p50_ms or inf, s.topic_lock_s or inf))
        rec.fastest_acceptable = fastest.combo
        parts.append(f"fastest acceptable: {fastest.combo} (fast p50 {_secs(fastest.fast_p50_ms)})")
    else:
        rec.notes.append(f"No combo reached quality {ACCEPTABLE_QUALITY}/5.")
    if judged:
        best = max(
            (s for s in healthy if s.quality is not None),
            key=lambda s: (round(s.quality or 0, 2), -(s.fast_p50_ms or inf)),
        )
        rec.best_quality = best.combo
        parts.append(f"best quality: {best.combo} ({best.quality:.1f}/5)")
    pool = acceptable or healthy
    value = min(
        pool,
        key=lambda s: (round(s.cost_per_hour or 0.0, 4), -(s.quality or 0.0), s.fast_p50_ms or inf),
    )
    rec.best_value = value.combo
    q = f", {value.quality:.1f}/5" if value.quality is not None else ""
    parts.append(f"best value: {value.combo} ({_usd(value.cost_per_hour)}/h{q})")
    if not judged:
        rec.notes.append("Quality wasn't judged (--no-judge), so 'acceptable' only means the fast lane worked.")
    rec.line = "Recommendation: " + " · ".join(parts)
    return rec


# ── Rendering ─────────────────────────────────────────────────────────────


def _score(v: float | None) -> str:
    return "—" if v is None else f"{v:.1f}"


def _pair(a: float | None, b: float | None) -> str:
    if a is None:
        return "—"
    return f"{_secs(a).rstrip('s')} / {_secs(b if b is not None else a)}"


COLUMNS: tuple[str, ...] = (
    "Fast lane",
    "Deep lane",
    "Topic lock",
    "Fast p50/p95",
    "Deep p50/p95",
    "Plays (tap)",
    "Grounded",
    "Useful",
    "Topic acc",
    "Fail",
    "$ total",
    "$ / hour",
    "Agree",
)


def row_cells(s: ComboStats) -> list[str]:
    fails = s.fast_failed + s.deep_failed
    taps = f" ({s.plays_tap}/{s.taps_requested})" if s.taps_requested else ""
    return [
        s.fast.removeprefix("ollama:") + (" (partial)" if s.interrupted else ""),
        s.deep.removeprefix("ollama:"),
        "—" if s.topic_lock_s is None else f"{s.topic_lock_s:.1f}s",
        _pair(s.fast_p50_ms, s.fast_p95_ms),
        _pair(s.deep_p50_ms, s.deep_p95_ms),
        f"{s.plays}{taps}",
        _score(s.grounded),
        _score(s.useful),
        _score(s.topic_accuracy),
        f"{fails}/{s.fast_calls + s.deep_calls}",
        _usd(s.cost_usd),
        _usd(s.cost_per_hour),
        "—" if s.agree_pct is None else f"{s.agree_pct:.0f}% (n={s.agree_n})",
    ]


def render_table(stats: Sequence[ComboStats], title: str = "sophist bench") -> Table:
    table = Table(title=title, header_style="bold", show_lines=False)
    for col in COLUMNS:
        if col in ("Fast lane", "Deep lane"):
            table.add_column(col, justify="left", overflow="fold")
        else:
            table.add_column(col, justify="right", no_wrap=True)
    for s in stats:
        table.add_row(*row_cells(s))
    return table


def markdown_table(stats: Sequence[ComboStats]) -> str:
    out = ["| " + " | ".join(COLUMNS) + " |", "|" + "|".join("---" for _ in COLUMNS) + "|"]
    for s in stats:
        out.append("| " + " | ".join(c.replace("|", "\\|") for c in row_cells(s)) + " |")
    return "\n".join(out)


def render_markdown(
    *,
    meta: dict[str, Any],
    stats: Sequence[ComboStats],
    rec: Recommendation,
    details: Sequence[dict[str, Any]],
) -> str:
    lines = [
        f"# sophist bench · {meta['started_at']}",
        "",
        f"- Input: {meta['input']} ({meta['utterances']} lines, {meta['duration_s'] / 60:.1f} min, "
        f"speakers: {', '.join(meta['speakers'])})",
        f"- Goal: {meta['goal'] or '(none)'}",
        f"- Speed: {meta['speed']} · taps: {meta['taps']} · sources: {', '.join(meta['sources']) or 'none'}",
        f"- Judge: {meta['judge'] or 'off'}",
    ]
    if meta.get("judge_vs_votes"):
        lines.append(f"- {meta['judge_vs_votes']}")
    if meta.get("interrupted"):
        lines.append("- **Interrupted (Ctrl+C): partial results.**")
    lines += ["", markdown_table(stats), "", f"**{rec.line}**", ""]
    lines += [f"_{n}_" for n in rec.notes]
    lines += [
        "",
        "Topic lock = conversation seconds from the first line to the first topic. "
        "Latencies are wall time per LLM call. $ / hour extrapolates this run's cost to an hour of conversation. "
        "Grounded / Useful are 1-5 judge averages over plays; Topic acc over topic lines. "
        "Agree = judge usefulness vs. your recorded up/down votes on matching plays.",
        "",
    ]
    for d in details:
        lines.append(f"## {d['combo']}")
        lines.append("")
        if d["topics"]:
            lines.append("Topics (changes only):")
            previous = None
            for t in d["topics"]:
                if t["topic"] == previous:
                    continue
                previous = t["topic"]
                acc = f" · accuracy {t['accuracy']}" if t.get("accuracy") is not None else ""
                lines.append(f"- `{t['t']:.0f}s` {t['topic']} ({t['mode']}){acc}")
            lines.append("")
        if d["plays"]:
            lines.append("Plays:")
            for p in d["plays"]:
                sc = p.get("scores") or {}
                score = " · ".join(f"{k} {v}" for k, v in sc.items())
                quote = f' — "{p["quote"]}"' if p.get("quote") else ""
                lines.append(
                    f"- `{p['t']:.0f}s` **{p['kind']}** ({p['lane']}, {p['origin']}) {p['title']}{quote}"
                    + (f" · {score}" if score else "")
                )
            lines.append("")
        if d.get("tap_errors"):
            lines.append("Tap errors: " + "; ".join(d["tap_errors"]))
            lines.append("")
    return "\n".join(lines)


def write_report(out_dir: Path, markdown: str, results: dict[str, Any]) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    md = out_dir / "report.md"
    js = out_dir / "results.json"
    md.write_text(markdown, encoding="utf-8")
    js.write_text(json.dumps(results, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    return md, js


def stats_dict(s: ComboStats) -> dict[str, Any]:
    d = asdict(s)
    d["plays"] = s.plays
    return d


# ── Dry run ───────────────────────────────────────────────────────────────


@dataclass
class DryRunEstimate:
    combo: str
    fast: str
    deep: str
    rounds: int
    fast_input_tokens: int
    fast_output_tokens: int
    deep_calls: int
    deep_input_tokens: int
    deep_output_tokens: int
    cost_usd: float | None
    cost_per_hour: float | None
    unpriced: list[str] = field(default_factory=list)


def _k(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def render_dry_run_table(rows: Sequence[DryRunEstimate]) -> Table:
    table = Table(title="sophist bench --dry-run (estimates, no model called)", header_style="bold")
    for col in ("Fast lane", "Deep lane", "Rounds", "Fast tok in/out", "Deep calls", "Deep tok in/out", "Est. $", "$ / hour"):
        if "lane" in col:
            table.add_column(col, justify="left", overflow="fold")
        else:
            table.add_column(col, justify="right", no_wrap=True)
    for r in rows:
        est = "unpriced" if r.cost_usd is None else _usd(r.cost_usd)
        per_h = "unpriced" if r.cost_per_hour is None else _usd(r.cost_per_hour)
        table.add_row(
            r.fast.removeprefix("ollama:"),
            r.deep.removeprefix("ollama:"),
            str(r.rounds),
            f"{_k(r.fast_input_tokens)}/{_k(r.fast_output_tokens)}",
            str(r.deep_calls),
            f"{_k(r.deep_input_tokens)}/{_k(r.deep_output_tokens)}",
            est,
            per_h,
        )
    return table
