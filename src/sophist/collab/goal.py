"""Goal + session context — what replaces the v1 persona.

The Goal is the single piece of user-supplied context that orients the
brain: free-text "what you're doing in this conversation," plus the
source mix, suggestion verbosity, and argue mode (Phase 4). Mutated via
the /api/collab/goal REST endpoint; the store publishes
COLLAB_GOAL_CHANGED so subscribers (summarizer, pipeline, UI) pick up
the new context on the next pass.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

import structlog

from ..config import ArgueMode, CollabConfig, SourceName, Verbosity
from ..event_bus import Topics

if TYPE_CHECKING:
    from ..event_bus import EventBus

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Goal:
    text: str = ""
    sources: tuple[SourceName, ...] = ()
    verbosity: Verbosity = "low"
    argue_mode: ArgueMode = "off"

    def to_payload(self) -> dict:
        return {
            "text": self.text,
            "sources": list(self.sources),
            "verbosity": self.verbosity,
            "argue_mode": self.argue_mode,
        }


class GoalStore:
    """In-process goal holder. Single source of truth for the active goal.

    Frozen Goal snapshots — mutation goes through `update()`, which builds
    a new snapshot and publishes COLLAB_GOAL_CHANGED. Anyone reading
    `current` gets a stable reference for the duration of their work.
    """

    def __init__(self, bus: EventBus, initial: Goal) -> None:
        self._bus = bus
        self._current = initial

    @property
    def current(self) -> Goal:
        return self._current

    @classmethod
    def from_config(cls, bus: EventBus, cfg: CollabConfig) -> GoalStore:
        return cls(
            bus,
            Goal(
                text=cfg.goal,
                sources=tuple(cfg.sources),
                verbosity=cfg.verbosity,
                argue_mode=cfg.argue_mode,
            ),
        )

    async def update(
        self,
        *,
        text: str | None = None,
        sources: list[SourceName] | None = None,
        verbosity: Verbosity | None = None,
        argue_mode: ArgueMode | None = None,
    ) -> Goal:
        new = replace(
            self._current,
            text=self._current.text if text is None else text,
            sources=self._current.sources if sources is None else tuple(sources),
            verbosity=self._current.verbosity if verbosity is None else verbosity,
            argue_mode=self._current.argue_mode if argue_mode is None else argue_mode,
        )
        self._current = new
        await self._bus.publish(Topics.COLLAB_GOAL_CHANGED, new.to_payload())
        logger.info(
            "collab.goal_updated",
            text_chars=len(new.text),
            verbosity=new.verbosity,
            argue_mode=new.argue_mode,
        )
        return new
