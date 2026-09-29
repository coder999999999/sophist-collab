"""Collab brain pipeline: wires the fast lane, deep lane, providers,
ledger, goal and ring buffers together.

Lifecycle:
- `open()`  at server startup: always-on listener that keeps the
  utterance ring + capture state current (so reconnecting clients and tap
  actions work whether or not capture is running).
- `start()` on capture start: clears the previous conversation and starts
  the fast-lane cadence loop.
- `stop()`  on capture stop: stops the loop and cancels deep-lane work.
- `close()` at process exit: also closes HTTP clients.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

import httpx
import structlog

from ..analysis.types import Utterance
from ..config import Config
from ..event_bus import Event, EventBus, Topics
from .deeplane import ACTIONS, DeepLane
from .fastlane import FastLane
from .goal import Goal, GoalStore
from .ledger import BrainLedger
from .providers import BrainSettings, LLMProvider, build_providers
from .retrieval import LookupSource, build_sources
from .state import BrainState
from .triggers import LookupBudget, LookupDedup

logger = structlog.get_logger(__name__)

_LISTEN_TOPICS = [Topics.TRANSCRIPT_UTTERANCE, Topics.CAPTURE_STATE, Topics.SPEAKER_RENAMED]


class CollabPipeline:
    def __init__(
        self,
        ctx_config: Config,
        bus: EventBus,
        *,
        providers: dict[str, LLMProvider] | None = None,
        sources: dict[str, LookupSource] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # `clock` drives the fast-lane cadence, play cooldowns and the lookup
        # budget/dedup windows. Live it is time.monotonic; `sophist bench`
        # injects a virtual clock so a replay follows the same rules without
        # sleeping through the conversation's silences.
        self._bus = bus
        self._http = httpx.AsyncClient()
        brain = ctx_config.brain
        self.settings = BrainSettings(
            brain,
            providers if providers is not None else build_providers(brain, client=self._http),
            bus,
        )
        self.ledger = BrainLedger(bus)
        self.goal_store = GoalStore.from_config(bus, ctx_config.collab)
        self.state = BrainState(bus, user_display_name=ctx_config.capture.mic_display_name)
        self._sources: dict[str, LookupSource] = (
            sources if sources is not None else build_sources(ctx_config.collab)
        )
        self.deep = DeepLane(
            bus=bus,
            settings=self.settings,
            ledger=self.ledger,
            state=self.state,
            goal_store=self.goal_store,
            sources=self._sources,
            budget=LookupBudget(per_minute=ctx_config.collab.lookup_budget_per_minute, clock=clock),
            dedup=LookupDedup(clock=clock),
        )
        self.fast = FastLane(
            config=brain.fast,
            settings=self.settings,
            ledger=self.ledger,
            state=self.state,
            goal_store=self.goal_store,
            deep=self.deep,
            sources=list(self._sources.keys()),
            clock=clock,
        )
        self._listen_task: asyncio.Task[None] | None = None
        self._queue: asyncio.Queue[Event] | None = None

    # ── Lifecycle ──────────────────────────────────────────────────────────

    async def open(self) -> None:
        if self._listen_task is not None and not self._listen_task.done():
            return
        self._queue = await self._bus.open_queue(_LISTEN_TOPICS, maxsize=1024)
        self._listen_task = asyncio.create_task(self._listen(self._queue))

    async def start(self) -> None:
        """Capture started: fresh conversation, start the fast-lane loop."""
        await self.open()
        await self.deep.stop()
        self.state.clear()
        self.fast.reset()
        await self.fast.start()
        logger.info(
            "collab.pipeline.started",
            fast=self.settings.selections["fast"].to_payload(),
            deep=self.settings.selections["deep"].to_payload(),
            sources=list(self._sources.keys()),
        )

    async def stop(self) -> None:
        await self.fast.stop()
        await self.deep.stop()
        logger.info("collab.pipeline.stopped")

    async def close(self) -> None:
        await self.stop()
        if self._listen_task is not None and not self._listen_task.done():
            self._listen_task.cancel()
            try:
                await self._listen_task
            except asyncio.CancelledError:
                pass
        self._listen_task = None
        for source in self._sources.values():
            aclose = getattr(source, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:
                    logger.warning("collab.pipeline.source_close_failed", source=source.name)
        for provider in self.settings.providers.values():
            try:
                await provider.aclose()
            except Exception:
                logger.warning("collab.pipeline.provider_close_failed", provider=provider.id)
        if not self._http.is_closed:
            await self._http.aclose()
        logger.info("collab.pipeline.closed")

    # ── Public API used by routes ──────────────────────────────────────────

    @property
    def goal(self) -> Goal:
        return self.goal_store.current

    @property
    def topic(self) -> dict[str, Any] | None:
        return self.state.topic

    @property
    def capture_state(self) -> dict[str, Any]:
        return self.state.capture

    def plays(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(self.state.plays)[-limit:] if limit > 0 else []

    def utterances(self, limit: int = 300) -> list[dict[str, Any]]:
        return list(self.state.utterances)[-limit:] if limit > 0 else []

    def act(
        self, action: str, anchor_utterance_id: str | None, text: str | None, play_id: str | None = None
    ) -> str:
        if action not in ACTIONS:
            raise ValueError(f"action must be one of: {', '.join(ACTIONS)}")
        return self.deep.act(action, anchor_utterance_id, text, play_id)

    async def handle_utterance(self, utterance: Utterance) -> None:
        """TurnAggregator hook. The brain reads transcript.utterance from
        the bus directly, so this is a no-op."""
        return None

    async def ingest(self, payload: dict[str, Any]) -> None:
        """Feed one transcript.utterance payload (also used by tests)."""
        line = self.state.add_utterance(payload)
        if line is not None:
            self.fast.note_utterance(line)

    # ── Internals ──────────────────────────────────────────────────────────

    async def _listen(self, queue: asyncio.Queue[Event]) -> None:
        try:
            while True:
                ev = await queue.get()
                try:
                    if ev.topic == Topics.TRANSCRIPT_UTTERANCE:
                        await self.ingest(ev.payload)
                    elif ev.topic == Topics.CAPTURE_STATE:
                        self.state.capture = dict(ev.payload)
                    elif ev.topic == Topics.SPEAKER_RENAMED:
                        self.state.rename_speaker(
                            str(ev.payload.get("speaker_label") or ""),
                            str(ev.payload.get("display_name") or ""),
                        )
                except Exception:
                    logger.exception("collab.pipeline.event_failed", topic=ev.topic)
        except asyncio.CancelledError:
            raise
        finally:
            await self._bus.close_queue(queue, _LISTEN_TOPICS)
