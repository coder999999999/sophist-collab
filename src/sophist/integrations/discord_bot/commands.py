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

from ...event_bus import Topics
from ...persona.presets import PRESETS

if TYPE_CHECKING:
    from ...context import Context
    from .client import DiscordBotClient

logger = structlog.get_logger(__name__)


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
        )

        def __init__(self) -> None:
            self._ctx = ctx
            self._client = client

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
            persona = self._ctx.persona.active.text or "(neutral)"
            await command_ctx.followup.send(
                f"Analyzing **{self._client.current_voice_channel_name or '?'}**.\n"
                f"Persona: {persona[:160] + '…' if len(persona) > 160 else persona}",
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

        # ── Persona ─────────────────────────────────────────────────────────

        persona = sophist.create_subgroup(
            "persona",
            "Manage Sophist's persona.",
        )

        @persona.command(name="set", description="Set the persona text.")
        async def persona_set(
            self,
            command_ctx: discord.ApplicationContext,
            text: discord.Option(  # type: ignore[valid-type]
                str,
                "Persona text. Blank = neutral fallacy-only mode.",
                required=True,
            ),
        ) -> None:
            await command_ctx.defer(ephemeral=True)
            snap = self._ctx.persona.update_active(text=text)
            await self._ctx.bus.publish(
                Topics.PERSONA_CHANGED,
                {"text": snap.text, "strict_mode": snap.strict_mode},
            )
            preview = snap.text[:160] + "…" if len(snap.text) > 160 else snap.text
            await command_ctx.followup.send(
                f"Persona updated: {preview or '(neutral)'}",
                ephemeral=True,
            )

        @persona.command(name="strict", description="Toggle strict-mode (defend the persona no matter what).")
        async def persona_strict(
            self,
            command_ctx: discord.ApplicationContext,
            enabled: discord.Option(bool, "Strict mode on/off"),  # type: ignore[valid-type]
        ) -> None:
            await command_ctx.defer(ephemeral=True)
            snap = self._ctx.persona.update_active(strict_mode=enabled)
            await self._ctx.bus.publish(
                Topics.PERSONA_CHANGED,
                {"text": snap.text, "strict_mode": snap.strict_mode},
            )
            await command_ctx.followup.send(
                f"Strict mode: **{'on' if snap.strict_mode else 'off'}**",
                ephemeral=True,
            )

        @persona.command(name="preset", description="Load a built-in persona preset.")
        async def persona_preset(
            self,
            command_ctx: discord.ApplicationContext,
            name: discord.Option(  # type: ignore[valid-type]
                str,
                "Preset name",
                choices=[p.name for p in PRESETS] or ["(none available)"],
            ),
        ) -> None:
            await command_ctx.defer(ephemeral=True)
            preset = next((p for p in PRESETS if p.name == name), None)
            if preset is None:
                await command_ctx.followup.send(
                    f"No preset named {name!r}.", ephemeral=True
                )
                return
            snap = self._ctx.persona.update_active(text=preset.text)
            await self._ctx.bus.publish(
                Topics.PERSONA_CHANGED,
                {"text": snap.text, "strict_mode": snap.strict_mode},
            )
            await command_ctx.followup.send(
                f"Loaded preset **{preset.name}**.", ephemeral=True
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
            persona = self._ctx.persona.active
            persona_preview = persona.text[:160] + "…" if len(persona.text) > 160 else persona.text
            lines = [
                f"**Connected:** {snap['connected']}",
                f"**In voice:** {snap['voice_channel_name'] or '—'}",
                f"**Recording:** {snap['recording']}",
                f"**Capture source:** {self._ctx.capture_source}",
                f"**Post results:** {snap['post_results']}",
                f"**Persona:** {persona_preview or '(neutral)'}"
                + (" · strict" if persona.strict_mode else ""),
                f"**Voice members:** {len(snap['members'])}",
            ]
            await command_ctx.followup.send("\n".join(lines), ephemeral=True)

    return SophistCog()
