"""Local Ollama backend (the default for both lanes).

Structured output via `format: <json schema>` on /api/chat, so the model
is grammar-constrained to the schema. Usage comes from
`prompt_eval_count` / `eval_count`; cost is always 0.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
import structlog

from ...config import OllamaProviderConfig
from .base import CallUsage, CompletionResult, parse_json_object, short_error

logger = structlog.get_logger(__name__)


class OllamaProvider:
    id = "ollama"
    label = "Local (Ollama)"
    cloud = False

    def __init__(
        self,
        config: OllamaProviderConfig,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self._config = config
        self._endpoint = config.endpoint.rstrip("/")
        self._client = client or httpx.AsyncClient()
        self._owns_client = client is None
        self._timeout = timeout_seconds

    @property
    def endpoint(self) -> str:
        return self._endpoint

    def availability(self) -> tuple[bool, str | None]:
        # Real reachability is checked by list_models(); nothing to gate here.
        return True, None

    async def list_models(self) -> list[str]:
        """Installed models from GET /api/tags. Raises httpx.HTTPError when
        Ollama isn't reachable (callers turn that into a reason string)."""
        r = await self._client.get(f"{self._endpoint}/api/tags", timeout=3.0)
        r.raise_for_status()
        return sorted(str(m["name"]) for m in r.json().get("models", []) if m.get("name"))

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
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "format": schema,
            "keep_alive": self._config.keep_alive,
            "options": {
                "temperature": temperature,
                "num_ctx": self._config.num_ctx,
                "num_predict": max_tokens,
            },
        }
        t0 = time.perf_counter()
        raw = ""
        try:
            r = await self._client.post(f"{self._endpoint}/api/chat", json=body, timeout=self._timeout)
        except httpx.HTTPError as e:
            return self._fail(model, t0, _unreachable(self._endpoint, e))
        total_ms = (time.perf_counter() - t0) * 1000.0
        if r.status_code != 200:
            detail = _error_detail(r)
            if r.status_code == 404 and "not found" in detail.lower():
                detail = f"Model {model!r} isn't installed in Ollama. Run: ollama pull {model}"
            return self._fail(model, t0, f"Ollama HTTP {r.status_code}: {detail}")
        try:
            payload = r.json()
        except ValueError:
            return self._fail(model, t0, "Ollama returned a non-JSON body")
        raw = str(payload.get("message", {}).get("content") or "")
        in_tok = int(payload.get("prompt_eval_count") or 0)
        out_tok = int(payload.get("eval_count") or 0)
        data = parse_json_object(raw)
        error = None
        if data is None:
            reason = "hit max_tokens" if payload.get("done_reason") == "length" else "invalid JSON"
            error = f"Model reply was not a JSON object ({reason}): {raw[:120]!r}"
        usage = CallUsage(
            provider=self.id,
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            total_ms=total_ms,
            cost_usd=0.0,
            ok=data is not None,
            error=error,
        )
        return CompletionResult(data=data, raw=raw, usage=usage)

    def _fail(self, model: str, t0: float, error: str) -> CompletionResult:
        logger.warning("brain.ollama.call_failed", model=model, error=error)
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


def _unreachable(endpoint: str, e: BaseException) -> str:
    if isinstance(e, httpx.TimeoutException):
        return f"Ollama at {endpoint} timed out ({type(e).__name__}). Is the GPU busy or the model still loading?"
    return (
        f"Ollama isn't reachable at {endpoint} ({short_error(e) or type(e).__name__}). "
        "Start Ollama, or fix brain.providers.ollama.endpoint."
    )


def _error_detail(r: httpx.Response) -> str:
    try:
        body = r.json()
        if isinstance(body, dict) and body.get("error"):
            return short_error(str(body["error"]))
    except ValueError:
        pass
    return short_error(r.text or r.reason_phrase)
