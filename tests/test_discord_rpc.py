"""Unit tests for the Discord RPC client's stateful logic.

We don't talk to a real Discord client in tests — the IPC connection and
OAuth flow are stubbed. The pieces we DO exercise are the parts that fail
silently in production if they regress: voice state tracking, the
SPEAKING_START / SPEAKING_STOP bookkeeping, the speaker_during() time
window, mode transitions, and the display-name fallback chain.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from sophist.config import DiscordConfig
from sophist.event_bus import EventBus, Topics
from sophist.integrations import discord_rpc
from sophist.integrations.discord_rpc import (
    DiscordRPCClient,
    DiscordVoiceMember,
)


@pytest.fixture
def config() -> DiscordConfig:
    return DiscordConfig(
        enabled=True,
        client_id="test_client",
        client_secret="test_secret",
        default_mode="auto",
        speaker_attribution_window_seconds=2.5,
    )


@pytest.fixture
def bus() -> EventBus:
    return EventBus()


@pytest.fixture
def client(config: DiscordConfig, bus: EventBus) -> DiscordRPCClient:
    return DiscordRPCClient(config=config, bus=bus)


# ── Display name fallback chain ──────────────────────────────────────────────

def test_member_display_prefers_nick_over_global_name_over_username() -> None:
    nick = DiscordVoiceMember(
        user_id="1", username="alice42", global_name="Alice", nick="The Boss"
    )
    assert nick.display == "The Boss"

    no_nick = DiscordVoiceMember(user_id="2", username="bob_coder", global_name="Bob")
    assert no_nick.display == "Bob"

    just_username = DiscordVoiceMember(user_id="3", username="cee")
    assert just_username.display == "cee"


# ── Voice state tracking ─────────────────────────────────────────────────────

def test_handle_voice_state_creates_member(client: DiscordRPCClient) -> None:
    client._handle_voice_state({
        "user": {"id": "u1", "username": "alice42", "global_name": "Alice"},
        "voice_state": {"mute": False, "deaf": False},
    })
    assert "u1" in client.members
    m = client.members["u1"]
    assert m.username == "alice42"
    assert m.global_name == "Alice"
    assert m.display == "Alice"


def test_handle_voice_state_applies_server_nickname(client: DiscordRPCClient) -> None:
    client._handle_voice_state({
        "user": {"id": "u1", "username": "alice42", "global_name": "Alice"},
        "nick": "The Boss",
        "voice_state": {},
    })
    assert client.members["u1"].nick == "The Boss"
    assert client.members["u1"].display == "The Boss"


def test_handle_voice_state_updates_mute_deaf(client: DiscordRPCClient) -> None:
    client._handle_voice_state({
        "user": {"id": "u1", "username": "alice"},
        "voice_state": {"self_mute": True, "self_deaf": False},
    })
    assert client.members["u1"].mute is True
    assert client.members["u1"].deaf is False


def test_voice_state_delete_removes_member(client: DiscordRPCClient) -> None:
    client._handle_voice_state({
        "user": {"id": "u1", "username": "alice"},
        "voice_state": {},
    })
    client._speaking_starts["u1"] = 100.0
    client._handle_voice_state_delete({"user": {"id": "u1"}})
    assert "u1" not in client.members
    assert "u1" not in client._speaking_starts


def test_avatar_url_uses_the_avatar_hash() -> None:
    url = discord_rpc.discord_avatar_url("80351110224678912", "8342729096ea3675442027381ff50dfe")
    assert url == (
        "https://cdn.discordapp.com/avatars/80351110224678912/"
        "8342729096ea3675442027381ff50dfe.png?size=64"
    )


def test_avatar_url_falls_back_to_the_default_icon() -> None:
    # New-style usernames: (id >> 22) % 6.
    uid = "80351110224678912"
    expected = (int(uid) >> 22) % 6
    assert discord_rpc.discord_avatar_url(uid, None) == (
        f"https://cdn.discordapp.com/embed/avatars/{expected}.png"
    )
    assert discord_rpc.discord_avatar_url(uid, None, discriminator="0") == (
        f"https://cdn.discordapp.com/embed/avatars/{expected}.png"
    )
    # Legacy discriminators: discriminator % 5.
    assert discord_rpc.discord_avatar_url(uid, None, discriminator="1337") == (
        "https://cdn.discordapp.com/embed/avatars/2.png"
    )


def test_avatar_url_is_none_for_a_non_snowflake_id() -> None:
    assert discord_rpc.discord_avatar_url("u1", None) is None


def test_handle_voice_state_keeps_the_avatar(client: DiscordRPCClient) -> None:
    uid = "80351110224678912"
    client._handle_voice_state({
        "user": {"id": uid, "username": "alice", "avatar": "abc123"},
        "voice_state": {},
    })
    m = client.members[uid]
    assert m.avatar == "abc123"
    assert m.avatar_url == f"https://cdn.discordapp.com/avatars/{uid}/abc123.png?size=64"
    # A later voice state without the field keeps what we had.
    client._handle_voice_state({
        "user": {"id": uid, "username": "alice"},
        "voice_state": {"self_mute": True},
    })
    assert client.members[uid].avatar == "abc123"
    # An explicit null means they removed it.
    client._handle_voice_state({
        "user": {"id": uid, "username": "alice", "avatar": None},
        "voice_state": {},
    })
    assert client.members[uid].avatar is None


# ── Speaking event bookkeeping ───────────────────────────────────────────────

class FixedClock:
    """Lets tests advance the clock deterministically."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def test_speaking_start_then_stop(client: DiscordRPCClient) -> None:
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "u1"})
    assert "u1" in client._speaking_starts
    # Open history entry: end is still None until SPEAKING_STOP closes it.
    assert client._speaking_history[-1] == [1000.0, None, "u1"]
    # Advance past the blip threshold so the entry survives the STOP.
    clock.t = 1001.0
    client._handle_speaking_stop({"user_id": "u1"})
    assert "u1" not in client._speaking_starts
    # Entry stayed in history with end_ts filled in.
    assert client._speaking_history[-1] == [1000.0, 1001.0, "u1"]


