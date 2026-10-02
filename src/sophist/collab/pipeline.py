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
import contextlib
import time
from collections.abc import Callable
from typing import Any

import httpx
import structlog

from ..analysis.types import Utterance
from ..config import Config
from ..event_bus import Event, EventBus, Topics
from ..user_settings import UserSettingsFile
from .deeplane import ACTIONS, DeepLane
from .fastlane import FastLane
from .goal import Goal, GoalStore
from .jev import JevClient
from .lexicon import RoomLexicon
from .line_tags import LineTagger
from .lookups import LookupSettings
from .ledger import BrainLedger
from .providers import BrainSettings, LLMProvider, build_providers
from .retrieval import LookupSource, build_sources
from .state import BrainState
from .triggers import LookupBudget, LookupDedup
from .wrap import WrapPicker, WrapTally

logger = structlog.get_logger(__name__)

PRIZE_REFRESH_EVERY = 15

_LISTEN_TOPICS = [
    Topics.TRANSCRIPT_UTTERANCE,
    Topics.CAPTURE_STATE,
    Topics.SPEAKER_RENAMED,
    Topics.SPEAKER_MERGED,
    Topics.COLLAB_TOPIC,
    Topics.COLLAB_PLAY,
    Topics.DISCORD_STATE,
]


class CollabPipeline:
    def __init__(
        self,
        ctx_config: Config,
        bus: EventBus,
        *,
        providers: dict[str, LLMProvider] | None = None,
        sources: dict[str, LookupSource] | None = None,
        clock: Callable[[], float] = time.monotonic,
        jev: JevClient | None = None,
    ) -> None:
        # `clock` drives the fast-lane cadence, play cooldowns and the lookup
        # budget/dedup windows. Live it is time.monotonic; `sophist bench`
        # injects a virtual clock so a replay follows the same rules without
        # sleeping through the conversation's silences.
        self._bus = bus
        self._http = httpx.AsyncClient()
        brain = ctx_config.brain
        saved = ctx_config.user_settings_path
        persist = UserSettingsFile(saved, bus) if saved is not None else None
        # One writer for settings.yaml; the privacy routes save through it too.
        self.persist = persist
        self.settings = BrainSettings(
            brain,
            providers if providers is not None else build_providers(brain, client=self._http),
            bus,
            jev=jev if jev is not None else JevClient(brain.jev, client=self._http),
            persist=persist,
        )
        self.ledger = BrainLedger(bus)
        self.goal_store = GoalStore.from_config(bus, ctx_config.collab, persist)
        self.state = BrainState(bus, user_display_name=ctx_config.capture.mic_display_name)
        self._sources: dict[str, LookupSource] = (
            sources if sources is not None else build_sources(ctx_config.collab)
        )
        budget = LookupBudget(per_minute=ctx_config.collab.lookup_budget_per_minute, clock=clock)
        self.deep = DeepLane(
            bus=bus,
            settings=self.settings,
            ledger=self.ledger,
            state=self.state,
            goal_store=self.goal_store,
            sources=self._sources,
            budget=budget,
            dedup=LookupDedup(clock=clock),
        )
        self.lexicon = RoomLexicon(ctx_config.collab.glossary)
        self.fast = FastLane(
            config=brain.fast,
            settings=self.settings,
            ledger=self.ledger,
            state=self.state,
            goal_store=self.goal_store,
            deep=self.deep,
            sources=list(self._sources.keys()),
            clock=clock,
            gate_config=brain.jev,
            lexicon=self.lexicon,
        )
        self.lookups = LookupSettings(
            ctx_config.collab, self._sources, budget=budget, lexicon=self.lexicon, fast=self.fast, persist=persist
        )
        tags_cfg = ctx_config.collab.line_tags
        # None when the feature is switched off in config: nothing to call.
        self.line_tags: LineTagger | None = (
            LineTagger(
                config=tags_cfg,
                settings=self.settings,
                ledger=self.ledger,
                state=self.state,
                bus=bus,
                persist=persist,
                clock=clock,
            )
            if tags_cfg.enabled
            else None
        )
        self.wrap = WrapTally()
        self.wrap_payload: dict[str, Any] | None = None
        self.prizes_payload: dict[str, Any] = {"prizes": [], "changed": [], "utterance_id": None}
        self._prize_holders: dict[str, str] = {}
        self._prize_quiet = 0
        self._wrap_picker = WrapPicker(self.settings, self.ledger)
        self._wrap_task: asyncio.Task[None] | None = None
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
        await self._cancel_wrap()
        self.wrap.reset()
        self.wrap_payload = None
        self.prizes_payload = {"prizes": [], "changed": [], "utterance_id": None}
        self._prize_holders = {}
        self._prize_quiet = 0
        self.fast.reset()
        await self.fast.start()
        if self.line_tags is not None:
            self.line_tags.reset()
            await self.line_tags.start()
        logger.info(
            "collab.pipeline.started",
            fast=self.settings.selections["fast"].to_payload(),
            deep=self.settings.selections["deep"].to_payload(),
            sources=list(self._sources.keys()),
        )

    async def stop(self) -> None:
        await self.fast.stop()
        if self.line_tags is not None:
            await self.line_tags.stop()
        await self.deep.stop()
        logger.info("collab.pipeline.stopped")

    async def close(self) -> None:
        await self.stop()
        await self._cancel_wrap()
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
    def topics(self) -> list[dict[str, Any]]:
        return [dict(t) for t in self.state.topics]

    @property
    def capture_state(self) -> dict[str, Any]:
        return self.state.capture

    def plays(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(self.state.plays)[-limit:] if limit > 0 else []

    def utterances(self, limit: int = 300) -> list[dict[str, Any]]:
        return list(self.state.utterances)[-limit:] if limit > 0 else []

    def gate_log(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(self.state.gate_log)[-limit:] if limit > 0 else []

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
            if self.line_tags is not None:
                self.line_tags.note_utterance(line)
            self.wrap.add_line(line, str(payload.get("display_name") or ""))
            await self._publish_prizes(line.id)

    async def _publish_prizes(self, utterance_id: str | None) -> None:
        """Live prizes: publish `collab.prizes` when a prize is won or
        changes hands (the UI pops confetti for `changed`), and otherwise
        every PRIZE_REFRESH_EVERY lines so hover counts stay current."""
        prizes = self.wrap.live(self._prize_holders)
        holders = {p["kind"]: p["key"] for p in prizes}
        changed = [k for k, key in holders.items() if self._prize_holders.get(k) != key]
        self._prize_quiet += 1
        refresh = self._prize_quiet >= PRIZE_REFRESH_EVERY and prizes != self.prizes_payload["prizes"]
        if not changed and holders.keys() == self._prize_holders.keys() and not refresh:
            return
        self._prize_holders = holders
        self._prize_quiet = 0
        self.prizes_payload = {"prizes": prizes, "changed": changed, "utterance_id": utterance_id}
        await self._bus.publish(Topics.COLLAB_PRIZES, self.prizes_payload)

    async def finish_wrap(self) -> None:
        """Capture stopped: publish the highlights card (spec
        2026-09-29-session-wrap-highlights-design.md). Counted rows go out
        at once; the model pick for "the line everyone picked up" follows
        in a second `collab.wrap` for the same session."""
        await self._cancel_wrap()
        payload = self.wrap.finalize()
        if payload is None:
            self.wrap_payload = None
            return
        candidates = self.wrap.pick_candidates()
        if candidates:
            payload["complete"] = False
        self.wrap_payload = payload
        await self._bus.publish(Topics.COLLAB_WRAP, payload)
        if candidates:
            self._wrap_task = asyncio.create_task(self._finish_pick(payload, candidates))

    async def _finish_pick(self, payload: dict[str, Any], candidates: list[dict[str, Any]]) -> None:
        picked = await self._wrap_picker.pick(candidates)
        full = self.wrap.reselect(payload, picked)
        self.wrap_payload = full
        await self._bus.publish(Topics.COLLAB_WRAP, full)

    async def _cancel_wrap(self) -> None:
        task, self._wrap_task = self._wrap_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # ── Internals ──────────────────────────────────────────────────────────

    async def _listen(self, queue: asyncio.Queue[Event]) -> None:
        try:
            while True:
                ev = await queue.get()
                try:
                    if ev.topic == Topics.TRANSCRIPT_UTTERANCE:
                        await self.ingest(ev.payload)
                    elif ev.topic == Topics.CAPTURE_STATE:
                        was = self.state.capture.get("state")
                        self.state.capture = dict(ev.payload)
                        if was == "listening" and ev.payload.get("state") == "stopped":
                            await self.finish_wrap()
                    elif ev.topic == Topics.SPEAKER_RENAMED:
                        label = str(ev.payload.get("speaker_label") or "")
                        name = str(ev.payload.get("display_name") or "")
                        self.state.rename_speaker(label, name)
                        self.wrap.rename(label, name)
                    elif ev.topic == Topics.SPEAKER_MERGED:
                        src = str(ev.payload.get("src_label") or "")
                        dst = str(ev.payload.get("dst_label") or "")
                        name = str(ev.payload.get("dst_display") or "")
                        self.state.merge_speaker(src, dst, name)
                        # The wrap keeps src's tallies apart; it only fixes the name.
                        self.wrap.rename(src, name)
                    elif ev.topic == Topics.COLLAB_TOPIC:
                        self.wrap.add_topic(ev.payload)
                        await self._publish_prizes(None)
                    elif ev.topic == Topics.COLLAB_PLAY:
                        self.wrap.add_play(ev.payload)
                        await self._publish_prizes(None)
                    elif ev.topic == Topics.DISCORD_STATE:
                        self.lexicon.update_from_discord(ev.payload)
                except Exception:
                    logger.exception("collab.pipeline.event_failed", topic=ev.topic)
        except asyncio.CancelledError:
            raise
        finally:
            await self._bus.close_queue(queue, _LISTEN_TOPICS)
