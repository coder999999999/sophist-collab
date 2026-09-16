"""LLM judge for bench runs.

Per play: grounded / useful / non_redundant, 1-5.
Per topic line: accuracy, 1-5, against the lines just before it.

Items are batched (a few plays or ~10 topics per call) with a strict JSON
schema. Parsing is tolerant: unknown ids, missing fields, out-of-range or
non-numeric scores are dropped rather than guessed, a failed batch is
retried once, and anything still unscored is simply reported as such.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import structlog

from ..collab.providers import LLMProvider

logger = structlog.get_logger(__name__)

PLAY_FIELDS: tuple[str, ...] = ("grounded", "useful", "non_redundant")
TOPIC_FIELDS: tuple[str, ...] = ("accuracy",)

PLAY_BATCH = 6
TOPIC_BATCH = 10

JUDGE_PLAYS_SYSTEM = """You grade suggestions ("plays") that a live-conversation assistant showed its user while they talked. Each ITEM shows the play, the transcript around it, the goal, the conversation mode and plays shown earlier. Reply with JSON only.

For every item give integer scores from 1 to 5:
grounded: 5 = the quoted words really say what the play relies on, and the play invents no facts, numbers or history (facts attributed to a named source such as wikipedia are fine if plausible for that source); 3 = loosely connected; 1 = the quote doesn't support it or it makes things up.
useful: 5 = the user would clearly be glad to see this right now, given the GOAL and MODE; 3 = fine but forgettable; 1 = noise, obvious, off-topic or unhelpful.
non_redundant: 5 = new compared to EARLIER PLAYS and to what the line already says; 1 = repeats an earlier play or just restates the line.

Be strict; 3 is average. Return every item id exactly once."""

JUDGE_TOPICS_SYSTEM = """You grade the one-line topic label a live-conversation assistant showed while people talked. Each ITEM shows the label and the transcript lines just before it was shown. Reply with JSON only.

For every item give an integer score from 1 to 5:
accuracy: 5 = names concretely and correctly what those lines are discussing right now (names, decisions, numbers); 3 = right but vague or slightly stale; 1 = wrong, generic ("the speakers are talking") or about something else.

