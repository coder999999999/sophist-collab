"""Lifecycle tests for `DiscordBotClient`.

We stub the py-cord `discord.Bot` and `VoiceClient` classes via a fake
`discord` module. Focus is on:

* `snapshot()` shape at each stage of the state machine.
* `join_voice` / `leave_voice` invariants.
* `start_recording_session` flips capture_source and suspends RPC.
* `stop_recording_session` restores RPC mode.
* Member display-name chain.

The actual gateway connection (`bot.start(token)`) is mocked out so we
don't need real Discord credentials.
"""

from __future__ import annotations

import asyncio
import sys
import types
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from sophist.config import (
    Config,
    DiscordBotConfig,
    DiscordConfig,
)
from sophist.context import Context
from sophist.event_bus import EventBus


# ── Fake py-cord ─────────────────────────────────────────────────────────────


class _FakeIntents:
    def __init__(self) -> None:
        self.members = False
        self.voice_states = False

    @classmethod
    def default(cls) -> "_FakeIntents":
        return cls()


class _FakeBot:
    """Tiny stand-in for `discord.Bot`. We only need the methods the
    DiscordBotClient actually invokes."""

    def __init__(self, intents: Any = None) -> None:
        self._cogs: list[Any] = []
        self._events: dict[str, Any] = {}
        self.user = MagicMock(id=1, __str__=lambda self_: "FakeBot#0001")
        self.guilds: list[Any] = []
        self._channels: dict[int, Any] = {}
        self.start = AsyncMock()
        self.close = AsyncMock()

    def add_cog(self, cog: Any) -> None:
        self._cogs.append(cog)

    def event(self, fn: Any) -> Any:
        self._events[fn.__name__] = fn
        return fn

    def get_channel(self, channel_id: int) -> Any:
        return self._channels.get(channel_id)

    async def fetch_channel(self, channel_id: int) -> Any:
        return self._channels.get(channel_id)


class _FakeVoiceClient:
    def __init__(self, channel: Any) -> None:
        self.channel = channel
        self._connected = True
        self._recording = False
        self.disconnect = AsyncMock(side_effect=self._disconnect)

    def is_connected(self) -> bool:
        return self._connected

    async def _disconnect(self, *, force: bool = False) -> None:
        self._connected = False

    def start_recording(self, sink: Any, callback: Any, *args: Any) -> None:
        self._recording = True

    def stop_recording(self) -> None:
        self._recording = False


@dataclass
class _FakeVoiceChannel:
    id: int
    name: str
    members: list[Any] = field(default_factory=list)
    guild: Any = None

    async def connect(self) -> _FakeVoiceClient:
        return _FakeVoiceClient(self)


@dataclass
class _FakeStageChannel:
    """Separate type so `isinstance` checks in voice.py work."""
    id: int
    name: str
    guild: Any = None


@dataclass
class _FakeMember:
    id: int
    name: str = ""
    nick: str | None = None
    global_name: str | None = None
    voice: Any = None


def _build_fake_discord_module() -> types.ModuleType:
    mod = types.ModuleType("discord")
    mod.Bot = _FakeBot  # type: ignore[attr-defined]
    mod.Intents = _FakeIntents  # type: ignore[attr-defined]
    mod.VoiceChannel = _FakeVoiceChannel  # type: ignore[attr-defined]
    mod.StageChannel = _FakeStageChannel  # type: ignore[attr-defined]
    mod.Embed = MagicMock  # type: ignore[attr-defined]
    # Opus loaded check is part of start(); make it pass.
    opus_mod = types.ModuleType("discord.opus")
    opus_mod.is_loaded = lambda: True  # type: ignore[attr-defined]
    opus_mod._load_default = lambda: None  # type: ignore[attr-defined]
    mod.opus = opus_mod  # type: ignore[attr-defined]
    # SlashCommandGroup + ext.commands stubs for the cog import.
    mod.SlashCommandGroup = MagicMock  # type: ignore[attr-defined]
    mod.Option = MagicMock  # type: ignore[attr-defined]
    mod.ApplicationContext = MagicMock  # type: ignore[attr-defined]

    ext_mod = types.ModuleType("discord.ext")
    commands_mod = types.ModuleType("discord.ext.commands")

    class _FakeCog:
        pass

    commands_mod.Cog = _FakeCog  # type: ignore[attr-defined]
    ext_mod.commands = commands_mod  # type: ignore[attr-defined]
    mod.ext = ext_mod  # type: ignore[attr-defined]

    # Provide sinks module so voice.py's lazy import works.
    sinks_mod = types.ModuleType("discord.sinks")

    class _FakeSink:
        def __init__(self, **_: Any) -> None:
            self.finished = False
            self.audio_data: dict[Any, Any] = {}

    sinks_mod.Sink = _FakeSink  # type: ignore[attr-defined]
    mod.sinks = sinks_mod  # type: ignore[attr-defined]
    return mod


