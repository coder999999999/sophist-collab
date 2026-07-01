"""Argue mode — v0.2. The sharper edge of the co-pilot.

Adds a fourth pass alongside summary, lookup, and soft suggestion. When
the user picks one of `steelman | push_back | devils_advocate`, this
module runs a mode-specific LLM call and publishes the result as a
COLLAB_SUGGESTION with `kind = "argue:<mode>"`. The UI colors the pill
differently so it reads as pointed advice, not a passive nudge.

Same guarantees as the suggestion layer:
- Quote-grounded (I/O-boundary check via _quote_present in llm.py).
- Anchored to a real buffered utterance id.
- Observer-mode aware — only fires if the user has spoken via mic in
  the visible buffer.
- Cooldown-gated via ArgueGate below.

Design note: mode is passed in per call rather than baked into the LLM
class so a single wrapper handles all three modes without duplicated
plumbing. Each mode gets its own system prompt tuned for its lens.
"""

from __future__ import annotations

import time
from typing import Any

import structlog

from .goal import Goal
from .llm import BufferedLine, CollabLLM, Suggestion, _quote_present

logger = structlog.get_logger(__name__)


# ── Per-mode system prompts ─────────────────────────────────────────────────

_STEELMAN_SYSTEM = """You are the user's steelman coach. Your job: when
the user (USER_SPEAKER_NAME) has recently spoken, look at what they said
and surface, at most ONCE per round, either

  (a) a stronger supporting point they could add to sharpen their case,
      grounded in something concrete they already said, OR
  (b) a likely counter-argument from the other participants they should
      anticipate and pre-empt.

Hard rules:
- Default to EMPTY if the user hasn't said anything argument-shaped
  recently, or if their point is already clearly made.
- The `quote` MUST be an exact phrase (≤80 chars) from one of the
  user's OWN lines. Do not steelman based on someone else's line.
- Phrase text as "You could add…", "You could preempt X by
  mentioning…", or "A counter to expect: …". Never imperative.
- Grounded, not fabricated. Do not invent evidence the user hasn't
  hinted at.
- Anchor to the utterance whose quote you're using.
- Output ONLY valid JSON matching the schema. Empty is fine.
"""

_PUSH_BACK_SYSTEM = """You are a skeptic reviewing the last round of a
live conversation. Your job: when another participant (NOT
USER_SPEAKER_NAME) made a claim that could reasonably be pushed back
on, surface, at most ONCE per round, a specific counterpoint the user
could raise.

Push back only when:
- The claim is a testable factual assertion or an unsupported
  generalization ("everyone agrees", "this always works", "we lost
  30% of users").
- One of the RECENT LOOKUPS contradicts or complicates it, OR the
  reasoning has a gap a listener would want the user to name.

Hard rules:
- Default to EMPTY — most claims don't warrant pushback. If in doubt,
  stay silent.
- The `quote` MUST be an exact phrase (≤80 chars) from the OTHER
  participant's line you're pushing back on. Never the user's own line.
- Phrase text as "You could push back — [reason]…" or
  "You could challenge: [specific counter]." Never "argue" or "attack."
- If citing a lookup, name the source ("Wikipedia says X",
  "your notes say Y") — grounded, not vibes.
- Anchor to the utterance whose quote you're using.
- Output ONLY valid JSON matching the schema. Empty is fine.
"""

_DEVILS_ADVOCATE_SYSTEM = """You are pressure-testing the current
conversation for the user. Your job: when a strong assertion has just
been made — by ANY participant, INCLUDING the user — surface, at most
ONCE per round, the strongest opposing angle for the user to consider.

Hard rules:
- Default to EMPTY on rounds without a strong, testable assertion.
  Riffs, questions, and hedged claims don't count.
- The `quote` MUST be an exact phrase (≤80 chars) from the asserting
  line, whoever said it.
- Phrase text as "Have you considered…" or "Devil's advocate:
  [opposing angle]." Never "you should" — this is a lens, not a
  directive.
- Genuinely opposing, not a nitpick. If the assertion is sound and
  well-supported, stay silent.
- Anchor to the utterance whose quote you're using.
- Output ONLY valid JSON matching the schema. Empty is fine.
"""

