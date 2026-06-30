"""Post Sophist collab output back to a configured Discord text channel.

Subscribes to the v2 collab topics: `COLLAB_LOOKUP`, `COLLAB_SUGGESTION`,
and `COLLAB_SUMMARY`. Formats each into an embed, throttles per-kind, and
drops excess into a small burst absorber so a flood can't push the bot
into a 30s+ rate-limit window. Default off — `set_enabled(True)` to start
posting.

Phase 0 embed shape is a deliberate placeholder: title + a short text body.
Phase 1 rewrites the embed builders once the actual collab payloads are
flowing and we know which fields belong on the card.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

import structlog

from ...config import DiscordBotConfig
from ...event_bus import EventBus, Topics

logger = structlog.get_logger(__name__)

# Burst queue for outbound posts. If the queue fills (channel rate-limited,
# Discord slow, etc.) we drop the OLDEST entry — newer cards are more
# relevant.
_QUEUE_MAXSIZE = 10

# Per-kind embed colors. Soft palette — these are co-pilot nudges, not
# alerts; the visual weight should match.
_LOOKUP_COLOR = 0x3498DB      # blue — informational
_SUGGESTION_COLOR = 0x9B59B6  # purple — additive
_SUMMARY_COLOR = 0x7F8C8D     # slate — passive recap


@dataclass
class _ResultPostJob:
    kind: str  # "lookup" | "suggestion" | "summary"
    payload: dict[str, Any]


@dataclass
class ResultPoster:
    """Subscribes to the analysis bus and posts embeds to Discord."""

    bus: EventBus
    config: DiscordBotConfig
    # `_bot` is the py-cord client. Untyped here to keep py-cord out of
    # the import graph when the bot isn't enabled.
    _bot: Any = None
    _enabled: bool = False
    _channel_id: int = 0
    _queue: asyncio.Queue[_ResultPostJob] = field(
        default_factory=lambda: asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
    )
    _subscriber_task: asyncio.Task[None] | None = None
    _worker_task: asyncio.Task[None] | None = None
    _last_post_per_kind: dict[str, float] = field(default_factory=dict)
    _stopped: bool = False

    def __post_init__(self) -> None:
        # Initial enabled state mirrors the config flag. `set_enabled()`
        # at runtime overrides per the toggle UX.
        self._enabled = self.config.post_results_enabled
        self._channel_id = self.config.results_text_channel_id

    # ── Lifecycle ───────────────────────────────────────────────────────────

    async def start(self, bot: Any) -> None:
        """Start subscribing to the bus and the worker that posts to Discord.

        Safe to call even if posting is currently disabled — the worker
        respects `_enabled` at job time, and starting it now means
        flipping the toggle on later has immediate effect.
        """
        self._bot = bot
        self._stopped = False
        self._subscriber_task = asyncio.create_task(self._subscriber_loop())
        self._worker_task = asyncio.create_task(self._worker_loop())
        logger.info(
            "discord_bot_poster.started",
            enabled=self._enabled,
            channel_id=self._channel_id,
        )

    async def stop(self) -> None:
        self._stopped = True
        for task in (self._subscriber_task, self._worker_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._subscriber_task = None
        self._worker_task = None
        logger.info("discord_bot_poster.stopped")

    # ── Toggle / state ──────────────────────────────────────────────────────

    def set_enabled(self, enabled: bool) -> bool:
        """Flip the posting toggle. Returns the effective new state
        (which may be False even when `enabled=True` if the channel ID
        is unset)."""
        if enabled and self._channel_id <= 0:
            logger.warning(
                "discord_bot_poster.no_channel",
                hint="Set discord_bot.results_text_channel_id in config.",
            )
            self._enabled = False
            return False
        self._enabled = enabled
        logger.info("discord_bot_poster.toggle", enabled=enabled)
        return enabled

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def channel_id(self) -> int:
        return self._channel_id

    # ── Bus subscription ────────────────────────────────────────────────────

    async def _subscriber_loop(self) -> None:
        try:
            async for ev in self.bus.subscribe(
                topics=[
                    Topics.COLLAB_LOOKUP,
                    Topics.COLLAB_SUGGESTION,
                    Topics.COLLAB_SUMMARY,
                ]
            ):
                if self._stopped or not self._enabled:
                    continue
                kind = _kind_for_topic(ev.topic)
                # Throttle per-kind. Newer events for a given kind only
                # land if the floor has elapsed since the last post.
                floor = self._floor_seconds(kind)
                now = time.monotonic()
                last = self._last_post_per_kind.get(kind, 0.0)
                if now - last < floor:
                    await self.bus.publish(
                        Topics.DISCORD_BOT_POST,
                        {
                            "channel_id": self._channel_id,
                            "message_id": None,
                            "kind": kind,
                            "success": False,
                            "throttled": True,
                            "dropped": False,
                            "error": None,
                        },
                    )
                    continue
                self._last_post_per_kind[kind] = now
                job = _ResultPostJob(kind=kind, payload=dict(ev.payload))
                try:
                    self._queue.put_nowait(job)
                except asyncio.QueueFull:
                    # Drop oldest, push newest. Newer analyses are more
                    # relevant than stale ones queued behind a rate limit.
                    try:
                        self._queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                    try:
                        self._queue.put_nowait(job)
                    except asyncio.QueueFull:
                        pass
                    await self.bus.publish(
                        Topics.DISCORD_BOT_POST,
                        {
                            "channel_id": self._channel_id,
                            "message_id": None,
                            "kind": kind,
                            "success": False,
                            "throttled": False,
                            "dropped": True,
                            "error": "queue_full",
                        },
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("discord_bot_poster.subscriber_crashed")

    def _floor_seconds(self, kind: str) -> float:
        # Summary fires periodically already; treat it like the v1
        # synthesis throttle. Lookups + suggestions share the regular
        # post-interval floor.
        if kind == "summary":
            return self.config.min_synthesis_interval_seconds
        return self.config.min_post_interval_seconds

    # ── Worker (posts to Discord) ───────────────────────────────────────────

    async def _worker_loop(self) -> None:
        try:
            while not self._stopped:
                job = await self._queue.get()
                if self._stopped or not self._enabled or self._channel_id <= 0:
                    continue
                channel = await self._resolve_channel()
                if channel is None:
                    continue
                try:
                    embed = self._build_embed(job)
                except Exception:
                    logger.exception(
                        "discord_bot_poster.embed_build_failed",
                        kind=job.kind,
                    )
                    continue
                try:
                    msg = await channel.send(embed=embed)
                    await self.bus.publish(
                        Topics.DISCORD_BOT_POST,
                        {
                            "channel_id": self._channel_id,
                            "message_id": getattr(msg, "id", None),
                            "kind": job.kind,
                            "success": True,
                            "throttled": False,
                            "dropped": False,
                            "error": None,
                        },
                    )
                except Exception as e:
                    logger.warning(
                        "discord_bot_poster.send_failed",
                        kind=job.kind,
                        error=str(e),
                    )
                    await self.bus.publish(
                        Topics.DISCORD_BOT_POST,
                        {
                            "channel_id": self._channel_id,
                            "message_id": None,
                            "kind": job.kind,
                            "success": False,
                            "throttled": False,
                            "dropped": False,
                            "error": str(e),
                        },
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("discord_bot_poster.worker_crashed")

    async def _resolve_channel(self) -> Any | None:
        if self._bot is None or self._channel_id <= 0:
            return None
        channel = self._bot.get_channel(self._channel_id)
        if channel is not None:
            return channel
        try:
            return await self._bot.fetch_channel(self._channel_id)
        except Exception as e:
            logger.warning(
                "discord_bot_poster.channel_unreachable",
                channel_id=self._channel_id,
                error=str(e),
            )
            return None

    # ── Embed construction ──────────────────────────────────────────────────

    def _build_embed(self, job: _ResultPostJob) -> Any:
        import discord
        return _build_collab_embed(job.kind, job.payload, discord)


def _kind_for_topic(topic: str) -> str:
    if topic == Topics.COLLAB_LOOKUP:
        return "lookup"
    if topic == Topics.COLLAB_SUGGESTION:
        return "suggestion"
    return "summary"


def _ellipsize(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    # Try to break on a word boundary; fall back to a hard cut.
    cut = text[: max_len - 1]
    sp = cut.rfind(" ")
    if sp > max_len // 2:
        cut = cut[:sp]
    return cut.rstrip() + "…"


def _build_collab_embed(kind: str, payload: dict[str, Any], discord: Any) -> Any:
    """Placeholder embed builder for Phase 0.

    Pulls a title-ish field and a body-ish field out of the payload and
    renders them. The Phase 1 rewrite picks proper anchor/quote/source
    formatting once the collab pipeline is publishing real payloads.
    """
    if kind == "lookup":
        title = f"Lookup · {payload.get('title') or payload.get('source') or 'result'}"
        body = payload.get("body") or payload.get("url") or "—"
        color = _LOOKUP_COLOR
    elif kind == "suggestion":
        title = f"Suggestion · {payload.get('kind') or 'note'}"
        body = payload.get("text") or "—"
        color = _SUGGESTION_COLOR
    else:  # summary
        title = "Conversation so far"
        bullets = payload.get("recent_bullets") or []
        now_line = payload.get("now") or ""
        body_parts: list[str] = []
        if now_line:
            body_parts.append(str(now_line))
        if bullets:
            body_parts.append("\n".join(f"• {b}" for b in bullets))
        body = "\n\n".join(body_parts) or "—"
        color = _SUMMARY_COLOR
    return discord.Embed(
        title=_ellipsize(title, 256),
        description=_ellipsize(str(body), 1500),
        color=color,
    )
