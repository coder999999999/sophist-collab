"""Provider protocol + usage record shared by every LLM backend."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Protocol

from ...config import ModelPrice


@dataclass(frozen=True, slots=True)
class CallUsage:
    """What one LLM call cost. `ok=False` rows still carry timing."""

    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    ttft_ms: float | None = None
    total_ms: float = 0.0
    cost_usd: float = 0.0
    ok: bool = True
    error: str | None = None


@dataclass(frozen=True, slots=True)
class CompletionResult:
    """Parsed JSON (None on any failure), the raw text, and usage."""

    data: dict[str, Any] | None
    raw: str
    usage: CallUsage

    @property
    def ok(self) -> bool:
        return self.usage.ok and self.data is not None


class LLMProvider(Protocol):
    id: str
    label: str
    cloud: bool

    async def complete_json(
        self,
        *,
        model: str,
        system: str,
        user: str,
        schema: dict[str, Any],
        schema_name: str,
        max_tokens: int,
        temperature: float,
    ) -> CompletionResult: ...

    async def list_models(self) -> list[str]: ...

    def availability(self) -> tuple[bool, str | None]:
        """(available, one-line actionable reason when not)."""
        ...

    async def aclose(self) -> None: ...


def cost_for(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    prices: dict[str, ModelPrice],
) -> float | None:
    """USD from the price table, or None when the model isn't listed.

    Lookup order: exact model id, then the part after the last "/"
    (OpenRouter ids are "vendor/model"). Cached input tokens are billed at
    `cache_read` when set, else at the normal input price.
    """
    price = prices.get(model)
    if price is None and "/" in model:
        price = prices.get(model.rsplit("/", 1)[1])
    if price is None:
        return None
    cached = min(cache_read_tokens, input_tokens)
    uncached = input_tokens - cached
    cache_rate = price.cache_read if price.cache_read is not None else price.input
    return (uncached * price.input + cached * cache_rate + output_tokens * price.output) / 1_000_000


_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)


def parse_json_object(text: str) -> dict[str, Any] | None:
    """Parse a model's JSON reply. Tolerates ```json fences and leading or
    trailing prose around a single top-level object (json_object mode on
    some OpenAI-compatible hosts still does this)."""
    if not text:
        return None
    m = _FENCE.match(text)
    if m:
        text = m.group(1)
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            value = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None
    return value if isinstance(value, dict) else None


def short_error(e: BaseException | str, limit: int = 300) -> str:
    msg = str(e) if not isinstance(e, str) else e
    msg = " ".join(msg.split())
    if not msg and isinstance(e, BaseException):
        msg = type(e).__name__
    return msg[:limit]
