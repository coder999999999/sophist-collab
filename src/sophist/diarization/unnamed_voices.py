"""Voices that went out under a fallback label while Discord was on.

Discord only reports changes in who is talking, so someone already
mid-sentence when Sophist connects has no SPEAKING_START yet: their first
lines get a voice-matched label ("Speaker A") instead of their name. Once
Discord does name a line, the orchestrator checks it against the labels
held here and, on a match, publishes `speaker.merged` so the earlier
lines take the real name.

Labels age out: a voice Discord never names (a video playing, someone
not in the call) stops costing a comparison per named line.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .speaker_registry import UNKNOWN_LABEL, USER_LABEL

# Stop looking for a name this long after the label was last heard.
PENDING_TTL_SECONDS = 120.0


def _nameable(label: str) -> bool:
    # Discord_* labels are already names (or the shared unknown bucket).
    return label not in (USER_LABEL, UNKNOWN_LABEL) and not label.startswith("Discord_")


@dataclass
class UnnamedVoices:
    clock: Callable[[], float] = field(default=time.monotonic)
    ttl_seconds: float = PENDING_TTL_SECONDS
    _last_heard: dict[str, float] = field(default_factory=dict)

    def note(self, label: str) -> None:
        """A line went out under `label` while Discord couldn't name it."""
        if _nameable(label):
            self._last_heard[label] = self.clock()

    def pending(self) -> list[str]:
        now = self.clock()
        for label, at in list(self._last_heard.items()):
            if now - at > self.ttl_seconds:
                del self._last_heard[label]
        return list(self._last_heard)

    def named(self, label: str) -> None:
        self._last_heard.pop(label, None)

    def clear(self) -> None:
        self._last_heard.clear()
