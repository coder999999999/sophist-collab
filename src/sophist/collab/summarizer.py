"""Rolling-summary loop.

Lifted from analysis/synthesizer.py — same shape, but goal-driven instead
of persona-driven. Subscribes to TRANSCRIPT_UTTERANCE, maintains a rolling
buffer of recent lines, every `summary_interval_seconds` asks the LLM for
a `{now, recent_bullets}` structured summary, publishes COLLAB_SUMMARY.

Publishes a `COLLAB_SUMMARY` payload:
    {
      "now": "<one neutral sentence>",
      "recent_bullets": ["<bullet 1>", ...],
      "lines_seen": <int>,
      "ts": "<iso8601>",
    }
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone

import structlog

from ..config import CollabConfig
from ..event_bus import EventBus, Topics
from .goal import GoalStore
from .llm import BufferedLine, CollabLLM

logger = structlog.get_logger(__name__)


@dataclass
class Summarizer:
    config: CollabConfig
    bus: EventBus
    llm: CollabLLM
    goal_store: GoalStore
    buffer_size: int = 30
    _buffer: deque[BufferedLine] = field(default_factory=lambda: deque(maxlen=30))
    _listen_task: asyncio.Task[None] | None = None
    _loop_task: asyncio.Task[None] | None = None

    def __post_init__(self) -> None:
        self._buffer = deque(maxlen=self.buffer_size)

    async def start(self) -> None:
        if self.config.summary_interval_seconds <= 0:
            logger.info("collab.summarizer.disabled")
            return
        if self._listen_task is not None and not self._listen_task.done():
            await self.stop()
        self._buffer.clear()
        self._listen_task = asyncio.create_task(self._listen())
        self._loop_task = asyncio.create_task(self._loop())
        logger.info(
            "collab.summarizer.started",
            interval_s=self.config.summary_interval_seconds,
            buffer_size=self.buffer_size,
        )

    async def stop(self) -> None:
        for task in (self._listen_task, self._loop_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._listen_task = None
        self._loop_task = None

    async def _listen(self) -> None:
        """Maintain the rolling buffer from live transcript events."""
        try:
            async for ev in self.bus.subscribe(topics=[Topics.TRANSCRIPT_UTTERANCE]):
                p = ev.payload
                speaker = p.get("display_name") or p.get("speaker_label", "?")
                text = (p.get("text") or "").strip()
                if not text:
                    continue
                self._buffer.append(
                    BufferedLine(
                        id=str(p.get("id", "")),
                        speaker=str(speaker),
                        text=text,
                        ts=str(p.get("timestamp", "")),
                    )
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("collab.summarizer.listen_error")

    async def _loop(self) -> None:
        """Periodically summarize and publish."""
        interval = float(self.config.summary_interval_seconds)
        try:
            while True:
                await asyncio.sleep(interval)
                # Need at least a few lines to say anything useful.
                if len(self._buffer) < 3:
                    continue
                snapshot = list(self._buffer)
                goal = self.goal_store.current
                try:
                    summary = await self.llm.summarize(snapshot, goal)
                except Exception:
                    logger.exception("collab.summarizer.summarize_failed")
                    continue
                if summary is None:
                    continue
                payload = summary.to_payload()
                payload["lines_seen"] = len(snapshot)
                payload["ts"] = datetime.now(timezone.utc).isoformat()
                await self.bus.publish(Topics.COLLAB_SUMMARY, payload)
        except asyncio.CancelledError:
            raise