def test_speaking_history_is_bounded(client: DiscordRPCClient) -> None:
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    client._history_cap = 5
    for i in range(20):
        clock.t = 1000.0 + (i * 2)  # start
        client._handle_speaking_start({"user_id": f"u{i}"})
        clock.t += 1.0  # 1s burst (above blip filter)
        client._handle_speaking_stop({"user_id": f"u{i}"})
    assert len(client._speaking_history) <= 5
    # Most recent entries survive. entry[2] is the uid.
    assert client._speaking_history[-1][2] == "u19"


# ── speaker_during() time-window logic ───────────────────────────────────────

def test_speaker_during_picks_actively_speaking_user(client: DiscordRPCClient) -> None:
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    client._handle_voice_state({
        "user": {"id": "alice", "username": "alice42", "global_name": "Alice"},
        "voice_state": {},
    })
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "alice"})
    # Window ends at 1001 (1s after start) — well within attribution window.
    member = client.speaker_during(window_end_monotonic=1001.0)
    assert member is not None
    assert member.user_id == "alice"


def test_speaker_during_returns_none_when_no_one_speaking(
    client: DiscordRPCClient,
) -> None:
    assert client.speaker_during(window_end_monotonic=500.0) is None


def test_speaker_during_overlap_longest_speaker_wins(
    client: DiscordRPCClient,
) -> None:
    """When multiple speakers are lit up, the one with the MOST overlap with
    the chunk window wins — not the most recently lit up. This is the fix
    for blippers stealing credit from a sustained speaker."""
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    for uid in ("alice", "bob"):
        client._handle_voice_state({
            "user": {"id": uid, "username": uid},
            "voice_state": {},
        })
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "alice"})  # talking for a while
    clock.t = 1001.5
    client._handle_speaking_start({"user_id": "bob"})    # just started
    # 2s chunk ending at 1002 covers [1000, 1002].
    # alice overlap = 1002 - 1000 = 2.0
    # bob overlap   = 1002 - 1001.5 = 0.5
    member = client.speaker_during(
        window_end_monotonic=1002.0, window_duration_seconds=2.0
    )
    assert member is not None and member.user_id == "alice"


