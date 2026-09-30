"""Plays, triggers, and the code-level checks that keep them honest.

Quote-don't-paraphrase is enforced here, not hoped for in prompts:
every quote the model returns must be found in a real transcript line
(case, punctuation and whitespace are forgiven; words are not), and every
anchor id must be a real utterance id. The verified quote is replaced by
the exact span from the transcript, so what the UI shows is always a true
substring of what was said.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from .modes import DEFAULT_TONE, FAST_PLAY_KINDS, MODES, TONES

TITLE_MAX = 90
# A fast-lane line the user could say out loud; it is the card's title
# and must survive whole, so it gets more room than a deep-lane headline.
SAY_MAX = 160
WHY_MAX = 80
# The fast lane's running "room notes": who these people are and what
# keeps coming up. Fed back into the next round so a reference from ten
# minutes ago still means something. Kept short so it never crowds the
# transcript.
NOTES_MAX = 280
FAST_TEXT_MAX = 180
QUOTE_MAX = 100


@dataclass(frozen=True, slots=True)
class BufferedLine:
    """One utterance as the brain sees it."""

    id: str
    speaker: str
    text: str
    ts: str = ""
    is_user: bool = False
    speaker_label: str = ""

    @classmethod
    def from_payload(cls, p: dict[str, Any], user_display_name: str = "You") -> BufferedLine | None:
        text = str(p.get("text") or "").strip()
        uid = str(p.get("id") or "").strip()
        if not text or not uid:
            return None
        speaker = str(p.get("display_name") or p.get("speaker_label") or "?")
        if "is_user" in p:
            is_user = bool(p.get("is_user"))
        else:
            # Older publishers without the flag: the mic display name is
            # the best signal we have.
            is_user = p.get("source") == "mic" or speaker == user_display_name
        return cls(
            id=uid,
            speaker=speaker,
            text=text,
            ts=str(p.get("timestamp") or p.get("ts") or ""),
            is_user=is_user,
            speaker_label=str(p.get("speaker_label") or ""),
        )


@dataclass(slots=True)
class Play:
    """A `collab.play` payload (docs/sidekick-contract.md)."""

    id: str
    kind: str
    title: str
    body: str = ""
    quote: str = ""
    anchor_utterance_id: str | None = None
    source: str = "model"
    url: str | None = None
    verdict: str | None = None
    origin: str = "auto"
    request_id: str | None = None
    lane: str = "fast"
    provider: str = ""
    model: str = ""
    latency_ms: int = 0
    cost_usd: float = 0.0
    # Set on `answer` plays: the card this follow-up answers.
    parent_id: str | None = None
    ts: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_payload(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class Trigger:
    kind: str  # "lookup" | "fact_check"
    query: str
    source: str
    quote: str
    anchor_id: str


@dataclass(frozen=True, slots=True)
class PlayCandidate:
    kind: str
    text: str
    quote: str
    anchor_id: str
    # One short reason the line helps right now ("he named the risk, not
    # a number"). Empty for facts and reminders.
    why: str = ""


@dataclass(slots=True)
class FastRound:
    topic: str
    mode: str
    mode_confidence: float
    beat_break: bool
    catchup: list[str]
    triggers: list[Trigger]
    play: PlayCandidate | None
    rejected: list[str] = field(default_factory=list)
    gist: list[str] = field(default_factory=list)
    open_question: str | None = None
    # Rolling room notes (see NOTES_MAX). Empty when the model wrote none.
    notes: str = ""
    # How the room is talking (modes.TONES), detected like mode.
    tone: str = "straight"
    tone_confidence: float = 0.0


# ── Quote matching ─────────────────────────────────────────────────────────

_WORD = re.compile(r"[\w']+")
_SEP = r"[^\w']+"


def _norm_apostrophes(s: str) -> str:
    return s.replace("’", "'").replace("‘", "'")


def find_quote(
    quote: str,
    lines: Sequence[BufferedLine],
    prefer_id: str | None = None,
) -> tuple[BufferedLine, str] | None:
    """Locate `quote` in the transcript. Returns (line, exact span) or None.

    Matching ignores case, punctuation and whitespace between words but
    requires every word, in order, as whole words. The preferred line (the
    model's anchor) is searched first, then newest to oldest.
    """
    quote = strip_line_prefix(quote, lines)
    words = _WORD.findall(_norm_apostrophes(quote).lower())
    if not words:
        return None
    pattern = re.compile(
        r"(?<![\w'])" + _SEP.join(re.escape(w) for w in words) + r"(?![\w'])",
        re.IGNORECASE,
    )
    ordered: list[BufferedLine] = []
    if prefer_id is not None:
        ordered.extend(l for l in lines if l.id == prefer_id)
    ordered.extend(l for l in reversed(lines) if l.id != prefer_id)
    for line in ordered:
        m = pattern.search(_norm_apostrophes(line.text))
        if m:
            # Apostrophe normalisation is length-preserving, so the span
            # indexes the original text exactly.
            return line, line.text[m.start() : m.end()]
    return None


_ID_PREFIX = re.compile(r"^\s*\[[^\]\n]{1,64}\]\s*")
_MARKERS = re.compile(r"\s*(<NEW|\[user\])\s*$")


def strip_line_prefix(quote: str, lines: Sequence[BufferedLine]) -> str:
    """Small models often copy the transcript's line decoration along with
    the words ("[u4] Alice [user]: we tested…"). Strip that decoration —
    it is our formatting, not something anyone said. The words themselves
    are still verified."""
    q = quote.strip().strip('"“”').strip()
    q = _ID_PREFIX.sub("", q)
    for speaker in sorted({l.speaker for l in lines}, key=len, reverse=True):
        for head in (f"{speaker} [user]:", f"{speaker}:"):
            if q.startswith(head):
                q = q[len(head) :]
                break
        else:
            continue
        break
    q = _MARKERS.sub("", q)
    return q.strip().strip('"“”').strip()


def quote_present(quote: str, lines: Sequence[BufferedLine]) -> bool:
    """True when `quote` is empty or appears in the transcript."""
    if not _WORD.findall(quote):
        return True
    return find_quote(quote, lines) is not None


def clip(text: str, limit: int) -> str:
    """Trim to `limit` chars on a word boundary, with an ellipsis."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    sp = cut.rfind(" ")
    if sp > limit // 2:
        cut = cut[:sp]
    return cut.rstrip(" ,;:-") + "…"


def excerpt(text: str, limit: int = 80) -> str:
    """A leading exact substring of `text` (no ellipsis), cut on a word
    boundary — a fallback quote that is always verifiable."""
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    sp = cut.rfind(" ")
    return (cut[:sp] if sp > limit // 3 else cut).rstrip(" ,;:-")


def render_quote_bullet(line: BufferedLine, span: str) -> str:
    return f'{line.speaker}: "{span}"'


# ── Fast-lane schema + validation ──────────────────────────────────────────


def fast_round_schema(sources: Iterable[str]) -> dict[str, Any]:
    """Strict JSON schema for one fast-lane round. Property order is the
    generation order for grammar-constrained local models: cheap fields
    first, the rarely-used play last."""
    source_enum = sorted(set(sources)) or ["web"]
    trigger = {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["lookup", "fact_check"]},
            "query": {"type": "string"},
            "source": {"type": "string", "enum": source_enum},
            "quote": {"type": "string"},
            "anchor_id": {"type": "string"},
        },
        "required": ["kind", "query", "source", "quote", "anchor_id"],
        "additionalProperties": False,
    }
    play = {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": list(FAST_PLAY_KINDS)},
            "text": {"type": "string"},
            "why": {"type": "string"},
            "quote": {"type": "string"},
            "anchor_id": {"type": "string"},
        },
        "required": ["kind", "text", "why", "quote", "anchor_id"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "topic": {"type": "string"},
            "mode": {"type": "string", "enum": list(MODES)},
            "mode_confidence": {"type": "number"},
            "beat_break": {"type": "boolean"},
            "catchup": {"type": "array", "items": {"type": "string"}, "maxItems": 4},
            "gist": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
            "open_question": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "triggers": {"type": "array", "items": trigger, "maxItems": 2},
            "play": {"anyOf": [play, {"type": "null"}]},
            "notes": {"type": "string"},
            "tone": {"type": "string", "enum": list(TONES)},
            "tone_confidence": {"type": "number"},
        },
        "required": [
            "topic", "mode", "mode_confidence", "beat_break", "catchup", "gist", "open_question", "triggers", "play", "notes",
            "tone", "tone_confidence",
        ],
        "additionalProperties": False,
    }


