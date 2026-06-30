"""Ollama wrapper for the collab brain.

Thin async wrapper over Ollama's /api/chat. Phase 1 only needs `summarize` —
tool-use for lookups (Phase 2) and the argue/suggestion calls (Phase 3-4)
will add more entry points but reuse the same `_chat_json` plumbing.

Structured output via Ollama's `format: "json"` mode — the model is asked
to return JSON matching a known schema, and we parse + validate before
publishing. If parsing fails we log and skip the round; the next interval
gets another shot.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from ..config import LLMConfig
from .goal import Goal

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class BufferedLine:
    """One utterance as the summarizer sees it. Kept minimal so the prompt
    stays tight — id + speaker + text is enough for the LLM to quote,
    order things correctly, and reference an anchor by ID."""

    id: str
    speaker: str
    text: str
    ts: str


@dataclass(frozen=True, slots=True)
class Summary:
    now: str
    recent_bullets: tuple[str, ...]

    def to_payload(self) -> dict:
        return {"now": self.now, "recent_bullets": list(self.recent_bullets)}


@dataclass(frozen=True, slots=True)
class LookupRequest:
    """One thing the LLM decided is worth a lookup, with its anchor."""

    query: str
    source: str  # "notes" | "web" | "wikipedia"
    anchor_utterance_id: str
    trigger_text: str  # short quote/phrase that triggered this


@dataclass(frozen=True, slots=True)
class Suggestion:
    """A soft 'you could ask / mention / clarify' nudge, anchored to a
    real utterance and grounded in a quote."""

    kind: str  # "ask_about" | "mention" | "clarify"
    text: str  # the suggestion itself, phrased as "you could ..."
    anchor_utterance_id: str
    quote: str  # short exact quote that grounds the suggestion

    def to_payload(self) -> dict:
        return {
            "kind": self.kind,
            "text": self.text,
            "anchor_utterance_id": self.anchor_utterance_id,
            "quote": self.quote,
        }


_SUMMARY_SYSTEM = """You are a quiet co-pilot listening to a live conversation.
Your job: produce a tight recap so the user can catch up if they zone out.

Rules:
- Be neutral. Don't take sides, don't editorialize.
- Quote, don't paraphrase. Bullets should pull short, exact phrases from
  the transcript and attribute them to the speaker who said them.
- "now" is ONE sentence describing what's being discussed right this
  moment. Use present tense ("X and Y are debating Z").
- "recent_bullets" is 2-4 short bullets, each ~12 words max, summarizing
  the last minute or so. Prefer direct quotes.
- If the goal mentions something the user should track, weight the recap
  toward those threads — but still neutrally.
- Output ONLY valid JSON matching the schema. No prose outside the JSON.
"""

_SUMMARY_SCHEMA_HINT = """Schema:
{
  "now": "<one sentence>",
  "recent_bullets": ["<bullet 1>", "<bullet 2>", ...]
}"""


_LOOKUP_SYSTEM = """You are a quiet co-pilot deciding what to look up so
the user can keep up with a live conversation.

Rules:
- Output 0-2 lookups per round. Most rounds should be empty — only fire
  when a reference is genuinely worth context the user might not have.
- Trigger categories:
  * a proper-noun person/project/company that hasn't been introduced
  * an acronym or jargon used as if known
  * a specific factual claim worth verifying ("we lost 30% of users",
    "the deadline is Friday")
  * a doc/ticket/decision/date someone references
  * an explicit question with a look-up-able answer
- Pick the BEST source for each:
  * "notes"     — internal/personal references the user likely has
                  written about (projects, people they work with, past
                  decisions). Use this aggressively when the goal
                  mentions an internal context.
  * "web"       — recent events, news, current company status
  * "wikipedia" — established proper nouns, technical concepts
- Each lookup MUST cite the `id` of the utterance that triggered it.
  This anchors the resulting card in the UI. Use only IDs you see in
  the transcript.
- The `query` should be 1-6 words — what you'd type in a search box.
- `trigger_text` is a short quote (≤80 chars) of the triggering phrase.
- Output ONLY valid JSON matching the schema. Empty list is fine.
"""

_LOOKUP_SCHEMA_HINT = """Schema:
{
  "lookups": [
    {
      "query": "<1-6 words>",
      "source": "notes" | "web" | "wikipedia",
      "anchor_utterance_id": "<id from transcript>",
      "trigger_text": "<short quote ≤80 chars>"
    }
  ]
}"""


_SUGGESTION_SYSTEM = """You are a quiet co-pilot helping a user
participate in a live conversation. Your job is to surface, at most ONCE
per round, something the user could contribute — a question they could
ask, something they could mention, or a clarification worth raising.