def test_speaker_during_falls_back_to_recent_history_when_no_active(
    client: DiscordRPCClient,
) -> None:
    """When SPEAKING_STOP has fired but the segment we're attributing ends
    just after the stop, we should still credit the recent speaker."""
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    client._handle_voice_state({
        "user": {"id": "alice", "username": "alice"},
        "voice_state": {},
    })
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "alice"})
    clock.t = 1001.0
    client._handle_speaking_stop({"user_id": "alice"})
    # Window ends at 1002 — alice already stopped but was speaking within
    # the 2.5s attribution window.
    member = client.speaker_during(window_end_monotonic=1002.0)
    assert member is not None and member.user_id == "alice"


def test_speaker_during_returns_long_active_speaker(
    client: DiscordRPCClient,
) -> None:
    """A speaker who started before the lookback window but hasn't stopped
    yet should still be returned — they're literally speaking right now."""
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    client._handle_voice_state({
        "user": {"id": "alice", "username": "alice"},
        "voice_state": {},
    })
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "alice"})
    # No SPEAKING_STOP — alice has been monologuing for 30 seconds. The
    # chunk we're attributing ends well past the 2.5s lookback. With the
    # old code this returned None; new code correctly says "alice".
    member = client.speaker_during(window_end_monotonic=1030.0)
    assert member is not None and member.user_id == "alice"


def test_blip_dropped_from_history_on_stop(
    client: DiscordRPCClient,
) -> None:
    """A SPEAKING burst shorter than blip_filter_seconds gets removed from
    history on STOP — it never enters attribution math."""
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    client._handle_voice_state({
        "user": {"id": "bob", "username": "bob"},
        "voice_state": {},
    })
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "bob"})
    assert len(client._speaking_history) == 1   # open entry recorded
    clock.t = 1000.2   # 200ms blip — under the default 0.5s threshold
    client._handle_speaking_stop({"user_id": "bob"})
    # Entry was dropped entirely; history is empty.
    assert client._speaking_history == []
    # And bob is not in _speaking_starts either.
    assert "bob" not in client._speaking_starts


def test_blip_above_threshold_kept_in_history(
    client: DiscordRPCClient,
) -> None:
    """A burst at or above the blip threshold gets its end_ts filled in
    and stays in history so attribution can use it."""
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    client._handle_voice_state({
        "user": {"id": "bob", "username": "bob"},
        "voice_state": {},
    })
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "bob"})
    clock.t = 1000.6   # 600ms burst — above the 0.5s threshold
    client._handle_speaking_stop({"user_id": "bob"})
    assert len(client._speaking_history) == 1
    entry = client._speaking_history[0]
    assert entry[0] == 1000.0
    assert entry[1] == 1000.6
    assert entry[2] == "bob"


def test_speaker_during_blip_loses_to_sustained_speaker(
    client: DiscordRPCClient,
) -> None:
    """The original bug: someone with a 200ms blip in the middle of another
    person's sustained speech should NOT win attribution for the chunk."""
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    for uid in ("alice", "blipper"):
        client._handle_voice_state({
            "user": {"id": uid, "username": uid},
            "voice_state": {},
        })
    # Alice gives a 5-second monologue.
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "alice"})
    # Blipper has a 200ms mic flicker in the middle.
    clock.t = 1002.0
    client._handle_speaking_start({"user_id": "blipper"})
    clock.t = 1002.2
    client._handle_speaking_stop({"user_id": "blipper"})  # dropped as blip
    # Alice keeps going and stops at t=1005.
    clock.t = 1005.0
    client._handle_speaking_stop({"user_id": "alice"})
    # Chunk covering [1000, 1005] — alice should win cleanly because the
    # blipper's entry was dropped on STOP.
    member = client.speaker_during(
        window_end_monotonic=1005.0, window_duration_seconds=5.0
    )
    assert member is not None and member.user_id == "alice"


