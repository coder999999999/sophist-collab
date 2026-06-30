"""Server-side Discord bot integration.

Orthogonal to the local `discord_rpc` module. Where RPC pulls speaker
labels from your local Discord client, this module joins a voice channel
as its own Discord application and receives per-user PCM streams from the
voice gateway. Each user's audio flows through silero-VAD → whisper as a
standalone stream, so diarization and the embedding registry are bypassed
entirely.

Public surface: `DiscordBotClient` (lifecycle, snapshot, voice control).
The bot's slash-command surface (`SophistCog`) and outbound posting
(`ResultPoster`) are wired up inside `DiscordBotClient.start()`.

When this integration is active and capture is running in bot mode, the
WASAPI capture path is dormant and the RPC integration is forced to
`mode="off"` for the duration (restored on exit). Both would otherwise
race to label the same speaker.
"""

from __future__ import annotations

from .client import DiscordBotClient

__all__ = ["DiscordBotClient"]