Hard rules:
- Default to EMPTY. If nothing is genuinely worth nudging the user on
  right now, return {"suggestion": null}. Most rounds are empty.
- Phrase the text as "You could ask…", "You could mention…", or "You
  might want to clarify…". Never imperative ("say this"). The user is
  doing the talking; you are a co-pilot, not a coach.
- The suggestion MUST quote (exact phrase, ≤80 chars) something
  recently said in the transcript. Quote-don't-paraphrase is enforced.
- Use the goal to bias toward what would actually help. If the goal
  says "1:1 with manager — surface my recent work", a "you could
  mention X" is preferred over an open-ended question.
- Anchor to the utterance whose quote you're using — its id from
  the transcript.
- Output ONLY valid JSON matching the schema. Empty (suggestion=null)
  is fine and expected on most rounds.

Suggestion kinds:
- "ask_about"  — a question for someone in the conversation
- "mention"    — bring up something relevant the user knows
- "clarify"    — flag ambiguity worth resolving before moving on
"""

_SUGGESTION_SCHEMA_HINT = """Schema:
{
  "suggestion": {
    "kind": "ask_about" | "mention" | "clarify",
    "text": "<You could ... — ≤180 chars>",
    "anchor_utterance_id": "<id from transcript>",
    "quote": "<short exact quote ≤80 chars>"
  } | null
}"""


class CollabLLM:
    def __init__(self, config: LLMConfig, client: httpx.AsyncClient) -> None:
        self._config = config
        self._client = client

    async def summarize(
        self,
        buffer: list[BufferedLine],
        goal: Goal,
    ) -> Summary | None:
        """Ask the LLM for a {now, recent_bullets} structured summary.

        Returns None on any error (network, parse, validation). The caller
        skips the publish and tries again next interval — no per-call retry
        because the next round is cheaper than a stuck loop.
        """
        if not buffer:
            return None
        transcript = "\n".join(f"{l.speaker}: {l.text}" for l in buffer)
        goal_line = goal.text or "(no goal set — neutral summary only)"
        user_msg = (
            f"Goal for this conversation: {goal_line}\n\n"
            f"Recent transcript ({len(buffer)} utterances):\n{transcript}\n\n"
            f"{_SUMMARY_SCHEMA_HINT}"
        )
        try:
            raw = await self._chat_json(
                system=_SUMMARY_SYSTEM,
                user=user_msg,
            )
        except Exception:
            logger.exception("collab.llm.summarize_request_failed")
            return None
        if raw is None:
            return None
        try:
            now = str(raw.get("now") or "").strip()
            bullets_raw = raw.get("recent_bullets") or []
            if not isinstance(bullets_raw, list):
                bullets_raw = []
            bullets = tuple(str(b).strip() for b in bullets_raw if str(b).strip())
        except Exception:
            logger.exception("collab.llm.summarize_parse_failed", raw=raw)
            return None
        if not now and not bullets:
            return None
        return Summary(now=now, recent_bullets=bullets)

    async def evaluate_lookups(
        self,
        buffer: list[BufferedLine],
        goal: Goal,
        enabled_sources: list[str],
    ) -> list[LookupRequest]:
        """Ask the LLM which (if any) references in the buffer warrant a
        lookup. Returns 0-2 LookupRequest items. Returns [] on any error
        — losing one round of triggers is cheaper than blocking the
        pipeline on a parse glitch."""
        if not buffer or not enabled_sources:
            return []
        valid_ids = {l.id for l in buffer}
        transcript = "\n".join(f"[{l.id}] {l.speaker}: {l.text}" for l in buffer)
        goal_line = goal.text or "(no goal set)"
        user_msg = (
            f"Goal: {goal_line}\n"
            f"Available sources: {', '.join(enabled_sources)}\n\n"
            f"Recent transcript (with ids):\n{transcript}\n\n"
            f"{_LOOKUP_SCHEMA_HINT}"
        )
        try:
            raw = await self._chat_json(
                system=_LOOKUP_SYSTEM,
                user=user_msg,
            )
        except Exception:
            logger.exception("collab.llm.lookups_request_failed")
            return []
        if raw is None:
            return []
        items = raw.get("lookups") or []
        if not isinstance(items, list):
            return []
        out: list[LookupRequest] = []
        for item in items[:2]:
            try:
                source = str(item.get("source") or "").strip().lower()
                if source not in enabled_sources:
                    continue
                anchor = str(item.get("anchor_utterance_id") or "").strip()
                if anchor not in valid_ids:
                    # Don't trust hallucinated IDs — bind to the latest line.
                    anchor = buffer[-1].id
                query = str(item.get("query") or "").strip()
                if not query:
                    continue
                trigger_text = str(item.get("trigger_text") or "").strip()[:120]
                out.append(
                    LookupRequest(
                        query=query,
                        source=source,
                        anchor_utterance_id=anchor,
                        trigger_text=trigger_text or query,
                    )
                )
            except Exception:
                logger.exception("collab.llm.lookup_item_parse_failed", item=item)
                continue
        return out

    async def evaluate_suggestion(
        self,
        buffer: list[BufferedLine],
        goal: Goal,
        recent_lookups: list[dict[str, Any]],
    ) -> Suggestion | None:
        """Ask the LLM whether anything in the buffer warrants a soft
        nudge. Returns 0 or 1 Suggestion. None on empty/error.

        `recent_lookups` is a list of recent COLLAB_LOOKUP payloads —
        passed as context so the LLM doesn't suggest looking up what
        was just looked up.
        """
        if not buffer:
            return None
        valid_ids = {l.id for l in buffer}
        transcript = "\n".join(f"[{l.id}] {l.speaker}: {l.text}" for l in buffer)
        goal_line = goal.text or "(no goal set)"
        lookup_lines = ""
        if recent_lookups:
            lookup_lines = "\nRecent lookups already surfaced (don't re-suggest):\n"
            for lk in recent_lookups[-5:]:
                title = lk.get("title") or lk.get("query") or "?"
                src = lk.get("source") or "?"
                lookup_lines += f"- [{src}] {title}\n"
        user_msg = (
            f"Goal: {goal_line}\n"
            f"{lookup_lines}\n"
            f"Recent transcript (with ids):\n{transcript}\n\n"
            f"{_SUGGESTION_SCHEMA_HINT}"
        )
        try:
            raw = await self._chat_json(
                system=_SUGGESTION_SYSTEM,
                user=user_msg,
            )
        except Exception:
            logger.exception("collab.llm.suggestion_request_failed")
            return None
        if raw is None:
            return None
        item = raw.get("suggestion")
        if not item or not isinstance(item, dict):
            return None
        try:
            kind = str(item.get("kind") or "").strip().lower()
            if kind not in ("ask_about", "mention", "clarify"):
                logger.debug("collab.suggestion.bad_kind", kind=kind)
                return None
            text = str(item.get("text") or "").strip()[:240]
            if not text:
                return None
            quote = str(item.get("quote") or "").strip()[:120]
            anchor = str(item.get("anchor_utterance_id") or "").strip()
            if anchor not in valid_ids:
                # Rebind hallucinated anchors to the most recent line so
                # the card still has somewhere to land.
                anchor = buffer[-1].id
            # Lightweight quote-doesn't-paraphrase check: the quote should
            # appear (case-insensitively, whitespace-collapsed) somewhere
            # in the buffer. If it doesn't, skip — fabricated quotes are
            # exactly the failure mode we promised not to ship.
            if quote and not _quote_present(quote, buffer):
                logger.info(
                    "collab.suggestion.fabricated_quote_skipped",
                    quote=quote[:60],
                )
                return None
            return Suggestion(
                kind=kind,
                text=text,
                anchor_utterance_id=anchor,
                quote=quote,
            )
        except Exception:
            logger.exception("collab.llm.suggestion_parse_failed", item=item)
            return None

    async def _chat_json(self, *, system: str, user: str) -> dict[str, Any] | None:
        """Call /api/chat with format=json. Returns the parsed dict or None."""
        cfg = self._config
        body = {
            "model": cfg.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "format": "json",
            "options": {
                "temperature": cfg.temperature,
                "num_ctx": cfg.num_ctx,
                "num_predict": cfg.max_tokens,
            },
        }
        try:
            response = await self._client.post(
                f"{cfg.endpoint}/api/chat",
                json=body,
                timeout=60.0,
            )
            response.raise_for_status()
        except httpx.HTTPError:
            logger.exception("collab.llm.http_failed", endpoint=cfg.endpoint)
            return None
        payload = response.json()
        content = payload.get("message", {}).get("content", "")
        if not content:
            logger.warning("collab.llm.empty_response", payload=payload)
            return None
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            logger.warning(
                "collab.llm.bad_json",
                preview=content[:300],
            )
            return None


def _quote_present(quote: str, buffer: list[BufferedLine]) -> bool:
    """Case-insensitive, whitespace-collapsed substring match against the
    buffer's text. Used to reject suggestions that fabricate the supporting
    quote — the principle is quote-don't-paraphrase, and an unverifiable
    quote breaks the trust contract with the user."""
    norm_quote = " ".join(quote.lower().split())
    if not norm_quote:
        return True  # empty quote is fine — the suggestion just won't have one
    for line in buffer:
        norm_text = " ".join(line.text.lower().split())
        if norm_quote in norm_text:
            return True
    return False