def test_speaker_during_blip_alone_does_not_name_a_long_line(
    client: DiscordRPCClient,
) -> None:
    """Startup: the real speaker was already talking when we connected, so
    Discord never sent their SPEAKING_START. A 0.6 s blip from someone else
    is the only entry in the window and must not claim the 10 s line."""
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    client._handle_voice_state({"user": {"id": "blipper", "username": "blipper"}, "voice_state": {}})
    clock.t = 1004.0
    client._handle_speaking_start({"user_id": "blipper"})
    clock.t = 1004.6  # just over the 0.5 s blip filter, so it stays in history
    client._handle_speaking_stop({"user_id": "blipper"})
    member = client.speaker_during(window_end_monotonic=1010.0, window_duration_seconds=10.0)
    assert member is None
    assert client.attribution_misses.get("low_coverage") == 1


def test_speaker_during_short_line_needs_only_a_share_of_it(
    client: DiscordRPCClient,
) -> None:
    """The bar scales down for short lines: 1 s of a 2 s line is plenty."""
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    client._handle_voice_state({"user": {"id": "alice", "username": "alice"}, "voice_state": {}})
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "alice"})
    clock.t = 1001.0
    client._handle_speaking_stop({"user_id": "alice"})
    member = client.speaker_during(window_end_monotonic=1001.5, window_duration_seconds=2.0)
    assert member is not None and member.user_id == "alice"


def test_speaker_during_respects_lookback_window(client: DiscordRPCClient) -> None:
    """A SPEAKING_START long before the chunk doesn't get credited."""
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    client._handle_voice_state({
        "user": {"id": "alice", "username": "alice"},
        "voice_state": {},
    })
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "alice"})
    clock.t = 1001.0
    client._handle_speaking_stop({"user_id": "alice"})
    # Chunk ends 10s later, well past the 2.5s attribution window.
    member = client.speaker_during(window_end_monotonic=1011.0)
    assert member is None


# ── Mode + is_active() ───────────────────────────────────────────────────────

def test_mode_default_from_config(config: DiscordConfig, bus: EventBus) -> None:
    config.default_mode = "on"
    c = DiscordRPCClient(config=config, bus=bus)
    assert c.mode == "on"


def test_set_mode_valid_values(client: DiscordRPCClient) -> None:
    client.set_mode("on")
    assert client.mode == "on"
    client.set_mode("off")
    assert client.mode == "off"
    client.set_mode("auto")
    assert client.mode == "auto"


def test_set_mode_rejects_garbage(client: DiscordRPCClient) -> None:
    with pytest.raises(ValueError):
        client.set_mode("crazy")  # type: ignore[arg-type]


def test_is_active_off_is_false_even_when_connected(
    client: DiscordRPCClient,
) -> None:
    client.connected = True
    client.current_channel_id = "ch1"
    client.set_mode("off")
    assert client.is_active() is False


def test_is_active_on_requires_connection(client: DiscordRPCClient) -> None:
    """Force-on without an actual RPC connection isn't really 'on' — we'd
    have no speaker data to use."""
    client.set_mode("on")
    client.connected = False
    assert client.is_active() is False
    client.connected = True
    # Force-on with connection but no channel: caller accepts 'unknown'.
    assert client.is_active() is True


def test_is_active_auto_requires_connection_and_channel(client: DiscordRPCClient) -> None:
    client.set_mode("auto")
    client.connected = False
    client.current_channel_id = "ch1"
    assert client.is_active() is False  # no connection
    client.connected = True
    client.current_channel_id = None
    assert client.is_active() is False  # no channel
    client.current_channel_id = "ch1"
    assert client.is_active() is True


# ── Snapshot shape ───────────────────────────────────────────────────────────

def test_snapshot_exposes_required_fields(client: DiscordRPCClient) -> None:
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    client.connected = True
    client.current_channel_id = "ch1"
    client.current_channel_name = "General"
    client._handle_voice_state({
        "user": {"id": "u1", "username": "alice", "global_name": "Alice"},
        "voice_state": {"mute": True},
    })
    client._handle_speaking_start({"user_id": "u1"})
    snap = client.snapshot()
    assert snap["connected"] is True
    assert snap["channel_id"] == "ch1"
    assert snap["channel_name"] == "General"
    assert snap["mode"] == "auto"
    assert len(snap["members"]) == 1
    member = snap["members"][0]
    assert member["user_id"] == "u1"
    assert member["display"] == "Alice"
    assert member["speaking"] is True
    assert member["mute"] is True
    assert "avatar_url" in member
    assert snap["self_id"] is None