Be strict; 3 is average. Return every item id exactly once."""


def _schema(key: str, fields: Sequence[str]) -> dict[str, Any]:
    props: dict[str, Any] = {"id": {"type": "string"}}
    for f in fields:
        props[f] = {"type": "integer", "minimum": 1, "maximum": 5}
    return {
        "type": "object",
        "properties": {
            key: {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": props,
                    "required": ["id", *fields],
                    "additionalProperties": False,
                },
            }
        },
        "required": [key],
        "additionalProperties": False,
    }


def _score(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        n = value
    elif isinstance(value, float) and value.is_integer():
        n = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        n = int(value.strip())
    else:
        return None
    return n if 1 <= n <= 5 else None


def parse_scores(
    data: dict[str, Any] | None,
    key: str,
    expected_ids: Sequence[str],
    fields: Sequence[str],
) -> dict[str, dict[str, int]]:
    """Scores per expected id. Items with an unknown id, or with no valid
    field at all, are dropped; invalid individual fields are dropped."""
    if not isinstance(data, dict):
        return {}
    items = data.get(key)
    if not isinstance(items, list):
        # Some models answer with a bare list under another key.
        lists = [v for v in data.values() if isinstance(v, list)]
        items = lists[0] if len(lists) == 1 else []
    expected = set(expected_ids)
    out: dict[str, dict[str, int]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "").strip()
        if item_id not in expected or item_id in out:
            continue
        scores = {f: s for f in fields if (s := _score(item.get(f))) is not None}
        if scores:
            out[item_id] = scores
    return out


@dataclass(slots=True)
class TranscriptLine:
    id: str
    speaker: str
    text: str


@dataclass
class JudgeStats:
    calls: int = 0
    failed_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    total_ms: float = 0.0
    unscored: int = 0
    errors: list[str] = field(default_factory=list)


def _window(lines: Sequence[TranscriptLine], anchor_id: str | None, before: int, after: int) -> str:
    idx = next((i for i, line in enumerate(lines) if line.id == anchor_id), None)
    if idx is None:
        chunk, idx_rel = list(lines[-before:]), None
    else:
        start = max(0, idx - before)
        chunk, idx_rel = list(lines[start : idx + after + 1]), idx - start
    return "\n".join(
        f"[{line.id}] {line.speaker}: {line.text}{'   <ANCHOR' if i == idx_rel else ''}"
        for i, line in enumerate(chunk)
    )


def render_play_item(
    play: dict[str, Any],
    lines: Sequence[TranscriptLine],
    *,
    mode: str,
    earlier_titles: Sequence[str],
    tap_action: str | None = None,
) -> str:
    origin = f"tap ({tap_action})" if tap_action else str(play.get("origin") or "auto")
    parts = [
        f"### ITEM {play['id']}",
        f"KIND: {play.get('kind')} · lane {play.get('lane')} · origin {origin} · mode {mode}",
        f"SHOWN: {play.get('title') or ''}",
    ]
    if play.get("body"):
        parts.append(f"BODY: {str(play['body'])[:600]}")
    parts.append(f'QUOTE IT RELIES ON: "{play.get("quote") or ""}"')
    if play.get("source") and play.get("source") != "model":
        extra = f" · verdict {play['verdict']}" if play.get("verdict") else ""
        parts.append(f"SOURCE: {play['source']} {play.get('url') or ''}{extra}".rstrip())
    titles = [t for t in earlier_titles if t][-6:]
    parts.append("EARLIER PLAYS: " + (" | ".join(titles) if titles else "(none)"))
    parts.append("TRANSCRIPT AROUND IT:\n" + _window(lines, play.get("anchor_utterance_id"), 10, 2))
    return "\n".join(parts)


def render_topic_item(item_id: str, topic: dict[str, Any], lines: Sequence[TranscriptLine]) -> str:
    return "\n".join(
        [
            f"### ITEM {item_id}",
            f"LABEL: {topic.get('topic') or ''} (mode {topic.get('mode') or 'unknown'})",
            "LINES BEFORE IT:\n" + _window(lines, topic.get("anchor_utterance_id"), 12, 0),
        ]
    )


class Judge:
    def __init__(
        self,
        provider: LLMProvider,
        model: str,
        *,
        play_batch: int = PLAY_BATCH,
        topic_batch: int = TOPIC_BATCH,
        max_tokens_per_item: int = 48,
    ) -> None:
        self.provider = provider
        self.model = model
        self.play_batch = max(1, play_batch)
        self.topic_batch = max(1, topic_batch)
        self.max_tokens_per_item = max_tokens_per_item
        self.stats = JudgeStats()

    @property
    def label(self) -> str:
        return self.model if self.provider.id == "ollama" else f"{self.provider.id}:{self.model}"

    async def score_plays(
        self,
        items: Sequence[tuple[str, str]],
        *,
        goal: str,
        on_batch: Callable[[int], None] | None = None,
    ) -> dict[str, dict[str, int]]:
        """items: (play_id, rendered item). Returns scores per play id."""
        header = f"GOAL: {goal or '(none given)'}\n\n"
        return await self._score_all(
            items, JUDGE_PLAYS_SYSTEM, "plays", PLAY_FIELDS, self.play_batch, header, on_batch
        )

    async def score_topics(
        self,
        items: Sequence[tuple[str, str]],
        *,
        on_batch: Callable[[int], None] | None = None,
    ) -> dict[str, dict[str, int]]:
        return await self._score_all(
            items, JUDGE_TOPICS_SYSTEM, "topics", TOPIC_FIELDS, self.topic_batch, "", on_batch
        )

    async def _score_all(
        self,
        items: Sequence[tuple[str, str]],
        system: str,
        key: str,
        fields: Sequence[str],
        size: int,
        header: str,
        on_batch: Callable[[int], None] | None,
    ) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for start in range(0, len(items), size):
            batch = items[start : start + size]
            out.update(await self._batch(batch, system, key, fields, header))
            if on_batch is not None:
                on_batch(len(batch))
        self.stats.unscored += sum(1 for item_id, _ in items if item_id not in out)
        return out

    async def _batch(
        self,
        batch: Sequence[tuple[str, str]],
        system: str,
        key: str,
        fields: Sequence[str],
        header: str,
    ) -> dict[str, dict[str, int]]:
        ids = [item_id for item_id, _ in batch]
        user = f"{header}Score these {len(batch)} items (ids: {', '.join(ids)}).\n\n" + "\n\n".join(
            text for _, text in batch
        )
        scores: dict[str, dict[str, int]] = {}
        for _attempt in range(2):
            pending = [i for i in ids if i not in scores]
            if not pending:
                break
            result = await self.provider.complete_json(
                model=self.model,
                system=system,
                user=user,
                schema=_schema(key, fields),
                schema_name=f"judge_{key}",
                max_tokens=64 + self.max_tokens_per_item * len(batch),
                temperature=0.0,
            )
            u = result.usage
            self.stats.calls += 1
            self.stats.input_tokens += u.input_tokens
            self.stats.output_tokens += u.output_tokens
            self.stats.cost_usd += u.cost_usd
            self.stats.total_ms += u.total_ms
            if result.data is None:
                self.stats.failed_calls += 1
                self.stats.errors.append(u.error or "no JSON reply")
                logger.warning("bench.judge.call_failed", error=u.error, items=len(batch))
                continue
            got = parse_scores(result.data, key, pending, fields)
            scores.update(got)
            if len(got) < len(pending):
                logger.info("bench.judge.partial_batch", expected=len(pending), got=len(got))
        return scores
