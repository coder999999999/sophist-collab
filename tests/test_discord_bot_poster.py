"""Unit tests for the bot's analysis poster.

We mock the py-cord channel send and the bus. Focus is on:

* Throttling per kind (analysis vs synthesis).
* Burst queue drop policy.
* Embed construction shape — the actual discord.Embed class is
  duck-typed via a simple namespace stub.
* Posting auto-disables when no channel is configured.
"""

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
from sophist.integrations.discord_bot.poster import (
    ResultPoster,
    _build_analysis_embed,
    _build_synthesis_embed,
    _has_postable_content,
)


# ── Embed stubs (replace `discord.Embed` for shape tests) ────────────────────

@dataclass
class _StubEmbed:
    title: str = ""
    description: str = ""
    color: int = 0
    fields: list[Any] | None = None

    def __post_init__(self) -> None:
        if self.fields is None:
            self.fields = []

    def add_field(self, *, name: str, value: str, inline: bool = False) -> "_StubEmbed":
        self.fields.append({"name": name, "value": value, "inline": inline})
        return self


@dataclass
class _StubDiscord:
    Embed: type = _StubEmbed


def _stub_discord() -> Any:
    return _StubDiscord()


# ── _has_postable_content ────────────────────────────────────────────────────

def test_has_postable_content_requires_fallacies_or_counter() -> None:
    assert _has_postable_content({"fallacies": [{"fallacy_name": "x"}]}) is True
    assert _has_postable_content({"counter": {"text": "y"}}) is True
    assert _has_postable_content({"fallacies": [], "counter": None}) is False
    assert _has_postable_content({}) is False


# ── Embed shape ──────────────────────────────────────────────────────────────

def test_analysis_embed_includes_highest_confidence_fallacy() -> None:
    payload = {
        "fallacies": [
            {"fallacy_name": "appeal to popularity", "confidence": "low",
             "quote": "everyone agrees", "explanation": "popularity ≠ truth"},
            {"fallacy_name": "false dichotomy", "confidence": "high",
             "quote": "regulation or chaos", "explanation": "more options exist"},
        ],
        "counter": {"text": "Market mechanisms also exist."},
    }
    embed = _build_analysis_embed(payload, _stub_discord())
    # High-confidence wins the headline.
    assert "false dichotomy" in embed.title.lower()
    # Counter shows up as a field.
    field_names = [f["name"] for f in embed.fields]
    assert "Counter" in field_names
    # The other fallacy shows up under "Also flagged".
    assert "Also flagged" in field_names


def test_analysis_embed_handles_no_fallacies_with_counter() -> None:
    payload = {"fallacies": [], "counter": {"text": "Reasonable rebuttal."}}
    embed = _build_analysis_embed(payload, _stub_discord())
    assert "counter" in embed.title.lower()


def test_synthesis_embed_includes_persona_state_and_move() -> None:
    payload = {
        "narrative": "Bob and Alice disagree on banking regulation.",
        "persona_state": "winning",
        "next_move": "Press on specific 2008 regulations.",
    }
    embed = _build_synthesis_embed(payload, _stub_discord())
    assert "snapshot" in embed.title.lower()
    field_names = [f["name"] for f in embed.fields]
    assert "Persona state" in field_names
    assert "Suggested move" in field_names


def test_synthesis_embed_omits_move_when_none() -> None:
    embed = _build_synthesis_embed(
        {"narrative": "x", "persona_state": "neutral"},
        _stub_discord(),
    )
    field_names = [f["name"] for f in embed.fields]
    assert "Persona state" in field_names
    assert "Suggested move" not in field_names


# ── Toggle behavior ──────────────────────────────────────────────────────────

def _make_config(**overrides: Any) -> DiscordBotConfig:
    return DiscordBotConfig(
        enabled=True,
        token="ignored",
        guild_id=1,
        results_text_channel_id=overrides.get("channel_id", 100),
        post_results_enabled=overrides.get("post_results_enabled", False),
        # 1.0s is the validator floor for `min_post_interval_seconds`.
        # 5.0s is the floor for `min_synthesis_interval_seconds`.
        min_post_interval_seconds=overrides.get("min_post_interval_seconds", 1.0),
        min_synthesis_interval_seconds=overrides.get("min_synthesis_interval_seconds", 5.0),
    )


def test_set_enabled_off_when_no_channel() -> None:
    bus = EventBus()
    cfg = _make_config(channel_id=0)
    poster = ResultPoster(bus=bus, config=cfg)
    # Posting requires a channel ID; trying to enable should be a no-op.
    assert poster.set_enabled(True) is False
    assert poster.enabled is False


def test_set_enabled_on_with_channel() -> None:
    bus = EventBus()
    cfg = _make_config(channel_id=42)
    poster = ResultPoster(bus=bus, config=cfg)
    assert poster.set_enabled(True) is True
    assert poster.enabled is True


# ── Throttling end-to-end ────────────────────────────────────────────────────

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
    """Inject a stub `discord` module so poster._build_embed can do
    `import discord` without needing py-cord installed in the test env."""
    if "discord" in sys.modules:
        return
    stub = types.ModuleType("discord")
    stub.Embed = _StubEmbed  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "discord", stub)


async def test_throttle_drops_back_to_back_analysis_events() -> None:
    bus = EventBus()
    channel = _FakeChannel()
    bot = _FakeBot(channel)
    cfg = _make_config(min_post_interval_seconds=5.0, post_results_enabled=True)
    poster = ResultPoster(bus=bus, config=cfg)
    poster.set_enabled(True)
    await poster.start(bot)
    # Give the subscriber task a tick to register its bus queue. Otherwise
    # the first publish() fires before the subscriber's `async for` has
    # entered, and the event evaporates.
    await asyncio.sleep(0.05)
    try:
        # Two analysis events back-to-back; the second should be throttled.
        payload = {"fallacies": [{"fallacy_name": "test", "confidence": "high",
                                   "quote": "q", "explanation": "e"}]}
        await bus.publish(Topics.ANALYSIS_RESULT, dict(payload))
        await bus.publish(Topics.ANALYSIS_RESULT, dict(payload))
        # Let the subscriber + worker process.
        await asyncio.sleep(0.2)
        # Only one send should have made it through.
        assert len(channel.sent) == 1
    finally:
        await poster.stop()


async def test_empty_analysis_is_skipped() -> None:
    bus = EventBus()
    channel = _FakeChannel()
    bot = _FakeBot(channel)
    cfg = _make_config(min_post_interval_seconds=1.0, post_results_enabled=True)
    poster = ResultPoster(bus=bus, config=cfg)
    poster.set_enabled(True)
    await poster.start(bot)
    await asyncio.sleep(0.05)  # subscriber registers
    try:
        await bus.publish(
            Topics.ANALYSIS_RESULT,
            {"fallacies": [], "counter": None, "talking_point": None},
        )
        await asyncio.sleep(0.1)
        assert channel.sent == []
    finally:
        await poster.stop()


async def test_disabled_poster_does_not_send() -> None:
    bus = EventBus()
    channel = _FakeChannel()
    bot = _FakeBot(channel)
    cfg = _make_config(post_results_enabled=False)
    poster = ResultPoster(bus=bus, config=cfg)
    await poster.start(bot)
    await asyncio.sleep(0.05)  # subscriber registers
    try:
        await bus.publish(
            Topics.ANALYSIS_RESULT,
            {"fallacies": [{"fallacy_name": "x", "confidence": "high",
                            "quote": "q", "explanation": "e"}]},
        )
        await asyncio.sleep(0.1)
        assert channel.sent == []
    finally:
        await poster.stop()
