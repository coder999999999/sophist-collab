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
    stays tight — speaker + text + ISO timestamp is enough for the LLM to
    quote and order things correctly."""

    speaker: str
    text: str
    ts: str


@dataclass(frozen=True, slots=True)
class Summary:
    now: str
    recent_bullets: tuple[str, ...]

    def to_payload(self) -> dict:
        return {"now": self.now, "recent_bullets": list(self.recent_bullets)}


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
