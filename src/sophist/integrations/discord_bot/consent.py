"""Recording disclosure for the Discord bot.

Discord's developer terms require a bot that receives voice to tell people,
and all-party-consent laws (CA, FL, IL, MD, MA, MT, NV, NH, PA, WA...)
require everyone on the call to know. Two signals, both fail closed:

* A PUBLIC message when the bot joins voice. Never an ephemeral reply:
  `/sophist join` defers ephemerally, so replying through the command
  context would show the notice only to the person who invoked it.
* A nickname marker ("[TRANSCRIBING] ...") for as long as the bot is
  transcribing, the same convention as the Craig recording bot. Anyone
  glancing at the member list can see it.

If either can't be shown, the caller refuses to join / transcribe.
Isolated so the operator can swap wording or delivery without touching
the bot core.
"""

from __future__ import annotations

from typing import Any

import structlog

logger = structlog.get_logger(__name__)

# Discord caps nicknames at 32 characters.
_NICK_MAX = 32


class DisclosureError(RuntimeError):
    """The bot couldn't tell the channel it's transcribing. Fail closed."""


# The default disclosure's audio clause. Swapped when audio clips are kept,
# so the notice never says "audio is not" while it is.
_NO_AUDIO_CLAUSE = "Transcripts are saved there; audio is not."


def disclosure_text(message: str, *, audio_saved: bool, retention_days: int) -> str:
    """The notice to post: `message`, made true about audio.

    With `recording.audio` on, the default "audio is not" clause is replaced
    and any other wording gets a sentence appended, so people always hear
    that their voice is being kept and for how long."""
    if not audio_saved:
        return message
    kept = f"for {retention_days} days" if retention_days > 0 else "until they delete it"
    audio_clause = (
        "Transcripts and audio clips are saved there (the audio to test "
        f"speech recognition, kept {kept})."
    )
    if _NO_AUDIO_CLAUSE in message:
        return message.replace(_NO_AUDIO_CLAUSE, audio_clause)
    return f"{message.rstrip()} {audio_clause}"


async def post_disclosure(
    bot: Any,
    disclosure_text: str,
    disclosure_channel_id: int,
    *,
    voice_channel: Any = None,
    reply_ctx: Any | None = None,
) -> bool:
    """Post the disclosure publicly. Returns True once one post succeeds.

    Order of preference:
    1. `disclosure_channel_id`, when set.
    2. The voice channel's own text chat — where the people being
       transcribed will actually see it.
    3. The text channel `/sophist join` was run from.
    """
    if not disclosure_text.strip():
        logger.warning("discord_bot.disclosure_empty")
        return False

    targets: list[tuple[str, Any]] = []
    if disclosure_channel_id > 0:
        channel = bot.get_channel(disclosure_channel_id)
        if channel is None:
            try:
                channel = await bot.fetch_channel(disclosure_channel_id)
            except Exception as e:
                logger.warning(
                    "discord_bot.disclosure_channel_unreachable",
                    channel_id=disclosure_channel_id,
                    error=str(e),
                )
        if channel is not None:
            targets.append(("configured", channel))
    if voice_channel is not None:
        targets.append(("voice_chat", voice_channel))
    ctx_channel = getattr(reply_ctx, "channel", None) if reply_ctx is not None else None
    if ctx_channel is not None:
        targets.append(("command_channel", ctx_channel))

    for where, channel in targets:
        send = getattr(channel, "send", None)
        if send is None:
            continue
        try:
            await send(disclosure_text)
        except Exception as e:
            logger.warning("discord_bot.disclosure_send_failed", where=where, error=str(e))
            continue
        logger.info(
            "discord_bot.disclosure_posted",
            where=where,
            channel_id=getattr(channel, "id", None),
        )
        return True

    logger.warning(
        "discord_bot.disclosure_not_delivered",
        hint=(
            "Give the bot Send Messages in the voice channel's chat, or set "
            "discord_bot.disclosure_text_channel_id to a channel it can post in."
        ),
    )
    return False


def recording_nickname(marker: str, current: str) -> str:
    """`marker` plus the bot's usual name, trimmed to Discord's 32 chars."""
    marker = marker.strip()
    if not current:
        return marker[:_NICK_MAX]
    if current.startswith(marker):  # left over from a crash; don't double it
        return current[:_NICK_MAX]
    return f"{marker} {current}"[:_NICK_MAX]


async def set_recording_nickname(guild: Any, marker: str) -> str | None:
    """Mark the bot as transcribing. Returns the nickname to restore later.

    Raises DisclosureError when the nickname can't be changed (usually the
    bot's role is missing the Change Nickname permission).
    """
    me = getattr(guild, "me", None)
    if me is None:
        raise DisclosureError(
            "Can't find the bot's own member in this server, so it can't show "
            "that it's transcribing."
        )
    previous: str | None = getattr(me, "nick", None)
    shown = previous or getattr(me, "display_name", None) or getattr(me, "name", "") or ""
    try:
        await me.edit(nick=recording_nickname(marker, str(shown)))
    except Exception as e:
        raise DisclosureError(
            "Couldn't set the bot's nickname to show it's transcribing "
            f"({e}). Give the bot's role the Change Nickname permission in "
            "Server Settings → Roles."
        ) from e
    logger.info("discord_bot.recording_nickname_set")
    return previous


async def restore_nickname(guild: Any, previous: str | None) -> None:
    """Undo `set_recording_nickname`. Best effort — never raises."""
    me = getattr(guild, "me", None)
    if me is None:
        return
    try:
        await me.edit(nick=previous)
    except Exception as e:
        logger.warning("discord_bot.recording_nickname_restore_failed", error=str(e))
