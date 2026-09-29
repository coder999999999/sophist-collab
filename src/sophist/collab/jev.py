"""TypeSafe Jev client (WP11).

Jev is a "System One" decision model: POST a `state` plus a map of typed
questions (noul = yes/no probability, choice = one option with
probabilities) to /v1/systemone and get one typed answer per question.
Input is billed per token; output is free.

The client never raises on API trouble: `ask()` returns a JevResult with
`answers=None` and a CallUsage carrying the error, so the fast lane can
fall back to an ungated round and the ledger still records the attempt.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from ..config import JevGateConfig
from .providers import CallUsage, CompletionResult

logger = structlog.get_logger(__name__)

PROVIDER_ID = "typesafe"
_RETRY_STATUSES = frozenset({429, 529})
_MAX_ATTEMPTS = 2


@dataclass
class JevResult:
    answers: dict[str, dict[str, Any]] | None
    usage: CallUsage

    @property
    def ok(self) -> bool:
        return self.answers is not None

    def as_completion(self) -> CompletionResult:
        """Ledger adapter: the ledger records CompletionResults."""
        return CompletionResult(data=self.answers, raw="", usage=self.usage)


class JevClient:
    def __init__(
        self,
        cfg: JevGateConfig,
        client: httpx.AsyncClient | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self._cfg = cfg
        self._client = client or httpx.AsyncClient()
        self._owns_client = client is None
        self._env = env

    @property
    def model(self) -> str:
        return self._cfg.model

    def _key(self) -> str:
        if self._env is not None:  # tests inject an explicit env
            return self._env.get(self._cfg.api_key_env, "").strip()
        from .._winenv import getenv_fresh

        return getenv_fresh(self._cfg.api_key_env)

    def availability(self) -> tuple[bool, str | None]:
        if not self._key():
            name = self._cfg.api_key_env
            return False, (
                f"Set the {name} environment variable (PowerShell: setx {name} \"<key>\"). "
                "Get a key at https://typesafe.ai."
            )
        return True, None

    async def ask(self, state: Any, questions: dict[str, dict[str, Any]]) -> JevResult:
        body = {"model": self._cfg.model, "state": state, "questions": questions}
        headers = {"Authorization": f"Bearer {self._key()}", "Content-Type": "application/json"}
        started = time.perf_counter()
        error: str | None = None
        for attempt in range(_MAX_ATTEMPTS):
            try:
                resp = await self._client.post(
                    self._cfg.endpoint, json=body, headers=headers, timeout=self._cfg.timeout_seconds
                )
            except httpx.HTTPError as e:
                error = f"{type(e).__name__}: {e}"
                break
            if resp.status_code in _RETRY_STATUSES and attempt + 1 < _MAX_ATTEMPTS:
                await asyncio.sleep(min(1.0, float(resp.headers.get("retry-after", "0.3") or 0.3)))
                continue
            if resp.status_code != 200:
                error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                break
            try:
                data = resp.json()
                answers = data["answers"]
                tokens = int(data.get("usage", {}).get("input_tokens", 0))
            except (ValueError, KeyError, TypeError) as e:
                error = f"bad response: {e}"
                break
            usage = CallUsage(
                provider=PROVIDER_ID,
                model=str(data.get("model") or self._cfg.model),
                input_tokens=tokens,
                output_tokens=int(data.get("usage", {}).get("output_tokens", 0)),
                total_ms=(time.perf_counter() - started) * 1000,
                cost_usd=tokens * self._cfg.price_per_mtok / 1_000_000,
            )
            return JevResult(answers=answers, usage=usage)
        logger.warning("brain.gate.jev_failed", error=error)
        return JevResult(
            answers=None,
            usage=CallUsage(
                provider=PROVIDER_ID,
                model=self._cfg.model,
                total_ms=(time.perf_counter() - started) * 1000,
                ok=False,
                error=error,
            ),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