async def test_handshake_remembers_the_local_user(client: DiscordRPCClient) -> None:
    class Conn:
        async def send(self, op: int, payload: dict[str, object]) -> None:
            pass

        async def recv(self) -> tuple[int, dict[str, object]]:
            return 1, {"evt": "READY", "data": {"user": {"id": "42", "username": "me"}}}

    client._conn = Conn()  # type: ignore[assignment]
    await client._handshake()
    assert client.snapshot()["self_id"] == "42"


def _member(client: DiscordRPCClient, uid: str) -> None:
    client._handle_voice_state({"user": {"id": uid, "username": uid}, "voice_state": {}})


def test_duplicate_start_does_not_leave_an_open_entry(client: DiscordRPCClient) -> None:
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "sy"})
    clock.t = 1000.5
    client._handle_speaking_start({"user_id": "sy"})
    clock.t = 1002.0
    client._handle_speaking_stop({"user_id": "sy"})
    assert [e for e in client._speaking_history if e[1] is None] == []


def test_stop_after_leave_closes_the_entry(client: DiscordRPCClient) -> None:
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    _member(client, "sy")
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "sy"})
    clock.t = 1003.0
    client._handle_voice_state_delete({"user": {"id": "sy"}})
    assert [e for e in client._speaking_history if e[1] is None] == []
    clock.t = 1004.0
    client._handle_speaking_stop({"user_id": "sy"})  # late STOP is harmless
    assert client._speaking_history[-1] == [1000.0, 1003.0, "sy"]


def test_stuck_speaker_does_not_win_later_chunks(client: DiscordRPCClient) -> None:
    """A START whose STOP never arrives must not attribute every chunk for
    the rest of the call to that person."""
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    _member(client, "sy")
    _member(client, "bob")
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "sy"})  # never stops
    clock.t = 1200.0
    client._handle_speaking_start({"user_id": "bob"})
    clock.t = 1204.0
    client._handle_speaking_stop({"user_id": "bob"})
    member = client.speaker_during(window_end_monotonic=1205.0, window_duration_seconds=6.0)
    assert member is not None and member.user_id == "bob"


async def test_speaking_changes_publish_state(client: DiscordRPCClient, bus: EventBus) -> None:
    _member(client, "u1")
    q = await bus.open_queue([Topics.DISCORD_STATE])
    await client._dispatch_frame({"cmd": "DISPATCH", "evt": "SPEAKING_START", "data": {"user_id": "u1"}})
    await client._dispatch_frame({"cmd": "DISPATCH", "evt": "SPEAKING_STOP", "data": {"user_id": "u1"}})
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    assert [next(m["speaking"] for m in e.payload["members"] if m["user_id"] == "u1") for e in events] == [True, False]


# ── Channel re-select, name cache, reconnect ────────────────────────────────


class FakeDiscord:
    """Answers RPC requests only when the test dispatches the reply frame,
    the same way the real event loop does. A handler that awaits a request
    from inside _dispatch_frame therefore deadlocks, as it did in prod."""

    def __init__(self, client: DiscordRPCClient, voice_states: list[dict[str, Any]]) -> None:
        self.client = client
        self.voice_states = voice_states
        self.sent: list[tuple[str, str | None]] = []
        self._n = 0
        client._request = self.request  # type: ignore[method-assign]

    async def request(
        self, cmd: str, args: dict[str, Any] | None = None, evt: str | None = None, timeout: float = 30.0
    ) -> dict[str, Any]:
        self._n += 1
        nonce = f"n{self._n}"
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.client._pending[nonce] = fut
        self.sent.append((cmd, evt))
        return await asyncio.wait_for(fut, timeout=2.0)

    async def answer_all(self) -> None:
        """Play the event loop: reply to every pending request until idle."""
        for _ in range(200):
            await asyncio.sleep(0)
            for nonce in list(self.client._pending):
                await self.client._dispatch_frame(
                    {"cmd": "X", "nonce": nonce, "data": {"voice_states": self.voice_states}}
                )
            if not self.client._pending and not self.client._background:
                return


