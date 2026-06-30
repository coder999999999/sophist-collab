"""Suggestion gating: verbosity → cooldown.

The plan acceptance is "verbosity=low yields 1-3 suggestions per 10
minutes." With the summarizer firing every ~10s and the LLM returning
something most rounds when it's prompted to, that means most rounds need
to be swallowed by the gate. Verbosity sets the floor on how often a
suggestion can actually surface.

We DO NOT call the LLM at all when verbosity=off — that's the cheap
short-circuit. For "low/medium/high" the LLM runs every round but the
gate may discard the result.
"""

from __future__ import annotations

import time

# Cooldowns in seconds. Aligned with the summarizer's ~10s cadence:
# - low:    one suggestion every ~3min → ~3 per 10min (matches plan)
# - medium: one every ~60s → roughly one per minute
# - high:   one every ~20s → still quieter than the lookup cards
_COOLDOWN_BY_VERBOSITY = {
    "low": 180.0,
    "medium": 60.0,
    "high": 20.0,
}


class SuggestionGate:
    """Per-verbosity cooldown on suggestion publishes.

    `should_call(verbosity)` short-circuits the LLM on off / cooldown.
    `record_publish()` marks a fresh nudge so the next call within the
    cooldown window returns False.
    """

    def __init__(self) -> None:
        self._last_publish_monotonic: float = 0.0

    def should_call(self, verbosity: str) -> bool:
        if verbosity == "off":
            return False
        cooldown = _COOLDOWN_BY_VERBOSITY.get(verbosity, _COOLDOWN_BY_VERBOSITY["low"])
        return time.monotonic() - self._last_publish_monotonic >= cooldown

    def record_publish(self) -> None:
        self._last_publish_monotonic = time.monotonic()
