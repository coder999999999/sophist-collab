"""Session wrap wiring: bus events in, `collab.wrap` out, model pick, route."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from brain_fakes import ScriptedProvider, make_config, make_pipeline
from fastapi import FastAPI

from sophist.collab import wrap
from sophist.collab.pipeline import CollabPipeline
from sophist.collab.providers import SettingsError
from sophist.context import Context
from sophist.event_bus import EventBus, Topics
from sophist.server.routes_api import build_api_router

T0 = datetime(2026, 9, 29, 20, 0, tzinfo=UTC)
W50 = " ".join(["word"] * 50)


def payload(uid: str, who: str, text: str, at: float) -> dict[str, Any]:
    return {
        "id": uid,
        "speaker_label": f"L_{who}",
        "display_name": who,
        "text": text,
        "timestamp": (T0 + timedelta(seconds=at)).isoformat(),
        "source": "loopback",
        "is_user": False,
    }


async def _session(p: CollabPipeline, *, echo: bool = True) -> None:
    n = 0

    async def say(who: str, text: str, at: float) -> None:
        nonlocal n
        n += 1
        await p.ingest(payload(f"u{n}", who, text, at))

    for i in range(10):
        await say("Sam", W50, i * 10)
    if echo:
        await say("Alex", "honestly the bus schedule is the whole point of this plan", 150)
        await say("Sam", "the bus schedule though, that changes everything", 160)
        await say("Jo", "right, if the schedule is bad the bus plan dies", 170)
        await say("Rio", "bus schedule, yes, schedule matters", 180)
        await say("Rio", "okay and the lunch schedule for the bus trip back home", 190)
        await say("Sam", "lunch schedule on the bus trip, sure, the bus schedule rules", 200)
        await say("Jo", "bus trip lunch, and the schedule again, fine by me", 210)
        await say("Alex", "the bus trip home and lunch, we sorted the schedule", 220)
    await say("Jo", "ok who's bringing snacks", 700)


async def _events(queue: asyncio.Queue[Any]) -> list[dict[str, Any]]:
    out = []
    while not queue.empty():
        out.append(queue.get_nowait().payload)
    return out


async def _settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


async def test_stop_publishes_counted_rows_then_the_pick() -> None:
    provider = ScriptedProvider(replies=[{"index": 1}])
    bus = EventBus()
    p = make_pipeline(provider, bus=bus)
    q = await bus.open_queue([Topics.COLLAB_WRAP])
    await _session(p)
    await p.finish_wrap()
    first = (await _events(q))[0]
    assert first["complete"] is False
    assert "line_picked_up" not in [h["kind"] for h in first["highlights"]]
    await p._wrap_task  # type: ignore[misc]
    second = (await _events(q))[0]
    assert second["complete"] is True
    top = second["highlights"][0]
    assert top["kind"] == "line_picked_up"
    cands = p.wrap.pick_candidates()
    assert top["quote"] == cands[1]["quote"]
    assert p.wrap_payload == second
    # The model saw quotes only, no names or labels.
    sent = provider.calls[0]["user"]
    assert "Alex" not in sent and "L_" not in sent


async def test_no_candidates_means_one_complete_event_and_no_call() -> None:
    provider = ScriptedProvider()
    bus = EventBus()
    p = make_pipeline(provider, bus=bus)
    q = await bus.open_queue([Topics.COLLAB_WRAP])
    await _session(p, echo=False)
    await p.finish_wrap()
    events = await _events(q)
    assert len(events) == 1 and events[0]["complete"] is True
    assert provider.calls == []


async def test_short_session_publishes_nothing() -> None:
    bus = EventBus()
    p = make_pipeline(ScriptedProvider(), bus=bus)
    q = await bus.open_queue([Topics.COLLAB_WRAP])
    await p.ingest(payload("u1", "Sam", W50, 0))
    await p.ingest(payload("u2", "Jo", W50, 30))
    await p.finish_wrap()
    assert await _events(q) == []
    assert p.wrap_payload is None


async def test_capture_stop_on_the_bus_triggers_the_wrap_and_start_resets() -> None:
    bus = EventBus()
    p = make_pipeline(ScriptedProvider(), bus=bus)
    await p.open()
    q = await bus.open_queue([Topics.COLLAB_WRAP])
    await bus.publish(Topics.CAPTURE_STATE, {"state": "listening"})
    await _settle()
    await _session(p, echo=False)
    await bus.publish(Topics.COLLAB_PLAY, {"id": "p1", "source": "wikipedia", "anchor_utterance_id": "u1"})
    await bus.publish(Topics.CAPTURE_STATE, {"state": "stopped", "device_name": ""})
    await _settle()
    events = await _events(q)
    assert len(events) == 1
    # A second "stopped" (no listening in between) doesn't publish again.
    await bus.publish(Topics.CAPTURE_STATE, {"state": "stopped"})
    await _settle()
    assert await _events(q) == []
    await p.start()
    assert p.wrap_payload is None and p.wrap.finalize() is None
    await p.close()


# ── Picker ────────────────────────────────────────────────────────────────


CANDS = [
    {"key": "a", "utterance_id": "u1", "quote": "first", "ts": "", "echoes": 5},
    {"key": "b", "utterance_id": "u2", "quote": "second", "ts": "", "echoes": 4},
]


@pytest.mark.parametrize("reply", [None, {"index": 7}, {"index": True}, {"nope": 1}])
async def test_bad_model_reply_falls_back_to_the_top_echo(reply: Any) -> None:
    p = make_pipeline(ScriptedProvider(replies=[reply]))
    assert await p._wrap_picker.pick(CANDS) == CANDS[0]


async def test_slow_model_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wrap, "PICK_TIMEOUT_S", 0.01)
    p = make_pipeline(ScriptedProvider(replies=[{"index": 1}], delay=0.5))
    assert await p._wrap_picker.pick(CANDS) == CANDS[0]


async def test_cloud_without_consent_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = ScriptedProvider(replies=[{"index": 1}])
    p = make_pipeline(provider)

    def refuse(lane: str) -> Any:
        raise SettingsError("consent")

    monkeypatch.setattr(p.settings, "resolve", refuse)
    assert await p._wrap_picker.pick(CANDS) == CANDS[0]
    assert provider.calls == []


async def test_pick_is_recorded_in_the_ledger() -> None:
    p = make_pipeline(ScriptedProvider(replies=[{"index": 1}]))
    assert await p._wrap_picker.pick(CANDS) == CANDS[1]
    snap = p.ledger.snapshot()
    assert snap["totals"]["calls"] == 1
    assert snap["recent"][-1]["action"] == "wrap"


# ── Route ─────────────────────────────────────────────────────────────────


async def test_route_returns_latest_wrap_or_empty() -> None:
    cfg = make_config()
    bus = EventBus()
    p = make_pipeline(ScriptedProvider(), bus=bus, config=cfg)
    ctx = Context(config=cfg, bus=bus)
    ctx.collab_pipeline = p
    app = FastAPI()
    app.include_router(build_api_router(ctx), prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.get("/api/collab/wrap")).json() == {}
        await _session(p, echo=False)
        await p.finish_wrap()
        body = (await c.get("/api/collab/wrap")).json()
        assert body["complete"] is True and body["highlights"]


# ── Live prizes ──────────────────────────────────────────────────────────


async def _prize_events(p: CollabPipeline, bus: EventBus, lines: list[tuple[str, str, float]]) -> list[dict[str, Any]]:
    q = await bus.open_queue([Topics.COLLAB_PRIZES])
    for i, (who, text, at) in enumerate(lines):
        await p.ingest(payload(f"u{i + 1}", who, text, at))
    return await _events(q)


async def test_prize_is_published_when_won_and_when_it_changes_hands() -> None:
    bus = EventBus()
    p = make_pipeline(ScriptedProvider(), bus=bus)
    lines = [("Sam", W50, i * 10) for i in range(10)]  # Sam reaches 500 words on line 10
    lines += [("Jo", W50, 100 + i * 10) for i in range(11)]  # Jo reaches 550 on line 21
    events = await _prize_events(p, bus, lines)
    won = [e for e in events if e["changed"]]
    assert [e["changed"] for e in won] == [["most_words"], ["most_words"]]
    assert won[0]["utterance_id"] == "u10"
    assert won[0]["prizes"][0]["key"] == "L_Sam" and won[0]["prizes"][0]["value"] == 500
    assert won[1]["utterance_id"] == "u21" and won[1]["prizes"][0]["display_name"] == "Jo"
    assert p.prizes_payload == events[-1]


async def test_quiet_refresh_keeps_counts_current_without_confetti() -> None:
    bus = EventBus()
    p = make_pipeline(ScriptedProvider(), bus=bus)
    lines = [("Sam", W50, i * 10) for i in range(10 + 15)]
    events = await _prize_events(p, bus, lines)
    assert len(events) == 2
    assert events[1]["changed"] == [] and events[1]["prizes"][0]["value"] == 1250


async def test_no_prizes_below_thresholds_and_no_last_word() -> None:
    bus = EventBus()
    p = make_pipeline(ScriptedProvider(), bus=bus)
    events = await _prize_events(p, bus, [("Sam", "hi there", 0), ("Jo", "hello", 5)])
    assert events == []
    assert all(x["kind"] != "last_word" for x in p.wrap.live())


async def test_start_clears_prizes_and_route_serves_them() -> None:
    cfg = make_config()
    bus = EventBus()
    p = make_pipeline(ScriptedProvider(), bus=bus, config=cfg)
    ctx = Context(config=cfg, bus=bus)
    ctx.collab_pipeline = p
    app = FastAPI()
    app.include_router(build_api_router(ctx), prefix="/api")
    await _prize_events(p, bus, [("Sam", W50, i * 10) for i in range(10)])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        body = (await c.get("/api/collab/prizes")).json()
        assert body["prizes"][0]["kind"] == "most_words"
        await p.start()
        assert (await c.get("/api/collab/prizes")).json()["prizes"] == []
    await p.close()


async def test_a_tie_does_not_steal_a_prize() -> None:
    bus = EventBus()
    p = make_pipeline(ScriptedProvider(), bus=bus)
    lines = [("Sam", W50, 0)]  # Sam appears first, so plain ties would favour Sam
    lines += [("Jo", W50, 10 + i * 10) for i in range(10)]  # Jo takes it at 500
    lines += [("Sam", W50, 110 + i * 10) for i in range(9)]  # Sam ties at 500: stays with Jo
    lines += [("Sam", W50, 200)]  # Sam passes: moves
    events = await _prize_events(p, bus, lines)
    moves = [(e["utterance_id"], e["prizes"][0]["key"]) for e in events if e["changed"]]
    assert moves == [("u11", "L_Jo"), ("u21", "L_Sam")]
