"""Authorization tests for the `/sophist *` slash command surface.

Discord treats a slash-command group with no `default_member_permissions`
as usable by `@everyone`. These commands can pull the bot into a voice
channel and transcribe it through the operator's machine, so the cog gates
every command on an explicit allowlist and fails CLOSED when none is set.

The real py-cord is used here (it's a hard dependency of the bot path) but
no gateway connection is made — `cog_check` is driven directly, the same
entry point `ApplicationCommand.can_run` uses.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from sophist.config import Config, DiscordBotConfig
from sophist.integrations.discord_bot.commands import (
    _authorized_ids,
    build_sophist_cog,
)


def _ctx(**bot_kwargs: Any) -> SimpleNamespace:
    """Minimal Context stand-in — the cog check only reads config."""
    bot_kwargs.setdefault("enabled", True)
    bot_kwargs.setdefault("guild_id", 999)
    return SimpleNamespace(config=Config(discord_bot=DiscordBotConfig(**bot_kwargs)))


class _FakeCommand:
    def __init__(self, name: str) -> None:
        self.qualified_name = name


class _FakeCommandCtx:
    """Stands in for `discord.ApplicationContext`."""

    def __init__(
        self,
        author_id: int | None,
        command: str = "sophist join",
        bot: Any = None,
    ) -> None:
        self.author = None if author_id is None else SimpleNamespace(id=author_id)
        self.command = _FakeCommand(command)
        self.bot = bot  # can_run() calls ctx.bot.can_run(ctx) for global checks
        self.replies: list[str] = []

    async def respond(self, message: str, ephemeral: bool = False) -> None:
        self.replies.append(message)


# ── Allowlist resolution ─────────────────────────────────────────────────────


def test_empty_config_authorizes_nobody() -> None:
    assert _authorized_ids(_ctx()) == frozenset()


def test_self_user_id_is_implicitly_authorized() -> None:
    assert _authorized_ids(_ctx(self_user_id=111)) == frozenset({111})


def test_explicit_list_and_self_are_merged() -> None:
    ctx = _ctx(authorized_user_ids=[222, 333], self_user_id=111)
    assert _authorized_ids(ctx) == frozenset({111, 222, 333})


def test_zero_sentinel_is_not_a_user_id() -> None:
    """0 is the "unset" sentinel for both fields, not a real snowflake."""
    ctx = _ctx(authorized_user_ids=[0, 222], self_user_id=0)
    assert _authorized_ids(ctx) == frozenset({222})


# ── The gate itself ──────────────────────────────────────────────────────────


def _cog(**bot_kwargs: Any) -> Any:
    return build_sophist_cog(_ctx(**bot_kwargs), SimpleNamespace())


_EXPECTED_COMMANDS = {
    "sophist join",
    "sophist leave",
    "sophist start",
    "sophist stop",
    "sophist status",
    "sophist post-results",
}


def test_command_surface_matches_what_the_gate_tests_walk() -> None:
    """The gate tests below iterate `walk_commands()`, so they only prove
    coverage for what it yields. Pin the surface so a new command or
    subgroup forces this list — and a look at its gating — to be updated."""
    names = {c.qualified_name for c in _cog().walk_commands()}
    assert names == _EXPECTED_COMMANDS


@pytest.mark.asyncio
async def test_authorized_user_passes_every_command() -> None:
    cog = _cog(authorized_user_ids=[4242])
    for command in cog.walk_commands():
        ctx = _FakeCommandCtx(4242, command.qualified_name)
        assert await cog.cog_check(ctx) is True, command.qualified_name


@pytest.mark.asyncio
async def test_unauthorized_user_is_denied_every_command() -> None:
    cog = _cog(authorized_user_ids=[4242])
    for command in cog.walk_commands():
        ctx = _FakeCommandCtx(1337, command.qualified_name)
        assert await cog.cog_check(ctx) is False, command.qualified_name
        assert ctx.replies, "denial should tell the caller why"


@pytest.mark.asyncio
async def test_fails_closed_when_no_allowlist_configured() -> None:
    """The dangerous default: bot enabled, allowlist forgotten."""
    cog = _cog()
    ctx = _FakeCommandCtx(4242)
    assert await cog.cog_check(ctx) is False
    assert "authorized_user_ids" in ctx.replies[0]


@pytest.mark.asyncio
async def test_denial_reports_the_caller_id_so_it_can_be_allowlisted() -> None:
    cog = _cog(authorized_user_ids=[4242])
    ctx = _FakeCommandCtx(1337)
    await cog.cog_check(ctx)
    assert "1337" in ctx.replies[0]


@pytest.mark.asyncio
async def test_missing_author_is_denied() -> None:
    cog = _cog(authorized_user_ids=[4242])
    assert await cog.cog_check(_FakeCommandCtx(None)) is False


@pytest.mark.asyncio
async def test_denial_survives_a_failing_reply() -> None:
    """A dead interaction must not turn a denial into an exception that
    py-cord's error path could mistake for something other than a check
    failure."""
    cog = _cog(authorized_user_ids=[4242])
    ctx = _FakeCommandCtx(1337)

    async def boom(message: str, ephemeral: bool = False) -> None:
        raise RuntimeError("interaction expired")

    ctx.respond = boom  # type: ignore[assignment]
    assert await cog.cog_check(ctx) is False


def test_group_is_hidden_from_ordinary_members_by_default() -> None:
    """Defense in depth: Discord's own UI should not offer the commands to
    members who cannot manage the guild."""
    perms = type(_cog()).sophist.default_member_permissions
    assert perms is not None
    assert perms.manage_guild is True


# ── The real py-cord invocation path ─────────────────────────────────────────
#
# Everything above calls `cog_check` directly, which proves the predicate is
# right but NOT that py-cord ever calls it. Those tests would stay green if the
# method were renamed, if the cog stopped being attached to a subcommand, or if
# a py-cord upgrade stopped awaiting the coroutine — and each of those silently
# authorizes every guild member. These go through `can_run`, the same entry
# point `ApplicationCommand.prepare` uses.


@pytest.mark.asyncio
async def test_pycord_actually_invokes_the_gate_for_every_command() -> None:
    import discord

    bot = discord.Bot(intents=discord.Intents.none())
    bot.add_cog(_cog(authorized_user_ids=[4242]))
    group = next(
        c for c in bot.pending_application_commands if c.name == "sophist"
    )

    checked = 0
    for command in group.walk_commands():
        # cog must be attached, or can_run skips the check entirely
        assert command.cog is not None, command.qualified_name
        name = command.qualified_name
        assert await command.can_run(_FakeCommandCtx(4242, name, bot)) is True, name
        assert await command.can_run(_FakeCommandCtx(1337, name, bot)) is False, name
        checked += 1
    assert checked == len(_EXPECTED_COMMANDS), (
        f"expected the full command surface, walked only {checked}"
    )


@pytest.mark.asyncio
async def test_gate_is_not_voided_by_an_unawaited_coroutine() -> None:
    """`cog_check` is async while py-cord types it sync. If a future release
    stopped awaiting it, `if not ret` would see a truthy coroutine object and
    authorize everyone. Assert a real bool comes back."""
    import discord

    bot = discord.Bot(intents=discord.Intents.none())
    bot.add_cog(_cog(authorized_user_ids=[4242]))
    group = next(
        c for c in bot.pending_application_commands if c.name == "sophist"
    )
    command = next(iter(group.walk_commands()))

    result = await command.can_run(_FakeCommandCtx(1337, "sophist join", bot))
    assert result is False
    assert isinstance(result, bool)


@pytest.mark.asyncio
async def test_error_listener_swallows_the_denial_exception() -> None:
    """`prepare()` raises `discord.CheckFailure` (base ApplicationCommandError),
    NOT `discord.ext.commands.CheckFailure` (base CommandError). They are
    unrelated classes, so testing the wrong one swallows nothing and every
    denial prints a spurious traceback.

    Asserting on the return value would NOT catch that — the listener returns
    None down both branches. The observable difference is whether it logs.
    """
    import discord
    from structlog.testing import capture_logs

    cog = _cog(authorized_user_ids=[4242])
    with capture_logs() as logs:
        await cog.on_application_command_error(
            _FakeCommandCtx(1337), discord.CheckFailure("denied")
        )
    assert not [e for e in logs if e.get("event") == "discord_bot.command_error"], (
        "a routine authorization denial was logged as a command error"
    )


@pytest.mark.asyncio
async def test_error_listener_logs_real_errors_instead_of_reraising() -> None:
    """Re-raising inside a py-cord listener routes to `Client.on_error`, which
    prints a bare traceback and bypasses structlog."""
    from structlog.testing import capture_logs

    cog = _cog(authorized_user_ids=[4242])
    with capture_logs() as logs:
        await cog.on_application_command_error(
            _FakeCommandCtx(4242), RuntimeError("boom")
        )
    errors = [e for e in logs if e.get("event") == "discord_bot.command_error"]
    assert len(errors) == 1, "a genuine command error should be logged"
    assert "boom" in errors[0]["error"]
