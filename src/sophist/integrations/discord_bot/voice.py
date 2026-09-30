"""Voice channel connect/disconnect + the live PCM sink.

py-cord's shipped sinks (`WaveSink`, `MP3Sink`, `M4ASink`) all assume you
want a file at the end. We want raw PCM streamed in real time. This
module defines:

- `LivePCMSink` — a `discord.sinks.Sink` subclass whose `write()` forwards
  PCM packets to the `AudioRouter` instead of buffering to disk.
- `join_voice_channel(...)` / `leave_voice_channel(...)` — async helpers
  that wrap py-cord's `VoiceChannel.connect()` / `VoiceClient.disconnect()`
  with structured-log instrumentation.

The sink is imported lazily because py-cord drags in a lot of optional
deps (PyNaCl, opus loader, websockets) and a Sophist run without
`discord_bot.enabled=true` shouldn't pay that import cost.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog

from .audio_router import AudioRouter

if TYPE_CHECKING:  # pragma: no cover
    import discord

logger = structlog.get_logger(__name__)


def _import_sinks() -> Any:
    """Lazy import of discord.sinks. Raises a clear error if py-cord
    isn't installed (e.g., the user enabled discord_bot but never ran
    `uv sync` after the dependency was added)."""
    try:
        import discord  # noqa: F401
        from discord import sinks
        return sinks
    except ImportError as e:
        raise RuntimeError(
            "discord_bot.enabled=true but `py-cord` is not installed. "
            "Run `uv sync` after pulling latest, or set "
            "`discord_bot.enabled: false` in config.yaml."
        ) from e


def make_live_pcm_sink(router: AudioRouter) -> Any:
    """Build a `LivePCMSink` instance bound to the given router.

    Built as a factory so we can inherit from `discord.sinks.Sink` lazily
    (the class only exists once py-cord is imported). Returns an instance
    ready to pass to `voice_client.start_recording(sink, ...)`.
    """
    sinks_mod = _import_sinks()

    class LivePCMSink(sinks_mod.Sink):  # type: ignore[name-defined,misc]
        """Forwards decoded 48 kHz stereo s16le PCM to the AudioRouter.

        py-cord calls `write(data, user_id)` for every received 20 ms
        Opus-decoded frame. The base Sink would buffer into an in-memory
        `AudioData` per user — we override `write()` to skip that buffer
        entirely and push straight to the router.
        """

        def __init__(self, *, filters: dict[str, Any] | None = None) -> None:
            super().__init__(filters=filters)
            self._router = router

        # py-cord's Sink.write contract: `write(self, data: bytes, user: int)`.
        # The `user` parameter is a snowflake (int user_id), NOT a Member —
        # we resolve display names via the bot's member cache elsewhere.
        def write(self, data: bytes, user: int) -> None:  # type: ignore[override]
            self._router.push(user, data)

        # py-cord's default cleanup tries to read the buffered AudioData
        # files we never wrote. Override to a no-op so close() doesn't
        # error at recording-stop time.
        def cleanup(self) -> None:  # type: ignore[override]
            self.finished = True

        def format_audio(self, audio: Any) -> Any:  # type: ignore[override]
            # The base class' format_audio path is unused — we never
            # produce file artifacts. Return the input unchanged so any
            # py-cord internal that calls it doesn't blow up.
            return audio

    return LivePCMSink()


async def join_voice_channel(
    bot: Any,
    channel_id: int,
    *,
    guild_id: int = 0,
) -> Any:
    """Connect to a voice channel by snowflake ID. Returns the VoiceClient.

    Raises ValueError if the channel isn't a voice channel or the bot
    doesn't have access. Raises whatever py-cord raises on a connection
    failure (TimeoutError, ClientException) so callers can surface
    actionable messages.
    """
    channel = bot.get_channel(channel_id)
    if channel is None:
        # Fall through to REST fetch in case it isn't cached yet.
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception as e:
            raise ValueError(
                f"Bot cannot see channel {channel_id}. Has it been invited "
                f"to the guild and given View Channel permission?"
            ) from e
    if not _is_voice_channel(channel):
        raise ValueError(
            f"Channel {channel_id} ({getattr(channel, 'name', '?')}) is not "
            f"a voice channel."
        )
    if guild_id and getattr(getattr(channel, "guild", None), "id", None) != guild_id:
        raise ValueError(
            f"Channel {channel_id} ({getattr(channel, 'name', '?')}) is not in "
            f"the configured guild (discord_bot.guild_id={guild_id})."
        )
    # Don't reconnect if already in this channel — return the existing client.
    existing = channel.guild.voice_client
    if existing is not None and getattr(existing.channel, "id", None) == channel_id:
        logger.info(
            "discord_bot.voice_already_connected",
            channel_id=channel_id,
            channel_name=channel.name,
        )
        return existing
    logger.info(
        "discord_bot.voice_connecting",
        channel_id=channel_id,
        channel_name=channel.name,
    )
    voice_client = await channel.connect()
    logger.info(
        "discord_bot.voice_connected",
        channel_id=channel_id,
        channel_name=channel.name,
    )
    return voice_client


async def leave_voice_channel(voice_client: Any) -> None:
    """Disconnect cleanly. Idempotent — no-op if already disconnected."""
    if voice_client is None:
        return
    if not getattr(voice_client, "is_connected", lambda: False)():
        return
    try:
        await voice_client.disconnect(force=False)
    except Exception as e:
        logger.warning("discord_bot.voice_disconnect_failed", error=str(e))


def _is_voice_channel(channel: Any) -> bool:
    """Duck-type check (don't import discord.ChannelType at module load)."""
    import discord
    return isinstance(channel, discord.VoiceChannel | discord.StageChannel)
