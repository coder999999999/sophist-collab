"""Tone: detected each round like mode, pinnable from the goal, written
into every play prompt."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from brain_fakes import ScriptedProvider, fast_reply, make_pipeline, utt

from sophist.collab.goal import GoalError
from sophist.collab.modes import DEFAULT_TONE, TONE_FRAGMENTS, TONES
from sophist.collab.plays import BufferedLine, fast_round_schema, parse_fast_round
from sophist.event_bus import Topics

# Lines share words with fast_reply()'s default topic so the topic is
# grounded and collab.topic is published (the deep lane reads tone from it).
LONG = "we tested rollback on staging last week and it took about four minutes end to end honestly"


async def _drain(queue: asyncio.Queue[Any]) -> list[Any]:
    out = []
    while not queue.empty():
        out.append(queue.get_nowait())
    return out


async def _round(p: Any, uid: str, who: str, text: str) -> None:
    await p.ingest(utt(uid, who, text))
    assert await p.fast.run_round() is not None


def test_schema_and_prompt_carry_tone() -> None:
    from sophist.collab.fastlane import FAST_SYSTEM

    schema = fast_round_schema(["web"])
    assert schema["properties"]["tone"]["enum"] == list(TONES)
    assert "tone" in schema["required"] and "tone_confidence" in schema["required"]
    assert "tone: how the room is talking" in FAST_SYSTEM
    assert "write every play in the TONE" in FAST_SYSTEM
    assert set(TONE_FRAGMENTS) == set(TONES)
    for frag in TONE_FRAGMENTS.values():
        assert "Example:" in frag  # the model matches a sound, not a label


def test_parse_tone_defaults_on_garbage() -> None:
    lines = [BufferedLine(id="u1", speaker="A", text="anything")]
    parsed = parse_fast_round(fast_reply(tone="dry", tone_confidence=0.8), lines, enabled_sources=[], allowed_kinds=[])
    assert (parsed.tone, parsed.tone_confidence) == ("dry", 0.8)
    parsed = parse_fast_round(fast_reply(tone="snarky", tone_confidence=0.9), lines, enabled_sources=[], allowed_kinds=[])
    assert (parsed.tone, parsed.tone_confidence) == (DEFAULT_TONE, 0.0)
    assert "tone:snarky" in parsed.rejected
    parsed = parse_fast_round(fast_reply(tone="sharp", tone_confidence="lots"), lines, enabled_sources=[], allowed_kinds=[])
    assert (parsed.tone, parsed.tone_confidence) == ("sharp", 0.0)


async def test_tone_switches_with_hysteresis_and_reaches_the_prompt_and_topic() -> None:
    provider = ScriptedProvider(
        replies=[
            fast_reply(tone="dry", tone_confidence=0.4),  # not sure → stays straight
            fast_reply(tone="dry", tone_confidence=0.9),  # sure → dry
            fast_reply(tone="playful", tone_confidence=0.3),  # flicker → stays dry
        ]
    )
    p = make_pipeline(provider)
    q = await p._bus.open_queue([Topics.COLLAB_TOPIC])

    await _round(p, "u1", "Alice", LONG)
    assert f"LAST TONE: {DEFAULT_TONE}." in provider.calls[0]["user"]
    await _round(p, "u2", "Bob", "great, another friday rollback on staging, what could possibly go wrong this time")
    await _round(p, "u3", "Alice", "okay but the last staging rollback was genuinely a mess and you know it")
    assert "LAST TONE: dry. Tone: dry." in provider.calls[2]["user"]

    tones = [(ev.payload["tone"], ev.payload["tone_source"]) for ev in await _drain(q)]
    assert tones == [("straight", "auto"), ("dry", "auto"), ("dry", "auto")]

    p.fast.reset()
    assert p.fast._tone == DEFAULT_TONE


async def test_pinned_tone_wins_and_is_marked_user() -> None:
    provider = ScriptedProvider(replies=[fast_reply(tone="playful", tone_confidence=0.95)])
    p = make_pipeline(provider)
    await p.goal_store.update(tone_override="sharp")
    q = await p._bus.open_queue([Topics.COLLAB_TOPIC])

    await _round(p, "u1", "Alice", LONG)
    user = provider.calls[0]["user"]
    assert "TONE: sharp (pinned by the user; answer tone=sharp). Tone: sharp." in user
    (ev,) = await _drain(q)
    assert (ev.payload["tone"], ev.payload["tone_confidence"], ev.payload["tone_source"]) == ("sharp", 1.0, "user")
    # Detection did not leak into the lane's own state.
    assert p.fast._tone == DEFAULT_TONE

    await p.goal_store.update(tone_override=None)
    assert p.goal_store.current.tone_override is None


async def test_goal_rejects_unknown_tone() -> None:
    p = make_pipeline(ScriptedProvider())
    with pytest.raises(GoalError, match="tone_override"):
        await p.goal_store.update(tone_override="snarky")
    assert p.goal_store.current.to_payload()["tone_override"] is None


async def test_deep_respond_carries_the_tone() -> None:
    from sophist.collab.plays import Play  # noqa: F401  (import check: deep lane still builds plays)

    provider = ScriptedProvider(replies=[fast_reply(tone="dry", tone_confidence=0.9)])
    provider.default = {"bullets": ["Sure, a Friday deploy. Bold.", "Or we wait.", "Who's on call?"], "quote": "friday deploy"}
    p = make_pipeline(provider)
    await _round(p, "u1", "Bob", "great, another friday deploy to staging, what could possibly go wrong this time")
    await p.deep.run_action("r1", "respond", "u1", None, None)
    respond = [c for c in provider.calls if "TARGET" in (c.get("system") or "")]
    assert respond, "respond call not made"
    assert TONE_FRAGMENTS["dry"] in respond[-1]["user"]

    await p.goal_store.update(tone_override="playful")
    await p.deep.run_action("r2", "respond", "u1", None, None)
    respond = [c for c in provider.calls if "TARGET" in (c.get("system") or "")]
    assert TONE_FRAGMENTS["playful"] in respond[-1]["user"]