_ARGUE_SCHEMA_HINT = """Schema:
{
  "suggestion": {
    "kind": "argue",
    "text": "<one sentence, ≤200 chars>",
    "anchor_utterance_id": "<id from transcript>",
    "quote": "<exact quote ≤80 chars>"
  } | null
}"""


_MODE_SYSTEM = {
    "steelman": _STEELMAN_SYSTEM,
    "push_back": _PUSH_BACK_SYSTEM,
    "devils_advocate": _DEVILS_ADVOCATE_SYSTEM,
}


# ── Public entry point ─────────────────────────────────────────────────────


async def evaluate_argue(
    llm: CollabLLM,
    mode: str,
    buffer: list[BufferedLine],
    goal: Goal,
    recent_lookups: list[dict[str, Any]],
    user_speaker_name: str,
) -> Suggestion | None:
    """Run the mode-specific argue call. Returns a Suggestion with
    `kind = "argue:<mode>"` on success, None on empty/error."""
    if mode not in _MODE_SYSTEM:
        return None
    if not buffer:
        return None
    valid_ids = {l.id for l in buffer}
    transcript = "\n".join(f"[{l.id}] {l.speaker}: {l.text}" for l in buffer)
    goal_line = goal.text or "(no goal set)"
    lookup_lines = ""
    if recent_lookups:
        lookup_lines = "\nRecent lookups already surfaced:\n"
        for lk in recent_lookups[-5:]:
            title = lk.get("title") or lk.get("query") or "?"
            src = lk.get("source") or "?"
            body = (lk.get("body") or "")[:200]
            lookup_lines += f"- [{src}] {title}: {body}\n"
    user_msg = (
        f"USER_SPEAKER_NAME: {user_speaker_name}\n"
        f"Goal: {goal_line}\n"
        f"{lookup_lines}\n"
        f"Recent transcript (with ids):\n{transcript}\n\n"
        f"{_ARGUE_SCHEMA_HINT}"
    )
    try:
        raw = await llm._chat_json(  # type: ignore[attr-defined]
            system=_MODE_SYSTEM[mode],
            user=user_msg,
        )
    except Exception:
        logger.exception("collab.argue.request_failed", mode=mode)
        return None
    if raw is None:
        return None
    item = raw.get("suggestion")
    if not item or not isinstance(item, dict):
        return None
    try:
        text = str(item.get("text") or "").strip()[:240]
        if not text:
            return None
        quote = str(item.get("quote") or "").strip()[:120]
        anchor = str(item.get("anchor_utterance_id") or "").strip()
        if anchor not in valid_ids:
            anchor = buffer[-1].id
        if quote and not _quote_present(quote, buffer):
            logger.info(
                "collab.argue.fabricated_quote_skipped",
                mode=mode,
                quote=quote[:60],
            )
            return None
        return Suggestion(
            kind=f"argue:{mode}",
            text=text,
            anchor_utterance_id=anchor,
            quote=quote,
        )
    except Exception:
        logger.exception("collab.argue.parse_failed", mode=mode, item=item)
        return None


# ── Cooldown gate ──────────────────────────────────────────────────────────

# Argue mode is sharper than soft suggestions — the cooldown floor is
# longer so pills don't feel like a hectoring coach. These are shorter
# than the low-verbosity suggestion floor (180s) because the user is
# actively opting in by picking a mode.
_ARGUE_COOLDOWN_SECONDS = 90.0


class ArgueGate:
    """Cooldown for argue-mode publishes. Separate from SuggestionGate
    so argue and soft-suggestion pass independently."""

    def __init__(self) -> None:
        self._last_publish_monotonic: float = 0.0

    def should_call(self, mode: str) -> bool:
        if mode == "off":
            return False
        return time.monotonic() - self._last_publish_monotonic >= _ARGUE_COOLDOWN_SECONDS

    def record_publish(self) -> None:
        self._last_publish_monotonic = time.monotonic()
