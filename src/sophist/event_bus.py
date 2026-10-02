"""Async in-memory pub/sub.

All cross-module events flow through here. WebSocket handler subscribes
to forward events to the browser; analysis pipeline subscribes to transcript
events; etc.

Single-process v1. If we ever go multi-process, swap for Redis/NATS.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


@dataclass(slots=True)
class Event:
    topic: str
    payload: dict[str, Any]


class EventBus:
    def __init__(self) -> None:
        self._topic_queues: dict[str, list[asyncio.Queue[Event]]] = defaultdict(list)
        self._wildcard_queues: list[asyncio.Queue[Event]] = []
        self._lock = asyncio.Lock()

    async def publish(self, topic: str, payload: dict[str, Any]) -> None:
        event = Event(topic=topic, payload=payload)
        async with self._lock:
            queues = list(self._topic_queues.get(topic, ())) + list(self._wildcard_queues)
        for q in queues:
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                logger.warning("event_bus.queue_full", topic=topic)

    async def open_queue(
        self,
        topics: list[str] | None = None,
        maxsize: int = 256,
    ) -> asyncio.Queue[Event]:
        """Register a subscriber queue and return it. The registration is
        complete when this returns, so events published afterwards are
        guaranteed to land. Pair with `close_queue`."""
        queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=maxsize)
        async with self._lock:
            if topics is None:
                self._wildcard_queues.append(queue)
            else:
                for t in topics:
                    self._topic_queues[t].append(queue)
        return queue

    async def close_queue(
        self,
        queue: asyncio.Queue[Event],
        topics: list[str] | None = None,
    ) -> None:
        async with self._lock:
            if topics is None:
                if queue in self._wildcard_queues:
                    self._wildcard_queues.remove(queue)
            else:
                for t in topics:
                    if queue in self._topic_queues[t]:
                        self._topic_queues[t].remove(queue)

    async def subscribe(
        self,
        topics: list[str] | None = None,
        maxsize: int = 256,
    ) -> AsyncIterator[Event]:
        """Subscribe to specific topics, or all if topics is None."""
        queue = await self.open_queue(topics, maxsize)
        try:
            while True:
                yield await queue.get()
        finally:
            await self.close_queue(queue, topics)


class Topics:
    TRANSCRIPT_UTTERANCE = "transcript.utterance"
    # Live provisional text while someone is still talking (WP7). Payload
    # {stream: loopback|mic|bot, text, is_user, ts}; empty text clears the
    # stream's live line. Never quoted by plays (docs/sidekick-contract.md).
    TRANSCRIPT_PARTIAL = "transcript.partial"
    ANALYSIS_RESULT = "analysis.result"
    ANALYSIS_FALLACY = "analysis.fallacy_hit"
    ANALYSIS_COUNTER = "analysis.counter"
    ANALYSIS_TALKING_POINT = "analysis.talking_point"
    ANALYSIS_CONCESSION = "analysis.concession"
    PERSONA_CHANGED = "persona.changed"
    SPEAKER_RENAMED = "speaker.renamed"
    SPEAKER_CONFIDENCE = "speaker.confidence_update"
    # Fired when a low-confidence Speaker_X is folded into another from the
    # dev console Speakers tab. Payload: {src_label, dst_label, dst_display}.
    # The frontend listens and relabels past utterances in the chat stream.
    SPEAKER_MERGED = "speaker.merged"
    CAPTURE_STATE = "capture.state"
    ERROR = "error"
    # Dev console event types (P5)
    LOG_ENTRY = "log.entry"
    LLM_CALL_STARTED = "llm.call_started"
    LLM_CALL_FINISHED = "llm.call_finished"
    LLM_CALL_SKIPPED = "llm.call_skipped"
    PIPELINE_METRICS = "pipeline.stage_metrics"
    CONVERSATION_SYNTHESIS = "conversation.synthesis"
    # Discord RPC integration: connection state, current voice channel + members,
    # active speakers. Payload mirrors DiscordRPCClient.snapshot().
    DISCORD_STATE = "discord.state"
    # Fired by TurnAggregator when a turn is flushed (analyzed or skipped).
    # Payload: {utterance_ids: list[str], analyzed: bool, reason: str | None}.
    # Lets the UI clear the "analyzing…" shimmer on cards that won't
    # receive their own analysis result (skipped turns, or middle cards
    # in a multi-utterance analyzed turn).
    TURN_AGGREGATED = "turn.aggregated"
    # Server-side Discord bot integration. Payload mirrors
    # DiscordBotClient.snapshot(): gateway connection, voice channel state,
    # recording state, member list with display names.
    DISCORD_BOT_STATE = "discord_bot.state"
    # Live per-user audio activity from the bot's voice receive. Payload:
    # {user_id, display_name, speaking: bool, peak_db: float}. Throttled
    # to ~2Hz so the dev console can show a "who's talking" indicator
    # without saturating the bus. Distinct from DISCORD_STATE's
    # SPEAKING events (which come from RPC, not the bot).
    DISCORD_BOT_AUDIO_ACTIVITY = "discord_bot.audio_activity"
    # Result of an outbound post by the bot's poster. Payload:
    # {channel_id, message_id, kind: "analysis"|"synthesis", success: bool,
    # error: str | null, throttled: bool, dropped: bool}. Drives the
    # dev console's "Bot" tab post-history view.
    DISCORD_BOT_POST = "discord_bot.post"
    # Sidekick v3 brain (payloads frozen in docs/sidekick-contract.md).
    # topic: fast-lane topic line + mode + beat break + catch-up quotes.
    # play: one grounded, quote-anchored play (fast or deep lane).
    # goal_changed: {text, mode_override, chattiness}.
    # act_state: progress of a tap action (running → done | error).
    COLLAB_TOPIC = "collab.topic"
    COLLAB_PLAY = "collab.play"
    COLLAB_GOAL_CHANGED = "collab.goal_changed"
    # wrap: end-of-session highlights, published after capture stops.
    COLLAB_WRAP = "collab.wrap"
    # prizes: live prize holders during the call (tiny icons by names).
    COLLAB_PRIZES = "collab.prizes"
    # line_tags: new tags on transcript lines (joking, sarcastic, feelings).
    COLLAB_LINE_TAGS = "collab.line_tags"
    BRAIN_ACT_STATE = "brain.act_state"
    # Brain ledger (sidekick v3, docs/sidekick-contract.md): one event per
    # LLM call with tokens / latency / dollars.
    BRAIN_CALL = "brain.call"
    # Jev gate trace: every score behind one gate decision and what the
    # fast lane did with it (dev console Gate tab).
    BRAIN_GATE = "brain.gate"
    # Same payload as GET /api/brain/settings, after a runtime change.
    BRAIN_SETTINGS_CHANGED = "brain.settings_changed"
