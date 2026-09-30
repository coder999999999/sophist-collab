"""Goal: the user's context for the brain (replaces v1 persona).

`{text, mode_override, chattiness}` per docs/sidekick-contract.md.
- text: free-text "what I'm doing in this conversation" (optional)
- mode_override: pin the register instead of auto-detecting it (null = auto)
- chattiness: quiet | normal | chatty — scales play cooldowns
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import structlog

from ..config import CollabConfig
from ..event_bus import Topics
from .modes import CHATTINESS, MODES, TONES

if TYPE_CHECKING:
    from ..event_bus import EventBus
    from ..user_settings import UserSettingsFile

logger = structlog.get_logger(__name__)

_UNSET: Any = object()


class GoalError(ValueError):
    """Invalid goal update; message is safe to return as a 400 detail."""


@dataclass(frozen=True, slots=True)
class Goal:
    text: str = ""
    mode_override: str | None = None
    chattiness: str = "normal"
    # Pin how plays are written (straight/playful/dry/sharp); null = detect.
    tone_override: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "mode_override": self.mode_override,
            "chattiness": self.chattiness,
            "tone_override": self.tone_override,
        }


class GoalStore:
    """Single source of truth for the active goal. Frozen snapshots;
    `update()` swaps the snapshot and publishes collab.goal_changed."""

    def __init__(self, bus: EventBus | None, initial: Goal, persist: UserSettingsFile | None = None) -> None:
        self._bus = bus
        self._current = initial
        # Goal text and chattiness survive a restart; the mode and tone pins
        # are about this conversation and start fresh.
        self._persist = persist

    @property
    def current(self) -> Goal:
        return self._current

    @classmethod
    def from_config(
        cls, bus: EventBus | None, cfg: CollabConfig, persist: UserSettingsFile | None = None
    ) -> GoalStore:
        return cls(bus, Goal(text=cfg.goal, chattiness=cfg.chattiness), persist)

    async def update(
        self,
        *,
        text: str | None = None,
        mode_override: str | None = _UNSET,
        chattiness: str | None = None,
        tone_override: str | None = _UNSET,
    ) -> Goal:
        if mode_override is not _UNSET and mode_override is not None and mode_override not in MODES:
            raise GoalError(f"mode_override must be null or one of: {', '.join(MODES)}.")
        if chattiness is not None and chattiness not in CHATTINESS:
            raise GoalError(f"chattiness must be one of: {', '.join(CHATTINESS)}.")
        if tone_override is not _UNSET and tone_override is not None and tone_override not in TONES:
            raise GoalError(f"tone_override must be null or one of: {', '.join(TONES)}.")
        new = replace(
            self._current,
            text=self._current.text if text is None else text.strip(),
            mode_override=self._current.mode_override if mode_override is _UNSET else mode_override,
            chattiness=self._current.chattiness if chattiness is None else chattiness,
            tone_override=self._current.tone_override if tone_override is _UNSET else tone_override,
        )
        old = self._current
        self._current = new
        if self._bus is not None:
            await self._bus.publish(Topics.COLLAB_GOAL_CHANGED, new.to_payload())
        saved: dict[str, Any] = {}
        if new.text != old.text:
            saved["goal"] = new.text
        if new.chattiness != old.chattiness:
            saved["chattiness"] = new.chattiness
        if saved and self._persist is not None:
            await self._persist.save({"collab": saved})
        logger.info(
            "collab.goal_updated",
            text_chars=len(new.text),
            mode_override=new.mode_override,
            chattiness=new.chattiness,
        )
        return new
