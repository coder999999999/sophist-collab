"""Slash command surface — `/sophist *`.

All commands are guild-locked (`guild_ids=[cfg.discord_bot.guild_id]`) so
they register instantly instead of waiting up to an hour for global
propagation. v1 is single-guild; multi-guild expansion would require
per-guild session state we're not paying for yet.

Command handlers run on the asyncio main loop (same loop as the REST API
and event bus). They delegate to the shared `Context` and the
`DiscordBotClient` — they don't own state directly.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from ...context import Context
    from .client import DiscordBotClient

logger = structlog.get_logger(__name__)


def _authorized_ids(ctx: "Context") -> frozenset[int]:
    """Discord user IDs allowed to drive Sophist.

    `self_user_id` is granted implicitly — it is already "the operator's
    Discord account" everywhere else in the bot, so requiring it to be
    repeated in `authorized_user_ids` would be a papercut with no security
    value. Zero is filtered out because it is the unset sentinel for both
    fields, not a real snowflake.
    """
    cfg = ctx.config.discord_bot
    return frozenset(
        uid for uid in [*cfg.authorized_user_ids, cfg.self_user_id] if uid
    )


def build_sophist_cog(ctx: "Context", client: "DiscordBotClient") -> Any:
    """Build the SophistCog class bound to this Context + client.

    Built as a factory so we can inherit from `discord.ext.commands.Cog`
    lazily (the class only exists once py-cord is imported, and a Sophist
    run without `discord_bot.enabled=true` shouldn't pay that cost).
    """
    import discord
    from discord.ext import commands

    guild_ids = [ctx.config.discord_bot.guild_id] if ctx.config.discord_bot.guild_id else None

    class SophistCog(commands.Cog):  # type: ignore[misc]
        """All `/sophist *` commands."""

        sophist = discord.SlashCommandGroup(
            "sophist",
            "Sophist conversation analyzer",
            guild_ids=guild_ids,
            # Hides the commands from ordinary members in Discord's own UI.
            # Defense in depth only — a guild admin can widen this again in
            # Server Settings -> Integrations, so it is NOT the access
            # control. `cog_check` below is.
            default_member_permissions=discord.Permissions(manage_guild=True),
        )

        def __init__(self) -> None:
            self._ctx = ctx
            self._client = client

        # -- Authorization ---------------------------------------------------

        # py-cord types `Cog.cog_check` as sync, but invokes it through
        # `maybe_coroutine` (discord/commands/core.py), so an async check is
        # supported at runtime. Async keeps the denial reply awaitable here.
        async def cog_check(  # type: ignore[override]
            self, command_ctx: discord.ApplicationContext
        ) -> bool:
            """Gate every `/sophist *` command on the operator allowlist.

            py-cord runs this from `ApplicationCommand.can_run` for every
            command in the cog, including any nested subgroup added later —
            each level's `invoke` calls `prepare`, which runs the checks. One cog-level hook is used rather than
            per-command decorators so a command added later cannot ship
            without a gate. Anything registered OUTSIDE the cog is not
            covered: in particular autocomplete callbacks run no checks at
            all in py-cord, so an `autocomplete=` option added here would
            need its own guard.

            Fails CLOSED. With no allowlist configured every command is
            inert. Discord treats a command group with no
            `default_member_permissions` as usable by @everyone, and these
            commands can pull the bot into a voice channel and transcribe it
            through the operator's machine — an open default would let any
            guild member record a conversation on someone else's hardware.
            """
            author = command_ctx.author
            author_id = getattr(author, "id", None)
            allowed = _authorized_ids(self._ctx)

            if author_id is not None and author_id in allowed:
                return True

            logger.warning(
                "discord_bot.command_denied",
                command=getattr(command_ctx.command, "qualified_name", "?"),
                author_id=author_id,
                allowlist_size=len(allowed),
            )
            if not allowed:
                message = (
                    "`/sophist` commands are disabled: no operator is "
                    "configured. Whoever runs Sophist needs to add a Discord "
                    "user ID to `discord_bot.authorized_user_ids` in "
                    "config.yaml and restart."
                )
            else:
                message = "You're not authorized to control Sophist."
            if author_id is not None:
                message = f"{message}\nYour user ID: `{author_id}`"
            try:
                await command_ctx.respond(message, ephemeral=True)
            except Exception as e:  # interaction already acked / expired
                logger.debug("discord_bot.denial_reply_failed", error=str(e))
            return False

        @commands.Cog.listener()
        async def on_application_command_error(
            self, command_ctx: discord.ApplicationContext, error: Exception
        ) -> None:
            """Swallow the CheckFailure `cog_check` raises.

            Without this py-cord logs a traceback and the caller sees
            Discord's generic "application did not respond" — the denial
            message from `cog_check` is the useful signal.

            It must be `discord.CheckFailure` (base: ApplicationCommandError),
            which is what `ApplicationCommand.prepare` raises — NOT
            `discord.ext.commands.CheckFailure` (base: CommandError). Despite
            the identical name the two are unrelated classes, and testing the
            wrong one silently swallows nothing.

            Errors are logged rather than re-raised: raising inside a py-cord
            listener routes to `Client.on_error`, which prints a bare
            traceback to stderr and bypasses structlog.
            """
            if isinstance(error, discord.CheckFailure):
                return
            logger.error(
                "discord_bot.command_error",
                command=getattr(command_ctx.command, "qualified_name", "?"),
                error=str(error),
                exc_info=error,
            )

        # ── Voice channel control ───────────────────────────────────────────

        @sophist.command(name="join", description="Join a voice channel.")
        async def join(
            self,
            command_ctx: discord.ApplicationContext,
            channel: discord.Option(  # type: ignore[valid-type]
                discord.VoiceChannel,
                "Voice channel to join (defaults to your current channel).",
                required=False,
                default=None,
            ),
        ) -> None:
            await command_ctx.defer(ephemeral=True)
            target = channel
            if target is None:
                # Use the caller's current voice channel if available.
                if (
                    command_ctx.author is not None
                    and getattr(command_ctx.author, "voice", None) is not None
                    and command_ctx.author.voice.channel is not None
                ):
                    target = command_ctx.author.voice.channel
                else:
                    await command_ctx.followup.send(
                        "You're not in a voice channel and didn't name one. "
                        "Join a voice channel first, or pass `channel:`.",
                        ephemeral=True,
                    )
                    return
            try:
                await self._client.join_voice(target.id, reply_ctx=command_ctx)
            except Exception as e:
                await command_ctx.followup.send(
                    f"Could not join {target.name}: {e}", ephemeral=True
                )
                return
            await command_ctx.followup.send(
                f"Joined **{target.name}**. Type `/sophist start` to begin analyzing.",
                ephemeral=True,
            )

        @sophist.command(name="leave", description="Leave the current voice channel.")
        async def leave(self, command_ctx: discord.ApplicationContext) -> None:
            await command_ctx.defer(ephemeral=True)
            await self._client.leave_voice()
            await command_ctx.followup.send("Disconnected.", ephemeral=True)

        # ── Recording control ───────────────────────────────────────────────

        @sophist.command(name="start", description="Start analyzing the current voice channel.")
        async def start(self, command_ctx: discord.ApplicationContext) -> None:
            await command_ctx.defer(ephemeral=True)
            if not self._client.in_voice:
                await command_ctx.followup.send(
                    "Bot isn't in a voice channel. Run `/sophist join` first.",
                    ephemeral=True,
                )
                return
            try:
                await self._client.start_recording_session()
            except Exception as e:
                await command_ctx.followup.send(
                    f"Could not start recording: {e}", ephemeral=True
                )
                return
            pipeline = self._ctx.collab_pipeline
            goal = (pipeline.goal.text if pipeline is not None else self._ctx.config.collab.goal) or "(no goal set)"
            await command_ctx.followup.send(
                f"Analyzing **{self._client.current_voice_channel_name or '?'}**.\n"
                f"Goal: {goal[:160] + '…' if len(goal) > 160 else goal}",
                ephemeral=True,
            )

        @sophist.command(name="stop", description="Stop analyzing but stay in the voice channel.")
        async def stop(self, command_ctx: discord.ApplicationContext) -> None:
            await command_ctx.defer(ephemeral=True)
            await self._client.stop_recording_session()
            await command_ctx.followup.send(
                "Analysis stopped. Bot stays in voice. `/sophist leave` to disconnect.",
                ephemeral=True,
            )

        # ── Posting toggle ──────────────────────────────────────────────────

        @sophist.command(
            name="post-results",
            description="Toggle posting analysis results to the configured text channel.",
        )
        async def post_results(
            self,
            command_ctx: discord.ApplicationContext,
            enabled: discord.Option(bool, "On/off"),  # type: ignore[valid-type]
        ) -> None:
            await command_ctx.defer(ephemeral=True)
            effective = self._client.set_post_results(enabled)
            if enabled and not effective:
                await command_ctx.followup.send(
                    "Posting requires `discord_bot.results_text_channel_id` "
                    "to be set in config.yaml. Posting remains off.",
                    ephemeral=True,
                )
                return
            await command_ctx.followup.send(
                f"Posting: **{'on' if effective else 'off'}**",
                ephemeral=True,
            )

        # ── Status ──────────────────────────────────────────────────────────

        @sophist.command(name="status", description="Show what Sophist is doing right now.")
        async def status(self, command_ctx: discord.ApplicationContext) -> None:
            await command_ctx.defer(ephemeral=True)
            snap = self._client.snapshot()
            pipeline = self._ctx.collab_pipeline
            goal = pipeline.goal if pipeline is not None else None
            goal_text = goal.text if goal is not None else self._ctx.config.collab.goal
            goal_preview = goal_text[:160] + "…" if len(goal_text) > 160 else goal_text
            topic = (pipeline.topic or {}) if pipeline is not None else {}
            lines = [
                f"**Connected:** {snap['connected']}",
                f"**In voice:** {snap['voice_channel_name'] or '—'}",
                f"**Recording:** {snap['recording']}",
                f"**Capture source:** {self._ctx.capture_source}",
                f"**Post results:** {snap['post_results']}",
                f"**Goal:** {goal_preview or '(no goal set)'}",
                f"**Topic:** {topic.get('topic') or '—'} ({topic.get('mode') or 'unknown'})",
                f"**Chattiness:** {goal.chattiness if goal is not None else self._ctx.config.collab.chattiness}",
                f"**Voice members:** {len(snap['members'])}",
            ]
            await command_ctx.followup.send("\n".join(lines), ephemeral=True)

    return SophistCog()
