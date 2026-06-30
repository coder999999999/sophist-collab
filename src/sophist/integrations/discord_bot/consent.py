"""Recording-disclosure logic. Required by Discord's developer ToS for
bots that record voice. Isolated so the operator can swap wording or
delivery without touching the bot core.
"""

from __future__ import annotations

from typing import Any

import structlog

logger = structlog.get_logger(__name__)


async def post_disclosure(
    bot: Any,
    disclosure_text: str,
    disclosure_channel_id: int,
    reply_ctx: Any | None = None,
) -> bool:
    """Send the recording-disclosure message.

    Order of preference:
    1. If `disclosure_channel_id` is set, post there (most visible).
    2. Else if a slash-command context was provided, reply in that
       channel (visible to whoever ran /sophist join).
    3. Otherwise log a warning — we couldn't post it anywhere, which is
       a ToS risk for the operator.

    Returns True if the message was sent successfully.
    """
    if not disclosure_text.strip():
        logger.warning("discord_bot.disclosure_empty")
        return False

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
                channel = None
        if channel is not None:
            try:
                await channel.send(disclosure_text)
                logger.info(
                    "discord_bot.disclosure_posted",
                    channel_id=disclosure_channel_id,
                )
                return True
            except Exception as e:
                logger.warning(
                    "discord_bot.disclosure_send_failed",
                    channel_id=disclosure_channel_id,
                    error=str(e),
                )

    if reply_ctx is not None:
        try:
            # Slash-command ApplicationContext respond/followup — try both
            # for forward-compat with py-cord variants.
            send = getattr(reply_ctx, "respond", None) or getattr(reply_ctx, "send", None)
            if send is not None:
                await send(disclosure_text)
                logger.info("discord_bot.disclosure_posted_via_ctx")
                return True
        except Exception as e:
            logger.warning("discord_bot.disclosure_ctx_failed", error=str(e))

    logger.warning(
        "discord_bot.disclosure_not_delivered",
        hint=(
            "Set discord_bot.disclosure_text_channel_id, or invoke /sophist "
            "join from a slash-command context. The bot just joined a voice "
            "channel without disclosing recording — that's a ToS risk."
        ),
    )
    return False
