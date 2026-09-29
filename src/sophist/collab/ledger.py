"""Brain ledger: one row per LLM call (tokens, latency, dollars).

`record()` turns a CallUsage into a `brain.call` payload, keeps it in a
ring buffer for GET /api/brain/ledger, and publishes it on the bus (the
session recorder writes it to events.jsonl from there). Totals and
per-lane counters cover the whole process lifetime; latency percentiles
use the last `latency_window` successful calls per lane.

When a dev-console LLMCallLog is attached, the full prompts and reply are
stored there under the call id so `/api/llm/calls/{id}` can show them.
"""

from __future__ import annotations

import itertools
from collections import deque
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from ..event_bus import EventBus, Topics
from .providers import BrainSettings, CompletionResult

# `gate` = the Jev decision gate in front of the fast lane (WP11).
LedgerLane = Literal["fast", "deep", "gate"]
LEDGER_LANES: tuple[LedgerLane, ...] = ("fast", "deep", "gate")

if TYPE_CHECKING:
    from ..server.llm_log import LLMCallLog


class BrainLedger:
    def __init__(
        self,
        bus: EventBus | None,
        maxlen: int = 500,
        latency_window: int = 200,
        llm_log: LLMCallLog | None = None,
    ) -> None:
        self._bus = bus
        self._rows: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._ids = itertools.count(1)
        self._calls = 0
        self._cost = 0.0
        self._lane_calls: dict[str, int] = {lane: 0 for lane in LEDGER_LANES}
        self._lane_cost: dict[str, float] = {lane: 0.0 for lane in LEDGER_LANES}
        self._lane_ms: dict[str, deque[float]] = {lane: deque(maxlen=latency_window) for lane in LEDGER_LANES}
        self.llm_log = llm_log

    async def record(
        self,
        *,
        lane: LedgerLane,
        action: str,
        result: CompletionResult,
        system: str = "",
        user: str = "",
    ) -> dict[str, Any]:
        u = result.usage
        call_id = f"c{next(self._ids)}"
        row = {
            "id": call_id,
            "lane": lane,
            "action": action,
            "provider": u.provider,
            "model": u.model,
            "input_tokens": u.input_tokens,
            "output_tokens": u.output_tokens,
            "cache_read_tokens": u.cache_read_tokens,
            "ttft_ms": None if u.ttft_ms is None else round(u.ttft_ms),
            "total_ms": round(u.total_ms),
            "cost_usd": round(u.cost_usd, 6),
            "ok": result.ok,
            "error": u.error,
            "ts": datetime.now(UTC).isoformat(),
        }
        self._rows.append(row)
        self._calls += 1
        self._cost += u.cost_usd
        self._lane_calls[lane] = self._lane_calls.get(lane, 0) + 1
        self._lane_cost[lane] = self._lane_cost.get(lane, 0.0) + u.cost_usd
        if result.ok:
            self._lane_ms.setdefault(lane, deque(maxlen=200)).append(u.total_ms)
        if self.llm_log is not None:
            self._log_call(row, system, user, result)
        if self._bus is not None:
            await self._bus.publish(Topics.BRAIN_CALL, row)
        return row

    def snapshot(self, settings: BrainSettings | None = None, recent: int = 50) -> dict[str, Any]:
        lanes: dict[str, Any] = {}
        for lane in LEDGER_LANES:
            samples = sorted(self._lane_ms.get(lane, ()))
            provider: str | None = None
            model: str | None = None
            if lane == "gate":
                if settings is None or settings.jev is None or (
                    not settings.jev_enabled and not self._lane_calls.get(lane)
                ):
                    continue
                provider, model = "typesafe", settings.jev.model
            elif settings is not None:
                sel = settings.selections[lane]
                provider, model = sel.provider, sel.model
            lanes[lane] = {
                "provider": provider,
                "model": model,
                "calls": self._lane_calls.get(lane, 0),
                "p50_ms": _percentile(samples, 0.50),
                "p95_ms": _percentile(samples, 0.95),
                "cost_usd": round(self._lane_cost.get(lane, 0.0), 6),
            }
        rows = list(self._rows)[-recent:] if recent > 0 else []
        return {
            "totals": {"calls": self._calls, "cost_usd": round(self._cost, 6)},
            "lanes": lanes,
            "recent": rows,
        }

    def _log_call(self, row: dict[str, Any], system: str, user: str, result: CompletionResult) -> None:
        log = self.llm_log
        assert log is not None
        log.started(
            row["id"],
            speaker=f"{row['lane']}:{row['action']}",
            text=f"{row['provider']} · {row['model']}",
            system_prompt=system,
            user_prompt=user,
            candidates=[],
            budget_used=0,
            budget_max=0,
        )
        log.finished(
            row["id"],
            response_raw=result.raw,
            tokens_out=row["output_tokens"],
            duration_s=row["total_ms"] / 1000.0,
        )
        if not row["ok"]:
            log.error(row["id"], error=row["error"] or "call failed")


def _percentile(sorted_samples: list[float], q: float) -> int | None:
    if not sorted_samples:
        return None
    idx = min(len(sorted_samples) - 1, max(0, round(q * (len(sorted_samples) - 1))))
    return round(sorted_samples[idx])
