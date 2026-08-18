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

    def __init__(self, author_id: int | None, command: str = "sophist join") -> None:
        self.author = None if author_id is None else SimpleNamespace(id=author_id)
        self.command = _FakeCommand(command)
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


def test_every_command_is_gated_including_nested_subgroups() -> None:
    """`persona set` etc. live in a subgroup — group-level `checks=` only
    propagate one parent level, so the cog check has to cover them."""
    names = {c.qualified_name for c in _cog().walk_commands()}
    assert "sophist join" in names
    assert "sophist persona set" in names  # nested one level deeper
    assert "sophist post-results" in names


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