def parse_fast_round(
    raw: dict[str, Any],
    lines: Sequence[BufferedLine],
    *,
    enabled_sources: Iterable[str],
    allowed_kinds: Iterable[str],
    shown_titles: Iterable[str] = (),
) -> FastRound:
    """Validate a fast-lane reply against the transcript. Anything that
    fails a check is dropped (and listed in `rejected` for logs/tests)."""
    rejected: list[str] = []
    ids = {l.id for l in lines}
    sources = set(enabled_sources)
    allowed = set(allowed_kinds)
    titles = [t for t in shown_titles if t]

    topic = clip(str(raw.get("topic") or ""), 200)
    mode = str(raw.get("mode") or "unknown").strip()
    if mode not in MODES:
        rejected.append(f"mode:{mode}")
        mode = "unknown"
    try:
        confidence = float(raw.get("mode_confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = min(1.0, max(0.0, confidence))
    beat_break = raw.get("beat_break") is True

    catchup: list[str] = []
    items = raw.get("catchup")
    for item in (items if isinstance(items, list) else [])[:4]:
        found = find_quote(str(item), lines) if isinstance(item, str) else None
        if found is None:
            rejected.append(f"catchup:{str(item)[:40]}")
            continue
        line, span = found
        bullet = render_quote_bullet(line, excerpt(span, QUOTE_MAX))
        if bullet not in catchup:
            catchup.append(bullet)

    gist = parse_gist(raw.get("gist"), lines, rejected)
    open_question = parse_open_question(raw.get("open_question"), lines, rejected)
    tone, tone_confidence = parse_tone(raw, rejected)

    triggers: list[Trigger] = []
    items = raw.get("triggers")
    for item in (items if isinstance(items, list) else [])[:2]:  # hard cap before validation
        t = _validate_trigger(item, lines, ids, sources)
        if isinstance(t, str):
            rejected.append(t)
        else:
            triggers.append(t)

    play: PlayCandidate | None = None
    item = raw.get("play")
    if isinstance(item, dict):
        p = _validate_play(item, lines, ids, allowed)
        if isinstance(p, str):
            rejected.append(p)
        elif echoes_card(p.text, titles):
            rejected.append("play:echoes_card")
        else:
            play = p

    return FastRound(
        topic=topic,
        mode=mode,
        mode_confidence=round(confidence, 2),
        beat_break=beat_break,
        catchup=catchup,
        triggers=triggers,
        play=play,
        rejected=rejected,
        gist=gist,
        open_question=open_question,
        notes=parse_notes(raw.get("notes")),
        tone=tone,
        tone_confidence=tone_confidence,
    )


def parse_tone(raw: dict[str, Any], rejected: list[str]) -> tuple[str, float]:
    """(tone, confidence). An unknown tone falls back to the default with
    zero confidence so hysteresis never switches on it."""
    tone = str(raw.get("tone") or DEFAULT_TONE).strip()
    if tone not in TONES:
        rejected.append(f"tone:{tone}")
        return DEFAULT_TONE, 0.0
    try:
        confidence = float(raw.get("tone_confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    return tone, round(min(1.0, max(0.0, confidence)), 2)


def parse_notes(raw: Any) -> str:
    """One short paragraph of room notes, whitespace-collapsed and clipped.
    Not grounded against the transcript on purpose: the notes are where the
    model keeps what it knows about a name (a show, a product) alongside
    what was said about it."""
    if not isinstance(raw, str):
        return ""
    return clip(" ".join(raw.split()), NOTES_MAX)


GIST_MAX = 110
_GIST_WHO = re.compile(r"^\s*([^:]{1,24}):\s*(.+)$")


def parse_gist(items: Any, lines: Sequence[BufferedLine], rejected: list[str]) -> list[str]:
    """Short "who is saying what" points for the headline ticker. A point
    may lead with a speaker label ("Speaker A: ..."); the label must be one
    that is in the transcript, so the UI can map it back to a real name."""
    speakers = {l.speaker for l in lines}
    out: list[str] = []
    for item in (items if isinstance(items, list) else [])[:3]:
        text = " ".join(str(item).split()) if isinstance(item, str) else ""
        if not text:
            continue
        m = _GIST_WHO.match(text)
        if m and m.group(1).strip() not in speakers:
            rejected.append(f"gist:{text[:40]}")
            continue
        point = f"{m.group(1).strip()}: {m.group(2).strip()}" if m else text
        point = clip(point, GIST_MAX)
        if point not in out:
            out.append(point)
    return out



OPEN_QUESTION_MAX = 90


def parse_open_question(item: Any, lines: Sequence[BufferedLine], rejected: list[str]) -> str | None:
    """One question someone asked that nobody has answered yet, or None.
    A leading speaker label must be one in the transcript (like gist)."""
    if not isinstance(item, str):
        return None
    text = " ".join(item.split())
    if not text:
        return None
    speakers = {l.speaker for l in lines}
    m = _GIST_WHO.match(text)
    if m and m.group(1).strip() not in speakers:
        rejected.append(f"open_question:{text[:40]}")
        return None
    return clip(text, OPEN_QUESTION_MAX)


_ECHO_WORDS = 5


def echoes_card(text: str, shown_titles: Iterable[str]) -> bool:
    """True when `text` repeats a run of words from a card we already
    showed. Cards are our notes, not the conversation; a play built on
    one ("Recall the earlier note: …") is the model quoting itself."""
    words = _WORD.findall(_norm_apostrophes(text).lower())
    if len(words) < _ECHO_WORDS:
        return False
    haystack = " " + " ".join(words) + " "
    for title in shown_titles:
        tw = _WORD.findall(_norm_apostrophes(title).lower())
        n = min(_ECHO_WORDS, len(tw))
        if n < 3:
            continue
        for i in range(len(tw) - n + 1):
            if " " + " ".join(tw[i : i + n]) + " " in haystack:
                return True
    return False


def _anchor_and_quote(
    item: dict[str, Any], lines: Sequence[BufferedLine], ids: set[str], what: str
) -> tuple[str, str] | str:
    anchor = str(item.get("anchor_id") or "").strip().strip("[]")
    if anchor not in ids:
        return f"{what}:bad_anchor:{anchor[:20]}"
    quote = str(item.get("quote") or "").strip()
    found = find_quote(quote, lines, prefer_id=anchor)
    if found is None:
        return f"{what}:fabricated_quote:{quote[:40]}"
    line, span = found
    if len(span) > QUOTE_MAX:
        span = excerpt(span, QUOTE_MAX)
    # A real quote found on a different real line wins over the model's id.
    return line.id, span


def _validate_trigger(
    item: Any, lines: Sequence[BufferedLine], ids: set[str], sources: set[str]
) -> Trigger | str:
    if not isinstance(item, dict):
        return "trigger:not_object"
    kind = str(item.get("kind") or "").strip()
    if kind not in ("lookup", "fact_check"):
        return f"trigger:bad_kind:{kind}"
    query = " ".join(str(item.get("query") or "").split())[:80]
    if not query:
        return "trigger:empty_query"
    source = str(item.get("source") or "").strip().lower()
    if source not in sources:
        return f"trigger:source_disabled:{source}"
    aq = _anchor_and_quote(item, lines, ids, "trigger")
    if isinstance(aq, str):
        return aq
    return Trigger(kind=kind, query=query, source=source, quote=aq[1], anchor_id=aq[0])


def _validate_play(
    item: dict[str, Any], lines: Sequence[BufferedLine], ids: set[str], allowed: set[str]
) -> PlayCandidate | str:
    kind = str(item.get("kind") or "").strip()
    if kind not in FAST_PLAY_KINDS:
        return f"play:bad_kind:{kind}"
    if kind not in allowed:
        return f"play:kind_not_allowed:{kind}"
    text = clip(str(item.get("text") or ""), FAST_TEXT_MAX)
    if not text:
        return "play:empty_text"
    if not str(item.get("quote") or "").strip():
        return "play:missing_quote"
    aq = _anchor_and_quote(item, lines, ids, "play")
    if isinstance(aq, str):
        return aq
    why = clip(str(item.get("why") or ""), WHY_MAX)
    return PlayCandidate(kind=kind, text=text, quote=aq[1], anchor_id=aq[0], why=why)
