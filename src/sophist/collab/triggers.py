"""Lookup gating: rate-limit budget + recent-query dedup.

The LLM decides what's worth a lookup, but the LLM doesn't know how many
calls have already fired this minute or whether someone literally just
mentioned this exact thing 30 seconds ago. These guards live here.

Why on the pipeline side and not in the LLM prompt:
- Budget enforcement has to be deterministic.
- Dedup must reach across summarizer rounds — the LLM only sees the
  current buffer.

Both are intentionally simple. Phase 2 has no NER pre-filter
(deliberate deferral per PRODUCT.md open question #1) — if budget proves
the bottleneck, that's the optimization that earns its complexity.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable


class LookupBudget:
    """Token bucket over a rolling 60s window.

    Records every successful lookup's monotonic timestamp. `allow()`
    drops anything older than 60s, then accepts iff the bucket is under
    the per-minute cap.
    """

    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic) -> None:
        if per_minute < 1:
            per_minute = 1
        self._per_minute = per_minute
        self._clock = clock
        self._stamps: deque[float] = deque()

    @property
    def per_minute(self) -> int:
        return self._per_minute

    @per_minute.setter
    def per_minute(self, value: int) -> None:
        # Settings → Lookups; recent look-ups still count against the new cap.
        self._per_minute = max(1, value)

    def allow(self, factor: float = 1.0) -> bool:
        """`factor` scales the cap for this call (chattiness); never below 1."""
        now = self._clock()
        cutoff = now - 60.0
        while self._stamps and self._stamps[0] < cutoff:
            self._stamps.popleft()
        cap = max(1, round(self._per_minute * factor))
        if len(self._stamps) >= cap:
            return False
        self._stamps.append(now)
        return True

    @property
    def used_in_window(self) -> int:
        return len(self._stamps)


class LookupDedup:
    """Suppress duplicate (query, source) lookups within a TTL window.

    A speaker who name-drops "project Atlas" three times in a 90-second
    span shouldn't burn three lookup slots on the same card. After the
    TTL expires the dedup forgets, so the same query CAN re-fire — that
    matches the user's actual cadence over a long call.
    """

    def __init__(self, ttl_seconds: float = 300.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._seen: dict[tuple[str, str], float] = {}

    def fresh(self, query: str, source: str) -> bool:
        """True iff this (normalized query, source) wasn't seen recently.
        On True, records it so the next call returns False until TTL."""
        key = (_normalize(query), source.lower())
        now = self._clock()
        # Cheap GC — only on insert path, bounded by `_seen` size.
        if len(self._seen) > 200:
            self._gc(now)
        last = self._seen.get(key)
        if last is not None and now - last < self._ttl:
            return False
        self._seen[key] = now
        return True

    def _gc(self, now: float) -> None:
        stale = [k for k, t in self._seen.items() if now - t >= self._ttl]
        for k in stale:
            self._seen.pop(k, None)


def _normalize(s: str) -> str:
    return " ".join(s.lower().split())