def _vs(uid: str, name: str) -> dict[str, Any]:
    return {"user": {"id": uid, "username": uid, "global_name": name}, "voice_state": {}}


async def test_channel_select_event_does_not_block_the_event_loop(client: DiscordRPCClient) -> None:
    """Regression: VOICE_CHANNEL_SELECT mid-call froze the event loop for
    ~8 minutes (every request timed out) and left `members` empty."""
    fake = FakeDiscord(client, [_vs("u1", "Alice"), _vs("u2", "Bob")])
    await asyncio.wait_for(
        client._dispatch_frame(
            {"cmd": "DISPATCH", "evt": "VOICE_CHANNEL_SELECT", "data": {"channel_id": "c1"}}
        ),
        timeout=0.5,
    )
    await fake.answer_all()
    assert client.current_channel_id == "c1"
    assert {m.display for m in client.members.values()} == {"Alice", "Bob"}
    assert ("SUBSCRIBE", "SPEAKING_START") in fake.sent


async def test_same_channel_refresh_keeps_members_and_open_speaking(client: DiscordRPCClient) -> None:
    fake = FakeDiscord(client, [_vs("u1", "Alice")])
    client.current_channel_id = "c1"
    _member(client, "u1")
    client._handle_speaking_start({"user_id": "u1"})
    task = asyncio.create_task(client._handle_channel_select({"channel_id": "c1"}))
    await fake.answer_all()
    await task
    assert "u1" in client.members
    assert "u1" in client._speaking_starts
    assert not [s for s in fake.sent if s[0] == "SUBSCRIBE"]  # a refresh only


async def test_member_refresh_drops_people_who_left(client: DiscordRPCClient) -> None:
    fake = FakeDiscord(client, [_vs("u1", "Alice")])
    client.current_channel_id = "c1"
    _member(client, "u1")
    _member(client, "gone")
    task = asyncio.create_task(client._handle_channel_select({"channel_id": "c1"}))
    await fake.answer_all()
    await task
    assert set(client.members) == {"u1"}


def test_known_name_survives_members_being_cleared(client: DiscordRPCClient) -> None:
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    client._handle_voice_state(_vs("u1", "Alice"))
    client.members.clear()  # disconnect / channel re-select
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "u1"})
    clock.t = 1003.0
    client._handle_speaking_stop({"user_id": "u1"})
    member = client.speaker_during(window_end_monotonic=1003.5, window_duration_seconds=4.0)
    assert member is not None and member.display == "Alice"


async def test_placeholder_is_renamed_once_the_name_arrives(client: DiscordRPCClient, bus: EventBus) -> None:
    clock = FixedClock()
    client._now = clock  # type: ignore[method-assign]
    clock.t = 1000.0
    client._handle_speaking_start({"user_id": "123456789"})
    clock.t = 1003.0
    client._handle_speaking_stop({"user_id": "123456789"})
    member = client.speaker_during(window_end_monotonic=1003.5, window_duration_seconds=4.0)
    assert member is not None and member.display.startswith("Discord user")

    q = await bus.open_queue([Topics.SPEAKER_RENAMED])
    await client._dispatch_frame({"cmd": "DISPATCH", "evt": "VOICE_STATE_CREATE", "data": _vs("123456789", "Carol")})
    assert q.get_nowait().payload == {"speaker_label": "Discord_123456789", "display_name": "Carol"}
    assert q.empty()


