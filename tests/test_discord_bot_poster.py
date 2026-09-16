"""Unit tests for the bot's sidekick poster (collab.play / collab.topic)."""

from __future__ import annotations

import asyncio
import sys
import types
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from sophist.config import DiscordBotConfig
from sophist.event_bus import EventBus, Topics
from sophist.integrations.discord_bot.poster import ResultPoster, _build_collab_embed

# ── Embed stubs (replace `discord.Embed` for shape tests) ────────────────────


@dataclass
class _StubEmbed:
    title: str = ""
    description: str = ""
    color: int = 0


@dataclass
class _StubDiscord:
    Embed: type = _StubEmbed


def _play(**over: Any) -> dict[str, Any]:
    base = {
        "id": "p1",
        "kind": "fact",
        "title": "Stripe webhook bug is ticket #4421",
        "body": "Closed last Friday.",
        "quote": "the stripe webhook bug",
        "anchor_utterance_id": "u8",
        "source": "notes",
        "url": None,
        "verdict": None,
        "origin": "auto",
        "request_id": None,
        "lane": "deep",
    }
    base.update(over)
    return base


def _topic(**over: Any) -> dict[str, Any]:
    base = {
        "topic": "Whether to ship the Atlas migration",
        "mode": "debate",
        "mode_confidence": 0.8,
        "mode_source": "auto",
        "beat_break": False,
        "catchup": ['Alice: "we tested rollback on staging"'],
        "anchor_utterance_id": "u7",
    }
    base.update(over)
    return base


def test_play_embed_shape() -> None:
    embed = _build_collab_embed("play", _play(), _StubDiscord())
    assert embed.title == "fact · Stripe webhook bug is ticket #4421"
    assert "Closed last Friday." in embed.description
    assert "> the stripe webhook bug" in embed.description
    assert "Source: notes" in embed.description


def test_check_embed_includes_verdict_and_link() -> None:
    embed = _build_collab_embed(
        "play", _play(kind="check", verdict="contradicts", source="web", url="https://x.example"), _StubDiscord()
    )
    assert "Verdict: contradicts" in embed.description
    assert "web: https://x.example" in embed.description


def test_topic_embed_shape() -> None:
    embed = _build_collab_embed("topic", _topic(), _StubDiscord())
    assert embed.title.startswith("Topic · Whether to ship")
    assert "Mode: debate" in embed.description
    assert '• Alice: "we tested rollback on staging"' in embed.description


# ── Toggle behavior ──────────────────────────────────────────────────────────


def _make_config(**overrides: Any) -> DiscordBotConfig:
    return DiscordBotConfig(
        enabled=True,
        token="ignored",
        guild_id=1,
        results_text_channel_id=overrides.get("channel_id", 100),
        post_results_enabled=overrides.get("post_results_enabled", False),
        min_post_interval_seconds=overrides.get("min_post_interval_seconds", 1.0),
        min_synthesis_interval_seconds=overrides.get("min_synthesis_interval_seconds", 5.0),
    )


def test_set_enabled_off_when_no_channel() -> None:
    poster = ResultPoster(bus=EventBus(), config=_make_config(channel_id=0))
    assert poster.set_enabled(True) is False
    assert poster.enabled is False


def test_set_enabled_on_with_channel() -> None:
    poster = ResultPoster(bus=EventBus(), config=_make_config(channel_id=42))
    assert poster.set_enabled(True) is True
    assert poster.enabled is True


# ── End to end with a fake channel ───────────────────────────────────────────


class _FakeChannel:
    def __init__(self) -> None:
        self.sent: list[Any] = []
        self.send = AsyncMock(side_effect=self._capture)

    async def _capture(self, *, embed: Any) -> Any:
        self.sent.append(embed)
        msg = MagicMock()
        msg.id = 99
        return msg


class _FakeBot:
    def __init__(self, channel: _FakeChannel) -> None:
        self._channel = channel

    def get_channel(self, channel_id: int) -> Any:
        return self._channel


@pytest.fixture(autouse=True)
def stub_discord_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub `discord` so poster._build_embed's `import discord` yields the
    stub embed type regardless of whether py-cord is importable."""
    stub = types.ModuleType("discord")
    stub.Embed = _StubEmbed  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "discord", stub)


async def _running_poster(**cfg: Any) -> tuple[EventBus, _FakeChannel, ResultPoster]:
    bus = EventBus()
    channel = _FakeChannel()
    poster = ResultPoster(bus=bus, config=_make_config(**cfg))
    if cfg.get("post_results_enabled"):
        poster.set_enabled(True)
    await poster.start(_FakeBot(channel))
    await asyncio.sleep(0.05)  # subscriber registers
    return bus, channel, poster


async def test_throttle_drops_back_to_back_plays() -> None:
    bus, channel, poster = await _running_poster(min_post_interval_seconds=5.0, post_results_enabled=True)
    try:
        await bus.publish(Topics.COLLAB_PLAY, _play(id="p1"))
        await bus.publish(Topics.COLLAB_PLAY, _play(id="p2"))
        await asyncio.sleep(0.2)
        assert len(channel.sent) == 1
    finally:
        await poster.stop()


async def test_tap_plays_are_not_posted() -> None:
    bus, channel, poster = await _running_poster(post_results_enabled=True)
    try:
        await bus.publish(Topics.COLLAB_PLAY, _play(origin="tap", request_id="r1"))
        await asyncio.sleep(0.1)
        assert channel.sent == []
    finally:
        await poster.stop()


async def test_topic_posted_only_when_it_changes() -> None:
    bus, channel, poster = await _running_poster(post_results_enabled=True, min_synthesis_interval_seconds=5.0)
    try:
        await bus.publish(Topics.COLLAB_TOPIC, _topic())
        await asyncio.sleep(0.1)
        poster._last_post_per_kind.clear()  # take the time floor out of the picture
        await bus.publish(Topics.COLLAB_TOPIC, _topic(mode_confidence=0.9))  # same topic text
        await asyncio.sleep(0.1)
        assert len(channel.sent) == 1
        await bus.publish(Topics.COLLAB_TOPIC, _topic(topic="Who owns the runbook"))
        await asyncio.sleep(0.1)
        assert len(channel.sent) == 2
    finally:
        await poster.stop()


async def test_disabled_poster_does_not_send() -> None:
    bus, channel, poster = await _running_poster(post_results_enabled=False)
    try:
        await bus.publish(Topics.COLLAB_PLAY, _play())
        await bus.publish(Topics.COLLAB_TOPIC, _topic())
        await asyncio.sleep(0.1)
        assert channel.sent == []
    finally:
        await poster.stop()
