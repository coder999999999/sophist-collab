"""OpenAI-compatible Chat Completions backend (cloud, opt-in).

Two presets share this class: `openai` (api.openai.com) and `openrouter`
(openrouter.ai, which also reaches Anthropic / Google / DeepSeek models).
Plain httpx — no vendor SDK.

Structured output: `response_format: {type: json_schema, strict: true}`.
Hosts and models differ in what they accept, so a 400 is inspected and the
request retried once per incompatibility, remembering the downgrade per
model for the rest of the process:

- mentions response_format / json_schema  → `{type: json_object}` with the
  schema pasted into the system prompt (then validated in code as always)
- mentions temperature                    → omit temperature
- mentions max_tokens                     → send max_completion_tokens

Keys come from Settings → Keys (Windows Credential Manager), else the
environment variable named in config; see sophist/keys.py.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog

from ...config import ModelPrice, OpenAICompatPresetConfig
from ...keys import api_key, missing_key_hint
from .base import CallUsage, CompletionResult, cost_for, parse_json_object, short_error

logger = structlog.get_logger(__name__)

_MAX_ADAPT_RETRIES = 3

_LABELS = {"openai": "OpenAI", "openrouter": "OpenRouter"}


@dataclass
class _ModelQuirks:
    json_object: bool = False
    no_temperature: bool = False
    max_completion_tokens: bool = False
    # OpenRouter: stop asking for low reasoning effort / stop requiring every
    # parameter, when no host for the model can honour them (HTTP 404).
    no_reasoning: bool = False
    loose_routing: bool = False
    seen: set[str] = field(default_factory=set)


class OpenAICompatProvider:
    cloud = True

    def __init__(
        self,
        provider_id: str,
        preset: OpenAICompatPresetConfig,
        prices: dict[str, ModelPrice],
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 60.0,
        env: dict[str, str] | None = None,
    ) -> None:
        self.id = provider_id
        self.label = _LABELS.get(provider_id, provider_id)
        self._preset = preset
        self._base_url = preset.base_url.rstrip("/")
        self._prices = prices
        self._route = preset.route
        self._client = client or httpx.AsyncClient()
        self._owns_client = client is None
        self._timeout = timeout_seconds
        self._env = env
        self._quirks: dict[str, _ModelQuirks] = {}
        self._unpriced_warned: set[str] = set()

    @property
    def is_openrouter(self) -> bool:
        return self.id == "openrouter" or "openrouter.ai" in self._base_url

    def _key(self) -> str:
        if self._env is not None:  # tests inject an explicit env
            return self._env.get(self._preset.api_key_env, "").strip()
        return api_key(self._preset.api_key_env)

    def availability(self) -> tuple[bool, str | None]:
        if not self._key():
            return False, missing_key_hint(self._preset.api_key_env, self.label)
        return True, None

    async def list_models(self) -> list[str]:
        return list(self._preset.models)

    def _headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._key()}", "Content-Type": "application/json"}
        if self.is_openrouter:
            # OpenRouter app attribution headers.
            headers["HTTP-Referer"] = "https://github.com/coder999999999/sophist-collab"
            headers["X-Title"] = "Sophist Collab"
        return headers

    def _body(
        self,
        q: _ModelQuirks,
        *,
        model: str,
        system: str,
        user: str,
        schema: dict[str, Any],
        schema_name: str,
        max_tokens: int,
        temperature: float,
    ) -> dict[str, Any]:
        if q.json_object:
            system = (
                f"{system}\n\nReturn ONE JSON object that matches this JSON schema exactly:\n"
                f"{json.dumps(schema, separators=(',', ':'))}"
            )
            response_format: dict[str, Any] = {"type": "json_object"}
        else:
            response_format = {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "schema": schema, "strict": True},
            }
        body: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": response_format,
        }
        if not q.no_temperature and not _rejects_sampling(model):
            body["temperature"] = temperature
        # Not for Claude: on OpenRouter any reasoning setting turns thinking ON
        # for Haiku 4.5 (measured 2.3 s -> 11.9 s), and Claude 5 adapts itself.
        if self.is_openrouter and not q.no_reasoning and not model.lower().startswith("anthropic/"):
            # Reasoning models (Gemini 3.x, gpt-oss, GPT-5) spend output tokens
            # thinking before they answer. Keep it short, and leave headroom so
            # the JSON isn't cut off. Billing is for tokens used, not the cap.
            body["reasoning"] = {"effort": "low", "exclude": True}
            max_tokens = max_tokens + _REASONING_HEADROOM_TOKENS
        elif self.is_openrouter and model.lower().startswith("anthropic/"):
            # Claude 5 thinks on its own (adaptive) and that thinking counts
            # against max_tokens: at a 200-token cap Opus 5 spent 186 thinking
            # and returned cut-off or empty JSON. Same headroom, no setting.
            max_tokens = max_tokens + _REASONING_HEADROOM_TOKENS
        if q.max_completion_tokens:
            body["max_completion_tokens"] = max_tokens
        else:
            body["max_tokens"] = max_tokens
        if self.is_openrouter:
            body["usage"] = {"include": True}
            # Route to the fastest host that actually honours response_format,
            # and never one that retains prompts/completions (zero data
            # retention only — not a config toggle, always on for cloud calls).
            provider: dict[str, Any] = {
                "sort": self._route,
                "require_parameters": not q.loose_routing,
                "data_collection": "deny",
            }
            if self._preset.only_providers:
                provider["only"] = list(self._preset.only_providers)
            body["provider"] = provider
        return body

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
    ) -> CompletionResult:
        t0 = time.perf_counter()
        ok, reason = self.availability()
        if not ok:
            return self._fail(model, t0, reason or "missing API key")
        q = self._quirks.setdefault(
            model, _ModelQuirks(max_completion_tokens=not self.is_openrouter)
        )
        r: httpx.Response | None = None
        for _attempt in range(_MAX_ADAPT_RETRIES + 1):
            body = self._body(
                q,
                model=model,
                system=system,
                user=user,
                schema=schema,
                schema_name=schema_name,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            try:
                r = await self._client.post(
                    f"{self._base_url}/chat/completions",
                    json=body,
                    headers=self._headers(),
                    timeout=self._timeout,
                )
            except httpx.HTTPError as e:
                return self._fail(
                    model, t0, f"{self.label} request failed: {short_error(e) or type(e).__name__}"
                )
            # 400: the model rejected a parameter. 404 on OpenRouter: no host
            # for this model supports every requested parameter.
            if r.status_code in (400, 404) and self._adapt(q, model, _error_detail(r)):
                continue
            break
        assert r is not None
        total_ms = (time.perf_counter() - t0) * 1000.0
        if r.status_code != 200:
            return self._fail(model, t0, self._http_error(r))
        try:
            payload = r.json()
        except ValueError:
            return self._fail(model, t0, f"{self.label} returned a non-JSON body")
        if isinstance(payload, dict) and payload.get("error"):
            return self._fail(model, t0, f"{self.label}: {_error_message(payload)}")
        choices = payload.get("choices") or []
        message = (choices[0] or {}).get("message", {}) if choices else {}
        raw = str(message.get("content") or "")
        usage_raw = payload.get("usage") or {}
        in_tok = int(usage_raw.get("prompt_tokens") or 0)
        out_tok = int(usage_raw.get("completion_tokens") or 0)
        cached = int((usage_raw.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        cost = self._cost(model, usage_raw, in_tok, out_tok, cached)
        data = parse_json_object(raw)
        error = None
        if data is None:
            refusal = message.get("refusal")
            if refusal:
                error = f"Model refused: {short_error(str(refusal), 160)}"
            else:
                error = f"Model reply was not a JSON object: {raw[:120]!r}"
        usage = CallUsage(
            provider=self.id,
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cache_read_tokens=cached,
            total_ms=total_ms,
            cost_usd=cost,
            ok=data is not None,
            error=error,
        )
        return CompletionResult(data=data, raw=raw, usage=usage)

    def _adapt(self, q: _ModelQuirks, model: str, detail: str) -> bool:
        """Apply one downgrade for a 400 we know how to work around.
        Returns False when there's nothing (new) to try."""
        low = detail.lower()
        if "requested parameters" in low:
            # OpenRouter 404: no host supports the whole parameter set. Shed
            # optional parameters one at a time, most expendable first.
            for attr in ("no_reasoning", "no_temperature", "json_object", "loose_routing"):
                if not getattr(q, attr):
                    setattr(q, attr, True)
                    logger.info("brain.openai_compat.relax", provider=self.id, model=model, step=attr)
                    return True
            return False
        if not q.json_object and any(
            k in low for k in ("response_format", "json_schema", "structured output", "strict")
        ):
            q.json_object = True
            logger.info("brain.openai_compat.fallback_json_object", provider=self.id, model=model)
            return True
        if not q.no_temperature and "temperature" in low:
            q.no_temperature = True
            return True
        if not q.max_completion_tokens and "max_tokens" in low:
            q.max_completion_tokens = True
            return True
        if q.max_completion_tokens and "max_completion_tokens" in low and "max_tokens" not in q.seen:
            q.seen.add("max_tokens")
            q.max_completion_tokens = False
            return True
        return False

    def _cost(
        self, model: str, usage_raw: dict[str, Any], in_tok: int, out_tok: int, cached: int
    ) -> float:
        # OpenRouter reports the real charge; prefer it over our table.
        reported = usage_raw.get("cost")
        if isinstance(reported, int | float) and not isinstance(reported, bool):
            return float(reported)
        cost = cost_for(model, in_tok, out_tok, cached, self._prices)
        if cost is None:
            if model not in self._unpriced_warned:
                self._unpriced_warned.add(model)
                logger.warning(
                    "brain.price_missing",
                    provider=self.id,
                    model=model,
                    hint=f"Add brain.prices['{model}'] (USD per 1M tokens) to config.yaml for the cost meter.",
                )
            return 0.0
        return cost

    def _http_error(self, r: httpx.Response) -> str:
        detail = _error_detail(r)
        if r.status_code in (401, 403):
            return (
                f"{self.label} rejected the API key (HTTP {r.status_code}). "
                f"Check {self._preset.api_key_env} and restart. {detail}"
            ).strip()
        if r.status_code == 429:
            return f"{self.label} rate limit or quota hit (HTTP 429). {detail}".strip()
        return f"{self.label} HTTP {r.status_code}: {detail}"

    def _fail(self, model: str, t0: float, error: str) -> CompletionResult:
        logger.warning("brain.openai_compat.call_failed", provider=self.id, model=model, error=error)
        return CompletionResult(
            data=None,
            raw="",
            usage=CallUsage(
                provider=self.id,
                model=model,
                total_ms=(time.perf_counter() - t0) * 1000.0,
                ok=False,
                error=error,
            ),
        )

    async def aclose(self) -> None:
        if self._owns_client and not self._client.is_closed:
            await self._client.aclose()


def _error_message(body: dict[str, Any]) -> str:
    err = body.get("error")
    if isinstance(err, dict):
        return short_error(str(err.get("message") or err))
    return short_error(str(err))


def _error_detail(r: httpx.Response) -> str:
    try:
        body = r.json()
        if isinstance(body, dict) and body.get("error"):
            return _error_message(body)
    except ValueError:
        pass
    return short_error(r.text or r.reason_phrase)


_REASONING_HEADROOM_TOKENS = 1024

# Models that reject temperature/top_p outright (Claude 4.7+ / 5 family,
# OpenAI reasoning models). Skipping it up front saves a failed round trip.
_NO_SAMPLING_MARKERS = (
    "claude-opus-4.7", "claude-opus-4.8", "claude-opus-5", "claude-sonnet-5", "claude-fable",
    "gpt-5", "/o3", "/o4", "o3-", "o4-",
)


def _rejects_sampling(model: str) -> bool:
    m = model.lower()
    return any(marker in m for marker in _NO_SAMPLING_MARKERS)
