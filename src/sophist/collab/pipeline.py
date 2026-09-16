"""Collab brain pipeline.

Phase 1: rolling summary loop (summarizer subscribes to TRANSCRIPT_UTTERANCE).
Phase 2: after each summary lands, evaluate lookups against the same buffer
and route the requested sources to publish COLLAB_LOOKUP cards anchored to
the triggering utterance.

The pipeline keeps its own buffer in parallel to the summarizer's so that
each stage stays self-contained — small duplication, much simpler control
flow. Phase 3+ can consolidate if it matters.
"""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timezone
from typing import Any

import httpx
import structlog

from ..analysis.types import Utterance
from ..config import Config
from ..event_bus import EventBus, Topics
from .argue import ArgueGate, evaluate_argue
from .goal import Goal, GoalStore
from .ledger import BrainLedger
from .llm import BufferedLine, CollabLLM, LookupRequest
from .providers import BrainSettings, build_providers
from .retrieval import LookupSource, build_sources
from .suggestions import SuggestionGate
from .summarizer import Summarizer
from .triggers import LookupBudget, LookupDedup

logger = structlog.get_logger(__name__)


class CollabPipeline:
    """The v2 brain.

    Built once at startup, started when capture begins. Owns the summarizer,
    the goal store, the retrieval source registry, and the rate-limit /
    dedup guards. Phase 3 adds suggestions; Phase 4 adds argue mode.
    """

    def __init__(self, ctx_config: Config, bus: EventBus) -> None:
        self._bus = bus
        self._http = httpx.AsyncClient()
        self.settings = BrainSettings(ctx_config.brain, build_providers(ctx_config.brain, client=self._http), bus)
        self.ledger = BrainLedger(bus)
        # Mic display name — used to distinguish participant mode (user
        # speaking via mic) from observer mode (WASAPI-loopback only,
        # user is silent). In observer mode we skip the suggestion LLM
        # call entirely — "you could ask / mention" is a category error
        # when the user isn't in the conversation.
        self._mic_display_name = ctx_config.capture.mic_display_name
        self.llm = CollabLLM(self.settings, self.ledger)
        self.goal_store = GoalStore.from_config(bus, ctx_config.collab)
        self.summarizer = Summarizer(
            config=ctx_config.collab,
            bus=bus,
            llm=self.llm,
            goal_store=self.goal_store,
        )
        self._sources: dict[str, LookupSource] = build_sources(ctx_config.collab)
        self._budget = LookupBudget(per_minute=ctx_config.collab.lookup_budget_per_minute)
        self._dedup = LookupDedup()
        self._suggestion_gate = SuggestionGate()
        self._argue_gate = ArgueGate()
        # Pipeline-side rolling buffer keyed by utterance id. Used by the
        # lookup loop (the summarizer has its own buffer for its own loop).
        self._buffer: deque[BufferedLine] = deque(maxlen=30)
        # Last ~10 lookups, passed into the suggestion LLM call so it
        # doesn't suggest looking up what was just looked up.
        self._recent_lookups: deque[dict[str, Any]] = deque(maxlen=10)
        self._latest_summary: dict[str, Any] | None = None
        self._listen_task: asyncio.Task[None] | None = None
        self._lookup_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._listen_task is None or self._listen_task.done():
            self._listen_task = asyncio.create_task(self._listen_utterances())
        if self._lookup_task is None or self._lookup_task.done():
            self._lookup_task = asyncio.create_task(self._lookup_loop())
        await self.summarizer.start()
        logger.info(
            "collab.pipeline.started",
            sources=list(self._sources.keys()),
            budget_per_min=self._budget._per_minute,
        )

    async def stop(self) -> None:
        """Pause the brain — cancel the summarizer, listener, and lookup
        tasks — but keep the httpx clients alive so a subsequent start()
        (which happens on every capture stop/start cycle) can reuse them.

        The alternative was rebuilding the clients on start(), but that
        loses the aclose()-owned connection pool without a clear win.
        Process teardown goes through close() instead.
        """
        await self.summarizer.stop()
        for task in (self._listen_task, self._lookup_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._listen_task = None
        self._lookup_task = None
        logger.info("collab.pipeline.stopped")

    async def close(self) -> None:
        """Terminal shutdown — called once from cli.py's uvicorn-exit
        finally block. Runs stop() then closes every httpx client the
        brain owns (own client + per-source clients)."""
        await self.stop()
        for source in self._sources.values():
            close = getattr(source, "aclose", None)
            if close is not None:
                try:
                    await close()
                except Exception:
                    logger.warning("collab.pipeline.source_close_failed", source=source.name)
        if not self._http.is_closed:
            await self._http.aclose()
        logger.info("collab.pipeline.closed")

    async def handle_utterance(self, utterance: Utterance) -> None:
        """TurnAggregator hook. Phase 2 still no-op — the buffer is fed
        from TRANSCRIPT_UTTERANCE directly. Phase 3-4 will use this for
        per-turn suggestion + argue passes."""
        return None

    @property
    def latest_summary(self) -> dict[str, Any] | None:
        return self._latest_summary

    @property
    def goal(self) -> Goal:
        return self.goal_store.current

    # ── Internals ───────────────────────────────────────────────────────────

    async def _listen_utterances(self) -> None:
        """Feed the pipeline's own buffer + cache summary snapshots."""
        try:
            async for ev in self._bus.subscribe(
                topics=[Topics.TRANSCRIPT_UTTERANCE, Topics.COLLAB_SUMMARY]
            ):
                if ev.topic == Topics.COLLAB_SUMMARY:
                    self._latest_summary = dict(ev.payload)
                    continue
                p = ev.payload
                text = (p.get("text") or "").strip()
                if not text:
                    continue
                self._buffer.append(
                    BufferedLine(
                        id=str(p.get("id", "")),
                        speaker=str(p.get("display_name") or p.get("speaker_label", "?")),
                        text=text,
                        ts=str(p.get("timestamp", "")),
                    )
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("collab.pipeline.listen_error")

    async def _lookup_loop(self) -> None:
        """Triggered off COLLAB_SUMMARY: every time the summarizer publishes
        a new snapshot, evaluate the buffer for lookup-worthy references,
        route them through the source registry, and (verbosity-permitting)
        run the additive suggestion pass.

        Subscribes separately from `_listen_utterances` so a stuck round
        can't starve the buffer-maintenance task.
        """
        try:
            async for _ev in self._bus.subscribe(topics=[Topics.COLLAB_SUMMARY]):
                snapshot = list(self._buffer)
                if len(snapshot) < 3:
                    continue
                goal = self.goal_store.current

                # ── Lookups ────────────────────────────────────────────
                if self._sources:
                    try:
                        requests = await self.llm.evaluate_lookups(
                            buffer=snapshot,
                            goal=goal,
                            enabled_sources=list(self._sources.keys()),
                        )
                    except Exception:
                        logger.exception("collab.pipeline.eval_failed")
                        requests = []
                    for req in requests:
                        await self._run_lookup(req)

                # ── Suggestion (additive layer) ────────────────────────
                # Observer mode: if the user hasn't spoken via mic in the
                # buffered window, skip the additive layer entirely.
                # "you could ask/mention" is a category error when the
                # user is a passive listener (e.g. watching a review).
                user_in_buffer = any(
                    line.speaker == self._mic_display_name for line in snapshot
                )
                if user_in_buffer and self._suggestion_gate.should_call(goal.verbosity):
                    await self._run_suggestion(snapshot, goal)

                # ── Argue mode (v0.2, opt-in) ──────────────────────────
                # Same observer-mode gate — steelman needs the user to
                # have said something to strengthen, push_back is a
                # response the user would deliver, devil's-advocate
                # posits the user as the questioner.
                if user_in_buffer and self._argue_gate.should_call(goal.argue_mode):
                    await self._run_argue(snapshot, goal)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("collab.pipeline.lookup_loop_error")

    async def _run_lookup(self, req: LookupRequest) -> None:
        source = self._sources.get(req.source)
        if source is None:
            return
        if not self._dedup.fresh(req.query, req.source):
            logger.debug("collab.lookup.dedup_skip", query=req.query, source=req.source)
            return
        if not self._budget.allow():
            logger.info(
                "collab.lookup.budget_exhausted",
                used=self._budget.used_in_window,
                query=req.query,
            )
            return
        try:
            passages = await source.query(req.query, k=1)
        except Exception:
            logger.exception("collab.lookup.source_error", source=req.source)
            return
        if not passages:
            logger.debug("collab.lookup.empty_result", query=req.query, source=req.source)
            return
        top = passages[0]
        payload = {
            "trigger_text": req.trigger_text,
            "anchor_utterance_id": req.anchor_utterance_id,
            "title": top.title,
            "body": top.body,
            "url_or_path": top.url_or_path,
            "source": top.source,
            "query": req.query,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
        await self._bus.publish(Topics.COLLAB_LOOKUP, payload)
        self._recent_lookups.append(payload)
        logger.info(
            "collab.lookup.published",
            source=top.source,
            query=req.query,
            anchor=req.anchor_utterance_id,
        )

    async def _run_argue(
        self,
        snapshot: list[BufferedLine],
        goal: Goal,
    ) -> None:
        """Run the argue pass. Reuses COLLAB_SUGGESTION as the transport
        with kind = 'argue:<mode>' so the UI can style pointed advice
        distinctly from soft suggestions without a new event topic."""
        try:
            suggestion = await evaluate_argue(
                llm=self.llm,
                mode=goal.argue_mode,
                buffer=snapshot,
                goal=goal,
                recent_lookups=list(self._recent_lookups),
                user_speaker_name=self._mic_display_name,
            )
        except Exception:
            logger.exception("collab.pipeline.argue_eval_failed", mode=goal.argue_mode)
            return
        if suggestion is None:
            return
        payload = suggestion.to_payload()
        payload["ts"] = datetime.now(timezone.utc).isoformat()
        await self._bus.publish(Topics.COLLAB_SUGGESTION, payload)
        self._argue_gate.record_publish()
        logger.info(
            "collab.argue.published",
            mode=goal.argue_mode,
            anchor=suggestion.anchor_utterance_id,
        )

    async def _run_suggestion(
        self,
        snapshot: list[BufferedLine],
        goal: Goal,
    ) -> None:
        """Evaluate the additive layer. Verbosity-gating already passed."""
        try:
            suggestion = await self.llm.evaluate_suggestion(
                buffer=snapshot,
                goal=goal,
                recent_lookups=list(self._recent_lookups),
                user_speaker_name=self._mic_display_name,
            )
        except Exception:
            logger.exception("collab.pipeline.suggestion_eval_failed")
            return
        if suggestion is None:
            return
        payload = suggestion.to_payload()
        payload["ts"] = datetime.now(timezone.utc).isoformat()
        await self._bus.publish(Topics.COLLAB_SUGGESTION, payload)
        self._suggestion_gate.record_publish()
        logger.info(
            "collab.suggestion.published",
            kind=suggestion.kind,
            anchor=suggestion.anchor_utterance_id,
        )