@pytest.fixture(autouse=True)
def fake_discord(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inject the fake discord module into sys.modules for the duration
    of one test. Also clears the cached import of the commands module so
    re-imports pick up the fake."""
    fake = _build_fake_discord_module()
    monkeypatch.setitem(sys.modules, "discord", fake)
    monkeypatch.setitem(sys.modules, "discord.ext", fake.ext)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "discord.ext.commands", fake.ext.commands)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "discord.sinks", fake.sinks)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "discord.opus", fake.opus)  # type: ignore[attr-defined]
    # Wipe cached imports of the commands module so the cog re-binds to
    # the fake classes on each test.
    for mod_name in [
        "sophist.integrations.discord_bot.commands",
        "sophist.integrations.discord_bot.voice",
    ]:
        sys.modules.pop(mod_name, None)


# ── Fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture
def bot_config() -> DiscordBotConfig:
    return DiscordBotConfig(
        enabled=True,
        token="fake-token",
        guild_id=12345,
        results_text_channel_id=0,
    )


@pytest.fixture
def ctx(bot_config: DiscordBotConfig) -> Context:
    """A minimal Context. Only the persona is real; everything else stays
    None or gets stubbed at usage."""
    cfg = Config(discord_bot=bot_config)
    ctx = Context.create(cfg)
    return ctx


# ── Public API: client construction ──────────────────────────────────────────


def test_initial_snapshot_shape(ctx: Context, bot_config: DiscordBotConfig) -> None:
    from sophist.integrations.discord_bot.client import DiscordBotClient
    client = DiscordBotClient(ctx=ctx, bus=ctx.bus, config=bot_config)
    snap = client.snapshot()
    assert snap["enabled"] is True
    assert snap["connected"] is False
    assert snap["in_voice"] is False
    assert snap["recording"] is False
    assert snap["post_results"] is False
    assert snap["members"] == []


async def test_start_requires_token(ctx: Context, bot_config: DiscordBotConfig) -> None:
    from sophist.integrations.discord_bot.client import DiscordBotClient
    bot_config.token = ""
    client = DiscordBotClient(ctx=ctx, bus=ctx.bus, config=bot_config)
    with pytest.raises(RuntimeError, match="token is empty"):
        await client.start()


async def test_start_requires_guild_id(ctx: Context, bot_config: DiscordBotConfig) -> None:
    from sophist.integrations.discord_bot.client import DiscordBotClient
    bot_config.guild_id = 0
    client = DiscordBotClient(ctx=ctx, bus=ctx.bus, config=bot_config)
    with pytest.raises(RuntimeError, match="guild_id is 0"):
        await client.start()


# ── RPC suspend / restore during recording ───────────────────────────────────


class _FakeRPCClient:
    """Just enough surface for start_recording_session to interact with."""

    def __init__(self) -> None:
        self.mode: str = "auto"

    def set_mode(self, mode: str) -> None:
        self.mode = mode


async def test_recording_suspends_and_restores_rpc(
    ctx: Context,
    bot_config: DiscordBotConfig,
) -> None:
    from sophist.integrations.discord_bot.client import DiscordBotClient
    from sophist.integrations.discord_bot.orchestrator import BotCaptureOrchestrator

    # Plug in fake RPC + transcriber + orchestrator on the context.
    fake_rpc = _FakeRPCClient()
    ctx.discord_rpc = fake_rpc  # type: ignore[assignment]
    ctx.bot_orchestrator = BotCaptureOrchestrator(ctx)
    fake_transcriber = MagicMock()
    fake_transcriber.transcribe = AsyncMock(return_value=[])
    ctx.transcriber = fake_transcriber  # type: ignore[assignment]

    client = DiscordBotClient(ctx=ctx, bus=ctx.bus, config=bot_config)
    # Skip the real `start()` — just simulate being in voice.
    fake_channel = _FakeVoiceChannel(id=42, name="general")
    client._voice_client = _FakeVoiceClient(fake_channel)  # type: ignore[assignment]
    client.in_voice = True
    client.current_voice_channel_id = 42
    client.current_voice_channel_name = "general"

    await client.start_recording_session()
    assert client.recording is True
    assert fake_rpc.mode == "off"  # suspended

    await client.stop_recording_session()
    assert client.recording is False
    assert fake_rpc.mode == "auto"  # restored


async def test_member_display_chain(ctx: Context, bot_config: DiscordBotConfig) -> None:
    """Display preference: nick > global_name > username."""
    from sophist.integrations.discord_bot.client import _member_display
    m = _FakeMember(id=1, name="alice42", global_name="Alice", nick="The Boss")
    assert _member_display(m) == "The Boss"
    m2 = _FakeMember(id=2, name="bob_coder", global_name="Bob")
    assert _member_display(m2) == "Bob"
    m3 = _FakeMember(id=3, name="cee")
    assert _member_display(m3) == "cee"
