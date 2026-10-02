"""Line tags: optional joking / sarcastic / feeling tags on transcript
lines (docs/superpowers/specs/2026-10-02-line-tags-design.md)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from brain_fakes import FakeClock, ScriptedProvider, make_config, make_pipeline, utt
from fastapi import FastAPI

from sophist.collab.line_tags import (
    FUN_TAGS,
    LEVELS,
    LineTagsError,
    allowed_tags,
    line_tags_schema,
    parse_tags,
)
from sophist.collab.plays import BufferedLine
from sophist.config import LineTagsConfig
from sophist.context import Context
from sophist.event_bus import EventBus, Topics
from sophist.server.routes_api import build_api_router
from sophist.user_settings import UserSettingsFile

LINES = [
    BufferedLine(id="u1", speaker="Speaker A", text="So we're shipping the migration at 4:55 on a Friday."),
    BufferedLine(id="u2", speaker="Speaker B", text="It's fine, I tested it on my machine."),
    BufferedLine(id="u3", speaker="You", text="Ha, famous last words.", is_user=True),
    BufferedLine(id="u4", speaker="Speaker B", text="I've answered that three times already. It replays."),
]


def _tag(uid: str, tag: str, quote: str, confidence: float = 0.9) -> dict[str, Any]:
    return {"id": uid, "tag": tag, "quote": quote, "confidence": confidence}


def _parse(tags: list[dict[str, Any]], *, level: str = "all", new: set[str] | None = None, **cfg: Any) -> Any:
    return parse_tags(
        {"tags": tags},
        LINES,
        new_ids=new if new is not None else {line.id for line in LINES},
        level=level,
        config=LineTagsConfig(**cfg),
    )


async def _drain(queue: asyncio.Queue[Any]) -> list[Any]:
    out = []
    while not queue.empty():
        out.append(queue.get_nowait())
    return out


# ── Vocabulary and parsing ────────────────────────────────────────────────


def test_levels_and_vocabulary() -> None:
    assert LEVELS == ("off", "fun", "all")
    assert allowed_tags("off") == ()
    assert allowed_tags("fun") == FUN_TAGS == ("joking", "sarcastic")
    assert allowed_tags("all") == ("joking", "sarcastic", "excited", "worried", "frustrated", "unsure")
    schema = line_tags_schema("fun")
    assert schema["properties"]["tags"]["items"]["properties"]["tag"]["enum"] == ["joking", "sarcastic"]


def test_parse_keeps_grounded_tags_with_the_exact_span() -> None:
    kept, rejected = _parse([
        _tag("u1", "sarcastic", "on a friday"),
        _tag("u4", "frustrated", '"three times already"'),
    ])
    assert kept == [
        {"utterance_id": "u1", "tag": "sarcastic", "quote": "on a Friday"},
        {"utterance_id": "u4", "tag": "frustrated", "quote": "three times already"},
    ]
    assert rejected == []


def test_parse_rejects_what_the_spec_rules_out() -> None:
    kept, rejected = _parse(
        [
            _tag("u1", "snarky", "on a Friday"),  # not in the vocabulary
            _tag("u4", "frustrated", "three times already"),  # not allowed at fun
            _tag("u2", "joking", "worked on the server"),  # not in that line
            _tag("u3", "joking", "famous last words"),  # the user's own line
            _tag("u9", "joking", "anything"),  # no such line
            _tag("u2", "joking", "on my machine", confidence=0.5),  # unsure
        ],
        level="fun",
    )
    assert kept == []
    assert rejected == [
        "tag:unknown:snarky",
        "tag:level:frustrated",
        "tag:quote:u2",
        "tag:user:u3",
        "tag:line:u9",
        "tag:confidence:u2",
    ]


def test_parse_only_tags_new_lines_once_and_caps_the_round() -> None:
    kept, rejected = _parse(
        [
            _tag("u1", "sarcastic", "on a Friday"),  # old line
            _tag("u2", "joking", "on my machine"),
            _tag("u2", "sarcastic", "It's fine"),  # second tag, same line
            _tag("u4", "frustrated", "three times"),
        ],
        new={"u2", "u4"},
        max_per_round=1,
    )
    assert [t["utterance_id"] for t in kept] == ["u2"]
    assert rejected == ["tag:old_line:u1", "tag:duplicate:u2", "tag:cap:u4"]


def test_parse_can_tag_the_user_when_configured() -> None:
    kept, _ = _parse([_tag("u3", "joking", "famous last words")], tag_user=True)
    assert kept == [{"utterance_id": "u3", "tag": "joking", "quote": "famous last words"}]


def test_parse_survives_garbage() -> None:
    cfg = LineTagsConfig()
    for data in (None, {}, {"tags": "nope"}, {"tags": [1, None, {"id": 3}]}):
        kept, _ = parse_tags(data, LINES, new_ids={"u1"}, level="all", config=cfg)
        assert kept == []


# ── The two switches ──────────────────────────────────────────────────────


async def test_off_makes_no_calls() -> None:
    provider = ScriptedProvider()
    p = make_pipeline(provider)
    assert p.line_tags is not None and p.line_tags.level == "off"
    for i in range(10):
        await p.ingest(utt(f"u{i}", "Alice", "honestly this is the best day of my whole life"))
    assert not p.line_tags.should_run()
    assert await p.line_tags.maybe_run() is None
    assert provider.calls == []


async def test_disabled_feature_builds_nothing() -> None:
    provider = ScriptedProvider()
    p = make_pipeline(provider, config=make_config(line_tags={"enabled": False, "level": "all"}))
    assert p.line_tags is None
    for i in range(10):
        await p.ingest(utt(f"u{i}", "Alice", "honestly this is the best day of my whole life"))
    assert provider.calls == []


# ── Rounds ────────────────────────────────────────────────────────────────


async def test_round_publishes_tags_records_cost_and_snapshot() -> None:
    bus = EventBus()
    q = await bus.open_queue([Topics.COLLAB_LINE_TAGS, Topics.BRAIN_CALL])
    provider = ScriptedProvider(replies=[{"tags": [_tag("u2", "joking", "tested it on my machine")]}])
    p = make_pipeline(provider, bus=bus, config=make_config(line_tags={"level": "fun"}))
    await p.ingest(utt("u1", "Alice", "So we're shipping the migration at 4:55 on a Friday."))
    await p.ingest(utt("u2", "Bob", "It's fine, I tested it on my machine."))
    await p.ingest(utt("u3", "Alice", "Okay but what happens to the webhook queue?"))
    assert p.line_tags is not None and p.line_tags.should_run()
    tags = await p.line_tags.run_round()
    assert tags == [{"utterance_id": "u2", "tag": "joking", "quote": "tested it on my machine"}]

    call = provider.calls[0]
    assert call["model"] == "fast-model" and call["schema_name"] == "line_tags"
    assert "[u2] Speaker B: It's fine, I tested it on my machine. <NEW" in call["user"]
    assert "Bob" not in call["user"] and "Alice" not in call["user"]  # pseudonyms only
    assert "excited" not in call["system"]  # only the level's tags are offered

    events = await _drain(q)
    assert [e.payload for e in events if e.topic == Topics.COLLAB_LINE_TAGS] == [{"level": "fun", "tags": tags}]
    call_rows = [e.payload for e in events if e.topic == Topics.BRAIN_CALL]
    assert call_rows and call_rows[0]["lane"] == "fast" and call_rows[0]["action"] == "tags"

    snap = p.line_tags.snapshot()
    assert snap == {"enabled": True, "level": "fun", "levels": ["off", "fun", "all"], "tags": tags}
    # Consumed: nothing new, so no second round.
    assert not p.line_tags.should_run()


async def test_cadence_lines_or_time() -> None:
    clock = FakeClock()
    provider = ScriptedProvider()
    provider.default = {"tags": []}
    p = make_pipeline(provider, config=make_config(line_tags={"level": "all"}))
    assert p.line_tags is not None
    p.line_tags._clock = clock
    await p.ingest(utt("u1", "Alice", "one"))
    await p.ingest(utt("u2", "Bob", "two"))
    assert not p.line_tags.should_run()
    await p.ingest(utt("u3", "Alice", "three"))
    assert p.line_tags.should_run()
    await p.line_tags.run_round()
    await p.ingest(utt("u4", "Bob", "four"))
    assert not p.line_tags.should_run()
    clock.advance(10.0)
    assert p.line_tags.should_run()


async def test_user_lines_dont_count_toward_cadence() -> None:
    p = make_pipeline(ScriptedProvider(), config=make_config(line_tags={"level": "all"}))
    assert p.line_tags is not None
    for i in range(5):
        await p.ingest(utt(f"u{i}", "Me", "talking about my day at length", is_user=True))
    assert not p.line_tags.should_run()


async def test_failed_call_drops_the_round_quietly() -> None:
    provider = ScriptedProvider(replies=[None])
    p = make_pipeline(provider, config=make_config(line_tags={"level": "fun"}))
    assert p.line_tags is not None
    for i in range(3):
        await p.ingest(utt(f"u{i}", "Alice", "a line"))
    assert await p.line_tags.run_round() is None
    assert p.line_tags.snapshot()["tags"] == []


# ── Changing the level ────────────────────────────────────────────────────


async def test_set_level_persists_publishes_and_validates(tmp_path: Path) -> None:
    bus = EventBus()
    q = await bus.open_queue([Topics.COLLAB_LINE_TAGS])
    p = make_pipeline(ScriptedProvider(), bus=bus)
    assert p.line_tags is not None
    saved = tmp_path / "settings.yaml"
    p.line_tags._persist = UserSettingsFile(saved, bus)

    snap = await p.line_tags.set_level("all")
    assert snap["level"] == "all" and p.line_tags.level == "all"
    assert yaml.safe_load(saved.read_text(encoding="utf-8")) == {"collab": {"line_tags": {"level": "all"}}}
    assert [e.payload for e in await _drain(q)] == [{"level": "all", "tags": []}]

    # No change: no write, no event.
    await p.line_tags.set_level("all")
    assert await _drain(q) == []

    with pytest.raises(LineTagsError, match="off, fun, all"):
        await p.line_tags.set_level("loud")


async def test_turning_on_mid_call_looks_back() -> None:
    provider = ScriptedProvider(replies=[{"tags": []}])
    p = make_pipeline(provider, config=make_config(line_tags={"lookback_lines": 2}))
    assert p.line_tags is not None
    for i in range(1, 5):
        await p.ingest(utt(f"u{i}", "Alice" if i % 2 else "Bob", f"line number {i}"))
    assert not p.line_tags.should_run()
    await p.line_tags.set_level("fun")
    assert p.line_tags.should_run()
    await p.line_tags.run_round()
    user = provider.calls[0]["user"]
    assert "line number 2\n" in user and "line number 3 <NEW" in user and "line number 4" in user


async def test_level_dropped_mid_round_filters_what_goes_out() -> None:
    bus = EventBus()
    q = await bus.open_queue([Topics.COLLAB_LINE_TAGS])
    tagger: Any = None

    def reply(_: dict[str, Any]) -> dict[str, Any]:
        tagger._level = "fun"  # the user stepped down while the call ran
        return {"tags": [_tag("u2", "frustrated", "three times already"), _tag("u1", "joking", "best day")]}

    p = make_pipeline(ScriptedProvider(replies=[reply]), bus=bus, config=make_config(line_tags={"level": "all"}))
    tagger = p.line_tags
    await p.ingest(utt("u1", "Alice", "best day ever, truly"))
    await p.ingest(utt("u2", "Bob", "I've said it three times already"))
    await p.ingest(utt("u3", "Alice", "fine"))
    tags = await tagger.run_round()
    assert tags == [{"utterance_id": "u1", "tag": "joking", "quote": "best day"}]
    assert [e.payload["tags"] for e in await _drain(q)] == [tags]


async def test_new_capture_session_clears_tags() -> None:
    p = make_pipeline(
        ScriptedProvider(replies=[{"tags": [_tag("u1", "joking", "best day")]}]),
        config=make_config(line_tags={"level": "fun"}),
    )
    assert p.line_tags is not None
    for i, text in enumerate(["best day ever", "sure", "okay"], start=1):
        await p.ingest(utt(f"u{i}", "Alice", text))
    await p.line_tags.run_round()
    assert p.line_tags.snapshot()["tags"]
    await p.start()
    try:
        assert p.line_tags.snapshot()["tags"] == []
        assert p.line_tags.level == "fun"  # the choice outlives the session
    finally:
        await p.close()


# ── REST ──────────────────────────────────────────────────────────────────


async def _client(**line_tags: Any) -> tuple[httpx.AsyncClient, Context]:
    cfg = make_config(line_tags=line_tags)
    bus = EventBus()
    pipeline = make_pipeline(ScriptedProvider(), bus=bus, config=cfg)
    ctx = Context(config=cfg, bus=bus)
    ctx.collab_pipeline = pipeline
    app = FastAPI()
    app.include_router(build_api_router(ctx), prefix="/api")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test"), ctx


async def test_routes_get_and_put() -> None:
    client, ctx = await _client()
    async with client:
        r = await client.get("/api/collab/line_tags")
        assert r.json() == {"enabled": True, "level": "off", "levels": ["off", "fun", "all"], "tags": []}
        r = await client.put("/api/collab/line_tags", json={"level": "fun"})
        assert r.status_code == 200 and r.json()["level"] == "fun"
        r = await client.put("/api/collab/line_tags", json={"level": "loud"})
        assert r.status_code == 400 and "off, fun, all" in r.json()["detail"]
        r = await client.put("/api/collab/line_tags", json={})
        assert r.status_code == 400
    await ctx.collab_pipeline.close()


async def test_routes_when_the_feature_is_disabled() -> None:
    client, ctx = await _client(enabled=False)
    async with client:
        r = await client.get("/api/collab/line_tags")
        assert r.json() == {"enabled": False, "level": "off", "levels": ["off", "fun", "all"], "tags": []}
        r = await client.put("/api/collab/line_tags", json={"level": "fun"})
        assert r.status_code == 409 and "collab.line_tags.enabled" in r.json()["detail"]
    await ctx.collab_pipeline.close()
