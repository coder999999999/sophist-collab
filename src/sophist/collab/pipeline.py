"""Collab brain pipeline.

Phase 1: owns the summarizer + goal store. `handle_utterance` is the
TurnAggregator's entrypoint — for Phase 1 it's a no-op (the summarizer
runs off TRANSCRIPT_UTTERANCE directly), but Phase 2+ wires per-turn
trigger evaluation, retrieval, suggestions, and argue-mode here.

Owns the latest published summary so /api/collab/summary can return the
snapshot without re-subscribing to the bus.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import structlog

from ..analysis.types import Utterance
from ..config import Config
from ..event_bus import EventBus, Topics
from .goal import Goal, GoalStore
from .llm import CollabLLM
from .summarizer import Summarizer

logger = structlog.get_logger(__name__)


class CollabPipeline:
    """The v2 brain — Phase 1 surface.

    Built once at startup, started when capture begins. Phase 1's only
    moving part is the summarizer; later phases add retrieval, suggestions,
    and argue mode without changing this construction shape.
    """

    def __init__(self, ctx_config: Config, bus: EventBus) -> None:
        self._bus = bus
        self._http = httpx.AsyncClient()
        self.llm = CollabLLM(ctx_config.llm, self._http)
        self.goal_store = GoalStore.from_config(bus, ctx_config.collab)
        self.summarizer = Summarizer(
            config=ctx_config.collab,
            bus=bus,
            llm=self.llm,
            goal_store=self.goal_store,
        )
        self._latest_summary: dict[str, Any] | None = None
        self._summary_listener: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._summary_listener is None or self._summary_listener.done():
            self._summary_listener = asyncio.create_task(self._capture_summary())
        await self.summarizer.start()
        logger.info("collab.pipeline.started")

    async def stop(self) -> None:
        await self.summarizer.stop()
        if self._summary_listener is not None and not self._summary_listener.done():
            self._summary_listener.cancel()
            try:
                await self._summary_listener
            except asyncio.CancelledError:
                pass
        self._summary_listener = None
        await self._http.aclose()
        logger.info("collab.pipeline.stopped")

    async def handle_utterance(self, utterance: Utterance) -> None:
        """Hook for TurnAggregator. Phase 1 no-op.

        Phase 2 wires trigger evaluation → retrieval → COLLAB_LOOKUP.
        Phase 3 adds the suggestions pass. Phase 4 adds argue. The
        TurnAggregator hands us aggregated whole-turn utterances, so this
        is where per-turn brain work belongs.
        """
        return None

    @property
    def latest_summary(self) -> dict[str, Any] | None:
        return self._latest_summary

    @property
    def goal(self) -> Goal:
        return self.goal_store.current

    async def _capture_summary(self) -> None:
        """Cache the most recent summary so the REST endpoint can serve it
        without re-subscribing. Fire-and-forget background task."""
        try:
            async for ev in self._bus.subscribe(topics=[Topics.COLLAB_SUMMARY]):
                self._latest_summary = dict(ev.payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("collab.pipeline.summary_capture_error")
