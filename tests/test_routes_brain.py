"""REST contract shapes for the sidekick brain (docs/sidekick-contract.md)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from brain_fakes import FakeSource, ScriptedProvider, make_config, make_pipeline, utt
from fastapi import FastAPI

from sophist.collab.providers import CONSENT_REQUIRED_DETAIL, OpenAICompatProvider
from sophist.config import ProvidersConfig, RecordingConfig
from sophist.context import Context
from sophist.event_bus import EventBus, Topics
from sophist.recording import SessionRecorder
from sophist.server.routes_api import build_api_router


async def _app(tmp_path: Path, *, recording: bool = True, provider: ScriptedProvider | None = None) -> tuple[httpx.AsyncClient, Context]:
    cfg = make_config()
    cfg.recording = RecordingConfig(dir=str(tmp_path / "sessions"), enabled=recording)
    bus = EventBus()
    openai = OpenAICompatProvider("openai", ProvidersConfig().openai, {}, env={"OPENAI_API_KEY": "sk-test"})
    pipeline = make_pipeline(
        provider or ScriptedProvider(),
        bus=bus,
        config=cfg,
        extra_providers={"openai": openai},
        sources={"wikipedia": FakeSource("wikipedia")},
    )
    ctx = Context(config=cfg, bus=bus)
    ctx.collab_pipeline = pipeline
    ctx.recorder = SessionRecorder(bus, cfg)
    await ctx.recorder.open()
    await pipeline.open()
    app = FastAPI()
    app.include_router(build_api_router(ctx), prefix="/api")
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return client, ctx


async def _settle() -> None:
    import asyncio

    for _ in range(5):
        await asyncio.sleep(0)


@pytest.fixture
async def api(tmp_path: Path) -> Any:
    client, ctx = await _app(tmp_path)
    try:
        yield client, ctx
    finally:
        await client.aclose()
        await ctx.collab_pipeline.close()
        await ctx.recorder.close()  # type: ignore[union-attr]


async def test_brain_settings_shape_and_consent_400(api: Any) -> None:
    client, _ = api
    r = await client.get("/api/brain/settings")
    assert r.status_code == 200
    body = r.json()
    assert body["fast"] == {"provider": "ollama", "model": "fast-model"}
    assert body["deep"] == {"provider": "ollama", "model": "deep-model"}
    assert body["cloud_transcript_consent"] is False
    by_id = {p["id"]: p for p in body["providers"]}
    assert set(by_id["openai"]) == {"id", "label", "cloud", "available", "reason", "models"}
    assert by_id["openai"]["available"] is True and by_id["openai"]["cloud"] is True

    r = await client.put("/api/brain/settings", json={"fast": {"provider": "openai", "model": "gpt-5.4-mini"}})
    assert r.status_code == 400
    assert r.json() == {"detail": CONSENT_REQUIRED_DETAIL}

    r = await client.put(
        "/api/brain/settings",
        json={"cloud_transcript_consent": True, "deep": {"provider": "openai", "model": "gpt-5.4-mini"}},
    )
    assert r.status_code == 200
    assert r.json()["deep"] == {"provider": "openai", "model": "gpt-5.4-mini"}
    assert r.json()["cloud_transcript_consent"] is True

    r = await client.put("/api/brain/settings", json={"fast": {"provider": "nope", "model": "x"}})
    assert r.status_code == 400 and "Unknown provider" in r.json()["detail"]


async def test_goal_get_put_partial_and_validation(api: Any) -> None:
    client, ctx = api
    q = await ctx.bus.open_queue([Topics.COLLAB_GOAL_CHANGED])
    r = await client.get("/api/collab/goal")
    assert r.json() == {"text": "", "mode_override": None, "chattiness": "normal", "tone_override": None}
    r = await client.put("/api/collab/goal", json={"mode_override": "debate", "text": "1:1 with my manager"})
    assert r.json() == {"text": "1:1 with my manager", "mode_override": "debate", "chattiness": "normal", "tone_override": None}
    r = await client.put("/api/collab/goal", json={"chattiness": "quiet"})
    assert r.json()["mode_override"] == "debate"  # omitted → unchanged
    r = await client.put("/api/collab/goal", json={"mode_override": None})
    assert r.json() == {"text": "1:1 with my manager", "mode_override": None, "chattiness": "quiet", "tone_override": None}
    assert (await client.put("/api/collab/goal", json={"chattiness": "loud"})).status_code == 400
    assert (await client.put("/api/collab/goal", json={"mode_override": "argue"})).status_code == 400
    assert q.qsize() == 3
    assert set(q.get_nowait().payload) == {"text", "mode_override", "chattiness", "tone_override"}
    # Tone pin: set, keep across an unrelated update, clear, reject garbage.
    assert (await client.put("/api/collab/goal", json={"tone_override": "dry"})).json()["tone_override"] == "dry"
    assert (await client.put("/api/collab/goal", json={"chattiness": "normal"})).json()["tone_override"] == "dry"
    assert (await client.put("/api/collab/goal", json={"tone_override": None})).json()["tone_override"] is None
    assert (await client.put("/api/collab/goal", json={"tone_override": "snarky"})).status_code == 400


async def test_state_topic_utterances_plays_and_ledger(api: Any) -> None:
    client, ctx = api
    assert (await client.get("/api/collab/topic")).json() == {}
    await ctx.bus.publish(Topics.CAPTURE_STATE, {"state": "listening", "device_name": "x"})
    await ctx.bus.publish(Topics.TRANSCRIPT_UTTERANCE, utt("u1", "Alice", "we tested rollback on staging"))
    await _settle()
    state = (await client.get("/api/state")).json()
    assert state["topic"] is None
    assert state["topics"] == []
    assert state["capture"]["state"] == "listening"
    assert state["collab"] == {"text": "", "mode_override": None, "chattiness": "normal", "tone_override": None}
    utts = (await client.get("/api/collab/utterances?limit=10")).json()["utterances"]
    assert [u["id"] for u in utts] == ["u1"] and utts[0]["is_user"] is False
    assert (await client.get("/api/collab/plays")).json() == {"plays": []}

    ledger = (await client.get("/api/brain/ledger")).json()
    assert set(ledger) == {"totals", "lanes", "recent"}
    assert ledger["totals"] == {"calls": 0, "cost_usd": 0.0}
    assert set(ledger["lanes"]["fast"]) == {"provider", "model", "calls", "p50_ms", "p95_ms", "cost_usd"}


async def test_act_202_then_play_and_feedback_file(tmp_path: Path) -> None:
    provider = ScriptedProvider(
        replies=[{"title": "Respond to Alice", "bullets": ["a", "b", "c"], "quote": "rollback"}]
    )
    client, ctx = await _app(tmp_path, provider=provider)
    try:
        await ctx.bus.publish(Topics.CAPTURE_STATE, {"state": "listening"})
        await ctx.bus.publish(Topics.TRANSCRIPT_UTTERANCE, utt("u1", "Alice", "we tested rollback on staging"))
        await _settle()
        r = await client.post("/api/brain/act", json={"action": "respond", "anchor_utterance_id": "u1", "text": None})
        assert r.status_code == 202
        request_id = r.json()["request_id"]
        await ctx.collab_pipeline.deep.wait_idle()
        plays = (await client.get("/api/collab/plays?limit=5")).json()["plays"]
        assert len(plays) == 1 and plays[0]["request_id"] == request_id and plays[0]["origin"] == "tap"
        ledger = (await client.get("/api/brain/ledger")).json()
        assert ledger["lanes"]["deep"]["calls"] == 1 and ledger["recent"][0]["action"] == "respond"

        r = await client.post("/api/collab/feedback", json={"play_id": plays[0]["id"], "vote": "up"})
        assert r.status_code == 204
        session = ctx.recorder.current_dir  # type: ignore[union-attr]
        assert session is not None
        (line,) = (session / "feedback.jsonl").read_text("utf-8").splitlines()
        record = json.loads(line)
        assert record["play_id"] == plays[0]["id"] and record["vote"] == "up"
        assert record["play"]["title"] == "Respond to Alice" and record["ts"]

        assert (await client.post("/api/collab/feedback", json={"play_id": "p1", "vote": "meh"})).status_code == 422
        assert (await client.post("/api/brain/act", json={"action": "dance"})).status_code == 422
        r = await client.post("/api/brain/act", json={"action": "lookup", "anchor_utterance_id": None, "text": None})
        assert r.status_code == 400
        assert (await client.post("/api/brain/act", json={"action": "followup", "text": "why?"})).status_code == 400
        assert (await client.post("/api/brain/act", json={"action": "catch_up"})).status_code == 202
        await ctx.collab_pipeline.deep.wait_idle()
        # respond with nothing tapped chimes in on the topic
        assert (await client.post("/api/brain/act", json={"action": "respond"})).status_code == 202
        await ctx.collab_pipeline.deep.wait_idle()
    finally:
        await client.aclose()
        await ctx.collab_pipeline.close()
        await ctx.recorder.close()  # type: ignore[union-attr]


async def test_feedback_is_noop_204_when_not_recording(tmp_path: Path) -> None:
    client, ctx = await _app(tmp_path, recording=False)
    try:
        r = await client.post("/api/collab/feedback", json={"play_id": "p9", "vote": "dismiss"})
        assert r.status_code == 204
        assert not (tmp_path / "sessions").exists()
    finally:
        await client.aclose()
        await ctx.collab_pipeline.close()
        await ctx.recorder.close()  # type: ignore[union-attr]


async def test_topics_history_route(api: Any) -> None:
    client, ctx = api
    assert (await client.get("/api/collab/topics")).json() == {"topics": []}
    state = ctx.collab_pipeline.state
    await state.publish_topic({"topic": "Atlas", "beat_break": False, "anchor_utterance_id": "u1", "ts": "t1"})
    await state.publish_topic({"topic": "Rollback", "beat_break": True, "anchor_utterance_id": "u4", "ts": "t2"})
    topics = (await client.get("/api/collab/topics")).json()["topics"]
    assert [t["topic"] for t in topics] == ["Atlas", "Rollback"]
    assert topics[1] == {"topic": "Rollback", "ts": "t2", "anchor_utterance_id": "u4", "beat_break": True}
    assert (await client.get("/api/state")).json()["topics"] == topics
