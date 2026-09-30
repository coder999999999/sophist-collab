"""Top-level Discord bot client. Owns the py-cord bot instance.

Three independent lifecycle layers:

* **Gateway connection** (process lifetime): `start()` spawns a background
  task that runs `await bot.start(token)`. py-cord handles gateway
  reconnects internally.
* **Voice connection** (per-session): `join_voice(channel_id)` enters a
  voice channel and posts a public disclosure; refuses to stay if the
  post fails. `leave_voice()` exits.
* **Recording** (sub-session): `start_recording_session()` flips Sophist's
  capture source to bot and starts the sink + per-user pipelines. The
  bot's nickname shows "[TRANSCRIBING]" while it runs; if the nickname
  can't be set, it refuses to transcribe.
  `stop_recording_session()` halts but stays in voice.

When recording is active, the local RPC integration (if any) is forced
to mode="off" so the two don't race to label the same speaker. Mode
is restored when recording stops or the bot disconnects.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

import structlog

from ...config import DiscordBotConfig
from ...event_bus import EventBus, Topics
from .audio_router import AudioRouter
from .consent import DisclosureError, post_disclosure, restore_nickname, set_recording_nickname
from .poster import ResultPoster
from .voice import (
    join_voice_channel,
    leave_voice_channel,
    make_live_pcm_sink,
)

if TYPE_CHECKING:
    from ...context import Context
    from .orchestrator import BotCaptureOrchestrator

logger = structlog.get_logger(__name__)


@dataclass
class _MemberInfo:
    user_id: int
    display: str
    mute: bool = False
    deaf: bool = False
    speaking: bool = False
    avatar_url: str | None = None


@dataclass
class DiscordBotClient:
    """Top-level bot lifecycle coordinator."""

    ctx: "Context"
    bus: EventBus
    config: DiscordBotConfig

    # Public state — readable from outside.
    connected: bool = False
    in_voice: bool = False
    recording: bool = False
    current_voice_channel_id: int | None = None
    current_voice_channel_name: str | None = None
    members: dict[int, _MemberInfo] = field(default_factory=dict)

    # Internal — py-cord objects, lazily imported.
    _bot: Any = None
    _bot_task: asyncio.Task[None] | None = None
    _voice_client: Any = None
    _sink: Any = None
    _router: AudioRouter | None = None
    _poster: ResultPoster | None = None
    _cog: Any = None
    _ready_event: asyncio.Event = field(default_factory=asyncio.Event)
    # Saved RPC mode before bot recording took over. Restored on stop.
    _saved_rpc_mode: Literal["auto", "on", "off"] | None = None
    # Nickname to put back when transcription stops (None = no nickname).
    _saved_nick: str | None = None
    _nick_set: bool = False

    # ── Public API ──────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Connect to Discord gateway and register commands. Idempotent."""
        if self._bot is not None:
            return
        if not self.config.enabled:
            logger.info("discord_bot.disabled_by_config")
            return
        if not self.config.token:
            raise RuntimeError(
                "discord_bot.enabled=true but token is empty. Set it in "
                "config.yaml or disable the integration."
            )
        if not self.config.guild_id:
            raise RuntimeError(
                "discord_bot.enabled=true but guild_id is 0. Set it in "
                "config.yaml — see the comment block there for how."
            )

        try:
            import discord
        except ImportError as e:
            raise RuntimeError(
                "py-cord is not installed. Run `uv sync` after pulling "
                "latest, or set discord_bot.enabled: false in config.yaml."
            ) from e

        # Verify Opus is loadable before we go further. Without it,
        # voice receive will silently produce no audio.
        try:
            from discord import opus
            if not opus.is_loaded():
                # py-cord ships libopus in its wheel on Windows but the
                # auto-loader has occasionally missed it. Try the explicit
                # load.
                try:
                    opus._load_default()
                except Exception:
                    pass
            if not opus.is_loaded():
                raise RuntimeError(
                    "Opus library not loaded. py-cord's voice receive needs "
                    "libopus. On Windows the wheel bundles it; reinstall "
                    "py-cord with `uv pip install --force-reinstall py-cord[voice]`."
                )
        except RuntimeError:
            raise
        except Exception as e:  # pragma: no cover — defensive
            logger.warning("discord_bot.opus_check_failed", error=str(e))

        intents = discord.Intents.default()
        intents.members = True
        intents.voice_states = True

        self._bot = discord.Bot(intents=intents)
        self._wire_events()

        # Build the cog and add it. Slash commands register on bot.ready
        # when guild_ids is provided.
        from .commands import build_sophist_cog
        self._cog = build_sophist_cog(self.ctx, self)
        self._bot.add_cog(self._cog)

        # Poster lives for the entire bot lifetime — it subscribes to
        # the bus as soon as the bot is up so toggling on later has
        # immediate effect.
        self._poster = ResultPoster(bus=self.bus, config=self.config)

        # Spawn the gateway task. py-cord auto-handles reconnects internally.
        self._ready_event = asyncio.Event()
        self._bot_task = asyncio.create_task(
            self._bot_runner(),
            name="discord_bot_runner",
        )
        # Wait briefly for the bot to be ready so callers can immediately
        # use join_voice etc. Don't block forever — if the gateway fails,
        # the runner emits an error and the user will see it in logs.
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=30.0)
            self.connected = True
            await self._poster.start(self._bot)
            await self._publish_state()
            logger.info(
                "discord_bot.ready",
                user=str(self._bot.user) if self._bot.user else "?",
                guild_id=self.config.guild_id,
            )
        except asyncio.TimeoutError:
            logger.warning("discord_bot.ready_timeout")

    async def stop(self) -> None:
        """Tear down: stop recording, leave voice, close gateway."""
        await self.stop_recording_session()
        await self.leave_voice()
        if self._poster is not None:
            await self._poster.stop()
            self._poster = None
        if self._bot is not None:
            try:
                await self._bot.close()
            except Exception as e:
                logger.warning("discord_bot.close_failed", error=str(e))
        if self._bot_task is not None and not self._bot_task.done():
            try:
                await asyncio.wait_for(self._bot_task, timeout=5.0)
            except (asyncio.TimeoutError, Exception):
                self._bot_task.cancel()
                try:
                    await self._bot_task
                except (asyncio.CancelledError, Exception):
                    pass
        self._bot_task = None
        self._bot = None
        self.connected = False
        self.in_voice = False
        self.recording = False
        await self._publish_state()

    # ── Voice channel control ───────────────────────────────────────────────

    async def join_voice(self, channel_id: int, *, reply_ctx: Any = None) -> None:
        """Connect to a voice channel. Post the consent disclosure."""
        if self._bot is None:
            raise RuntimeError("Bot is not connected to Discord.")
        # If already in a different channel, leave first.
        if self._voice_client is not None and self._voice_client.is_connected():
            current = getattr(self._voice_client.channel, "id", None)
            if current == channel_id:
                return  # already there
            await leave_voice_channel(self._voice_client)
            self._voice_client = None

        self._voice_client = await join_voice_channel(
            self._bot, channel_id, guild_id=self.config.guild_id
        )
        channel = self._voice_client.channel
        self.in_voice = True
        self.current_voice_channel_id = channel.id
        self.current_voice_channel_name = getattr(channel, "name", "?")
        self._refresh_members_from_channel()

        # Tell the channel. Required by Discord's developer terms and by
        # all-party-consent laws, so it fails closed: no notice, no bot.
        posted = await post_disclosure(
            self._bot,
            self.config.disclosure_message,
            self.config.disclosure_text_channel_id,
            voice_channel=channel,
            reply_ctx=reply_ctx,
        )
        if not posted:
            await self.leave_voice()
            raise DisclosureError(
                "Left the voice channel: couldn't post the transcription notice. "
                "Give the bot Send Messages in the voice channel's chat, or set "
                "discord_bot.disclosure_text_channel_id to a channel it can post in."
            )
        await self._publish_state()
        logger.info(
            "discord_bot.joined_voice",
            channel_id=channel_id,
            channel_name=self.current_voice_channel_name,
        )

    async def leave_voice(self) -> None:
        """Stop recording (if active) and disconnect from voice."""
        await self.stop_recording_session()
        await leave_voice_channel(self._voice_client)
        self._voice_client = None
        self.in_voice = False
        self.current_voice_channel_id = None
        self.current_voice_channel_name = None
        self.members.clear()
        await self._publish_state()
        logger.info("discord_bot.left_voice")

    # ── Recording control ───────────────────────────────────────────────────

    async def start_recording_session(self) -> None:
        """Begin per-user audio capture + analysis."""
        if not self.in_voice or self._voice_client is None:
            raise RuntimeError("Bot is not in a voice channel. Call join_voice first.")
        if self.recording:
            return
        if self.ctx.bot_orchestrator is None:
            raise RuntimeError(
                "BotCaptureOrchestrator not initialized. Check cli.py wire-up."
            )

        # Show "[TRANSCRIBING]" in the member list before any audio is
        # received. Raises DisclosureError (a RuntimeError) when it can't.
        guild = getattr(self._voice_client.channel, "guild", None)
        self._saved_nick = await set_recording_nickname(guild, self.config.recording_nickname)
        self._nick_set = True

        # Suspend RPC for the duration so we don't have two integrations
        # racing to label the same speaker.
        if self.ctx.discord_rpc is not None:
            self._saved_rpc_mode = self.ctx.discord_rpc.mode
            self.ctx.discord_rpc.set_mode("off")
            logger.info(
                "discord_bot.rpc_suspended",
                prior_mode=self._saved_rpc_mode,
            )

        # Stop the WASAPI orchestrator if it happens to be running.
        if self.ctx.orchestrator is not None:
            try:
                await self.ctx.orchestrator.stop()
            except Exception:
                logger.exception("discord_bot.wasapi_stop_failed")

        # Spin up the router. Per-user tasks attach as audio packets arrive.
        loop = asyncio.get_running_loop()
        self._router = AudioRouter(loop=loop)
        self._router.start()

        # Seed the router with currently-known users so per-user processing
        # tasks spawn immediately rather than waiting for first SPEAKING.
        for user_id in self.members:
            self._router._ensure_user(user_id)

        # Start the bot-mode capture orchestrator. members maps user_id →
        # display name; orchestrator reads it at utterance-construction time.
        await self.ctx.bot_orchestrator.start(
            router=self._router,
            members_provider=self._member_display_map(),
        )

        # Now actually start receiving audio.
        sink = make_live_pcm_sink(self._router)
        self._sink = sink
        self._voice_client.start_recording(
            sink,
            self._recording_finished_callback,
        )

        self.ctx.capture_source = "bot"
        self.recording = True
        await self._publish_state()
        logger.info(
            "discord_bot.recording_started",
            channel_id=self.current_voice_channel_id,
            members=len(self.members),
        )

    async def stop_recording_session(self) -> None:
        """Halt recording. Stay in voice."""
        if not self.recording:
            return
        if self._voice_client is not None:
            try:
                self._voice_client.stop_recording()
            except Exception as e:
                logger.warning("discord_bot.stop_recording_failed", error=str(e))
        if self.ctx.bot_orchestrator is not None:
            try:
                await self.ctx.bot_orchestrator.stop()
            except Exception:
                logger.exception("discord_bot.bot_orchestrator_stop_failed")
        if self._router is not None:
            await self._router.stop()
            self._router = None
        self._sink = None
        self.recording = False
        if self._nick_set and self._voice_client is not None:
            await restore_nickname(getattr(self._voice_client.channel, "guild", None), self._saved_nick)
        self._nick_set = False
        self._saved_nick = None
        # Restore RPC mode if we changed it.
        if (
            self.ctx.discord_rpc is not None
            and self._saved_rpc_mode is not None
        ):
            try:
                self.ctx.discord_rpc.set_mode(self._saved_rpc_mode)
                logger.info(
                    "discord_bot.rpc_restored",
                    mode=self._saved_rpc_mode,
                )
            except Exception:
                logger.warning("discord_bot.rpc_restore_failed")
            self._saved_rpc_mode = None
        await self._publish_state()
        logger.info("discord_bot.recording_stopped")

    @staticmethod
    async def _recording_finished_callback(sink: Any, *_: Any) -> None:
        """py-cord invokes this after `voice_client.stop_recording()` so
        the sink can finalize. We have nothing to finalize — the live
        pipeline already published every utterance — but py-cord requires
        the callback to exist."""
        logger.debug("discord_bot.recording_callback")

    # ── Toggles / state ─────────────────────────────────────────────────────

    def set_post_results(self, enabled: bool) -> bool:
        if self._poster is None:
            return False
        return self._poster.set_enabled(enabled)

    @property
    def post_results_enabled(self) -> bool:
        return self._poster.enabled if self._poster is not None else False

    def snapshot(self) -> dict[str, Any]:
        """For /api/discord_bot/state and the dev console Bot tab."""
        return {
            "enabled": self.config.enabled,
            "connected": self.connected,
            "in_voice": self.in_voice,
            "voice_channel_id": self.current_voice_channel_id,
            "voice_channel_name": self.current_voice_channel_name,
            "recording": self.recording,
            "post_results": self.post_results_enabled,
            "results_channel_id": self.config.results_text_channel_id,
            "members": [
                {
                    "user_id": m.user_id,
                    "display": m.display,
                    "avatar_url": m.avatar_url,
                    "mute": m.mute,
                    "deaf": m.deaf,
                    "speaking": m.speaking,
                }
                for m in self.members.values()
            ],
        }

    # ── Bot event wiring ────────────────────────────────────────────────────

    def _wire_events(self) -> None:
        bot = self._bot
        assert bot is not None

        @bot.event
        async def on_ready() -> None:  # type: ignore[unused-ignore]
            logger.info(
                "discord_bot.on_ready",
                user=str(bot.user),
                guild_count=len(bot.guilds),
            )
            self._ready_event.set()

        @bot.event
        async def on_voice_state_update(
            member: Any,
            before: Any,
            after: Any,
        ) -> None:  # type: ignore[unused-ignore]
            # Bot's own voice state changes — handle disconnects.
            if bot.user is not None and member.id == bot.user.id:
                if before.channel is not None and after.channel is None:
                    # Bot was kicked or disconnected.
                    logger.warning(
                        "discord_bot.self_disconnected",
                        prev_channel=getattr(before.channel, "name", "?"),
                    )
                    # Don't auto-rejoin — that's a footgun if the kick was deliberate.
                    await self._handle_self_disconnect()
                return

            # Other members joining/leaving/muting in our channel.
            if self.current_voice_channel_id is None:
                return
            target = self.current_voice_channel_id
            was_in = before.channel is not None and before.channel.id == target
            is_in = after.channel is not None and after.channel.id == target

            if is_in:
                # Insert or refresh.
                self.members[member.id] = _MemberInfo(
                    user_id=member.id,
                    display=_member_display(member),
                    avatar_url=_member_avatar_url(member),
                    mute=bool(after.mute or after.self_mute),
                    deaf=bool(after.deaf or after.self_deaf),
                    speaking=self.members.get(member.id, _MemberInfo(member.id, "")).speaking,
                )
                # Spawn a processing task lazily — orchestrator might
                # not be running yet, in which case it's a no-op.
                if (
                    self.ctx.bot_orchestrator is not None
                    and self.recording
                ):
                    self.ctx.bot_orchestrator.ensure_user_task(member.id)
            elif was_in:
                self.members.pop(member.id, None)
                if (
                    self.ctx.bot_orchestrator is not None
                    and self.recording
                ):
                    self.ctx.bot_orchestrator.release_user(member.id)

            await self._publish_state()

    async def _bot_runner(self) -> None:
        """Drive `bot.start(token)`. Runs for the entire process lifetime."""
        try:
            await self._bot.start(self.config.token)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("discord_bot.gateway_crashed")
            await self.bus.publish(
                Topics.ERROR,
                {
                    "source": "discord_bot",
                    "message": f"Bot gateway error: {e}",
                },
            )

    async def _handle_self_disconnect(self) -> None:
        """Clean up state after the bot was kicked / channel deleted."""
        await self.stop_recording_session()
        # Don't await leave_voice — we're already disconnected. Just clear
        # state.
        self._voice_client = None
        self.in_voice = False
        self.current_voice_channel_id = None
        self.current_voice_channel_name = None
        self.members.clear()
        await self.bus.publish(
            Topics.ERROR,
            {
                "source": "discord_bot",
                "message": (
                    "Bot was disconnected from voice. Re-join with "
                    "/sophist join or POST /api/discord_bot/join."
                ),
            },
        )
        await self._publish_state()

    # ── Helpers ─────────────────────────────────────────────────────────────

    def _refresh_members_from_channel(self) -> None:
        if self._voice_client is None:
            return
        channel = self._voice_client.channel
        new_members: dict[int, _MemberInfo] = {}
        for m in getattr(channel, "members", []):
            if self._bot is not None and self._bot.user is not None and m.id == self._bot.user.id:
                continue  # exclude ourselves
            voice = getattr(m, "voice", None)
            new_members[m.id] = _MemberInfo(
                user_id=m.id,
                display=_member_display(m),
                avatar_url=_member_avatar_url(m),
                mute=bool(getattr(voice, "mute", False) or getattr(voice, "self_mute", False)),
                deaf=bool(getattr(voice, "deaf", False) or getattr(voice, "self_deaf", False)),
            )
        self.members = new_members

    def _member_display_map(self) -> dict[int, str]:
        """Live view used by BotCaptureOrchestrator at utterance time."""
        # Note: returning the live members dict via comprehension means
        # the orchestrator gets a snapshot at call time. We rebuild on each
        # voice-state event so subsequent calls reflect renames.
        return {uid: m.display for uid, m in self.members.items()}

    async def _publish_state(self) -> None:
        try:
            await self.bus.publish(Topics.DISCORD_BOT_STATE, self.snapshot())
        except Exception as e:  # pragma: no cover
            logger.warning("discord_bot.publish_failed", error=str(e))


def _member_display(member: Any) -> str:
    """Display-name chain matching DiscordVoiceMember.display in RPC."""
    nick = getattr(member, "nick", None)
    if nick:
        return nick
    global_name = getattr(member, "global_name", None)
    if global_name:
        return global_name
    return getattr(member, "name", str(getattr(member, "id", "?")))


def _member_avatar_url(member: Any) -> str | None:
    """Server avatar, else global, else Discord's default: py-cord's
    display_avatar already walks that chain."""
    avatar = getattr(member, "display_avatar", None)
    if avatar is None:
        return None
    return str(avatar.with_size(64).url)