async def test_nickname_change_renames_earlier_lines(client: DiscordRPCClient, bus: EventBus) -> None:
    q = await bus.open_queue([Topics.SPEAKER_RENAMED])
    await client._dispatch_frame({"cmd": "DISPATCH", "evt": "VOICE_STATE_CREATE", "data": _vs("u1", "Alice")})
    assert q.empty()  # first sighting is not a rename
    await client._dispatch_frame(
        {"cmd": "DISPATCH", "evt": "VOICE_STATE_UPDATE", "data": {**_vs("u1", "Alice"), "nick": "Al"}}
    )
    assert q.get_nowait().payload == {"speaker_label": "Discord_u1", "display_name": "Al"}


async def test_dropped_connection_reconnects(client: DiscordRPCClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(discord_rpc, "RECONNECT_BACKOFF_SECONDS", (0.0,))
    calls: list[bool] = []

    async def fake_start(interactive: bool = True) -> None:
        calls.append(interactive)
        if len(calls) >= 2:
            client.connected = True

    client.start = fake_start  # type: ignore[method-assign]
    client._schedule_reconnect()
    assert client._reconnect_task is not None
    await asyncio.wait_for(client._reconnect_task, timeout=1.0)
    assert client.connected
    assert calls == [False, False]  # never pops the Authorize dialog itself
    assert not client.reconnecting


async def test_reconnect_stops_when_discord_needs_authorization(
    client: DiscordRPCClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(discord_rpc, "RECONNECT_BACKOFF_SECONDS", (0.0,))
    calls = 0

    async def fake_start(interactive: bool = True) -> None:
        nonlocal calls
        calls += 1
        client._needs_authorization = True

    client.start = fake_start  # type: ignore[method-assign]
    client._schedule_reconnect()
    assert client._reconnect_task is not None
    await asyncio.wait_for(client._reconnect_task, timeout=1.0)
    assert calls == 1
    assert not client.connected


async def test_event_loop_end_after_boot_schedules_reconnect(client: DiscordRPCClient) -> None:
    class ClosedConn:
        async def recv(self) -> tuple[int, dict[str, Any]]:
            raise discord_rpc._ConnectionClosed()

    scheduled: list[bool] = []
    client._schedule_reconnect = lambda: scheduled.append(True)  # type: ignore[method-assign]
    client._conn = ClosedConn()  # type: ignore[assignment]
    client.connected = True
    await client._event_loop()
    assert scheduled == [True]
    assert not client.connected

    # A connection that dies mid-start() is reported by start(), not retried.
    scheduled.clear()
    await client._event_loop()
    assert scheduled == []


async def test_guild_names_are_read_once_per_server(client: DiscordRPCClient) -> None:
    replies = {
        "GET_GUILD": {"name": "Jev Lab"},
        "GET_CHANNELS": {"channels": [{"id": "1", "name": "jev-dev"}, {"id": "2"}, "junk"]},
    }
    sent: list[str] = []

    async def request(
        cmd: str, args: dict[str, Any] | None = None, evt: str | None = None, timeout: float = 30.0
    ) -> dict[str, Any]:
        sent.append(cmd)
        return {"data": replies.get(cmd, {"voice_states": [_vs("u1", "Alice")]})}

    client._request = request  # type: ignore[method-assign]
    await client._handle_channel_select({"channel_id": "c1", "guild_id": "g1"})
    await asyncio.gather(*client._background)
    assert client.guild_name == "Jev Lab"
    assert client.snapshot()["guild_channels"] == ["jev-dev"]
    await client._handle_channel_select({"channel_id": "c2", "guild_id": "g1"})
    await asyncio.gather(*client._background)
    assert sent.count("GET_GUILD") == 1


async def test_guild_name_failure_leaves_attribution_alone(client: DiscordRPCClient) -> None:
    async def request(
        cmd: str, args: dict[str, Any] | None = None, evt: str | None = None, timeout: float = 30.0
    ) -> dict[str, Any]:
        if cmd.startswith("GET_GUILD"):
            raise RuntimeError("Discord RPC command GET_GUILD timed out")
        return {"data": {"voice_states": [_vs("u1", "Alice")]}}

    client._request = request  # type: ignore[method-assign]
    await client._handle_channel_select({"channel_id": "c1", "guild_id": "g1"})
    await asyncio.gather(*client._background)
    assert client.guild_name is None
    assert {m.display for m in client.members.values()} == {"Alice"}
