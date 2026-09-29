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
