"""Settings → Advanced → All settings: the registry, validation, routes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from brain_fakes import ScriptedProvider, make_pipeline
from fastapi import FastAPI

from sophist.config import Config, load_config
from sophist.context import Context
from sophist.event_bus import EventBus
from sophist.server.routes_api import build_api_router
from sophist.settings_schema import (
    GROUPS,
    SETTINGS,
    SettingsSchemaError,
    describe,
    validate_changes,
)
from sophist.user_settings import UserSettingsFile


def _fields() -> dict[str, dict[str, Any]]:
    out = describe(Config(), saved=set(), pending={})
    return {f["path"]: f for g in out["groups"] for f in g["fields"]}


def test_every_entry_maps_to_a_real_config_field() -> None:
    fields = _fields()
    assert set(fields) == {s.path for s in SETTINGS}
    assert {s.group for s in SETTINGS} <= {g for g, _ in GROUPS}
    for f in fields.values():
        assert f["type"] in {"bool", "int", "float", "str", "choice"}
        assert f["value"] == f["default"]  # Config() is all defaults


def test_types_ranges_and_choices_come_from_the_models() -> None:
    f = _fields()
    assert (f["brain.fast.min_new_words"]["type"], f["brain.fast.min_new_words"]["min"], f["brain.fast.min_new_words"]["max"]) == ("int", 1, 500)
    assert f["transcription.backend"]["choices"] == ["parakeet", "faster_whisper"]
    assert f["diarization.max_speakers"]["nullable"] is True
    assert f["server.auto_open_browser"]["type"] == "bool"


def test_validation_coerces_and_explains() -> None:
    assert validate_changes(Config(), {"brain.fast.min_new_words": "30"}) == {"brain.fast.min_new_words": 30}
    assert validate_changes(Config(), {"diarization.max_speakers": None}) == {"diarization.max_speakers": None}
    with pytest.raises(SettingsSchemaError, match="New words per round must be at least 1"):
        validate_changes(Config(), {"brain.fast.min_new_words": 0})
    with pytest.raises(SettingsSchemaError, match="must be a whole number"):
        validate_changes(Config(), {"brain.fast.buffer_lines": "lots"})
    with pytest.raises(SettingsSchemaError, match="must be one of"):
        validate_changes(Config(), {"logging.level": "LOUD"})
    with pytest.raises(SettingsSchemaError, match="can't be changed"):
        validate_changes(Config(), {"diarization.hf_token": "x"})


async def test_remove_prunes_empty_parents(tmp_path: Path) -> None:
    f = UserSettingsFile(tmp_path / "settings.yaml")
    await f.save({"brain": {"fast": {"min_new_words": 30}}, "collab": {"goal": "x"}})
    await f.remove(["brain.fast.min_new_words", "not.there"])
    assert yaml.safe_load(f.path.read_text(encoding="utf-8")) == {"collab": {"goal": "x"}}
    assert f.saved_paths() == {"collab.goal"}


# ── Routes ─────────────────────────────────────────────────────────────────


@pytest.fixture
async def api(tmp_path: Path) -> Any:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("brain:\n  fast:\n    min_new_words: 40\n", encoding="utf-8")
    cfg = load_config(cfg_path)
    bus = EventBus()
    pipeline = make_pipeline(ScriptedProvider(), bus=bus, config=cfg)
    ctx = Context(config=cfg, bus=bus)
    ctx.collab_pipeline = pipeline
    app = FastAPI()
    app.include_router(build_api_router(ctx), prefix="/api")
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    try:
        yield client, ctx, tmp_path / "settings.yaml"
    finally:
        await client.aclose()
        await pipeline.close()


def _field(body: dict[str, Any], path: str) -> dict[str, Any]:
    return next(f for g in body["groups"] for f in g["fields"] if f["path"] == path)


async def test_live_setting_applies_now_and_saves(api: Any) -> None:
    client, ctx, saved = api
    body = (await client.get("/api/settings/schema")).json()
    assert _field(body, "brain.fast.min_new_words")["value"] == 40
    assert body["saved_to"] == str(saved)

    body = (await client.patch("/api/settings", json={"set": {"brain.fast.min_new_words": 12}})).json()
    f = _field(body, "brain.fast.min_new_words")
    assert f["value"] == 12 and f["saved"] is True and f["restart_pending"] is False
    assert ctx.collab_pipeline.fast._cfg.min_new_words == 12  # the running fast lane sees it
    assert yaml.safe_load(saved.read_text(encoding="utf-8")) == {"brain": {"fast": {"min_new_words": 12}}}

    body = (await client.patch("/api/settings", json={"reset": ["brain.fast.min_new_words"]})).json()
    f = _field(body, "brain.fast.min_new_words")
    assert f["value"] == 40 and f["saved"] is False  # back to config.yaml, not the default
    assert ctx.config.brain.fast.min_new_words == 40


async def test_restart_setting_waits_for_the_next_start(api: Any) -> None:
    client, ctx, saved = api
    body = (await client.patch("/api/settings", json={"set": {"transcription.partials": True}})).json()
    f = _field(body, "transcription.partials")
    assert f["value"] is True and f["restart_pending"] is True
    assert body["restart_pending"] == ["transcription.partials"]
    assert ctx.config.transcription.partials is False  # running pipeline untouched
    assert load_config(ctx.config.config_path).transcription.partials is True  # next start

    body = (await client.patch("/api/settings", json={"set": {"transcription.partials": False}})).json()
    assert body["restart_pending"] == []

    await client.patch("/api/settings", json={"set": {"diarization.max_speakers": None}})
    body = (await client.patch("/api/settings", json={"reset": ["diarization.max_speakers"]})).json()
    assert body["restart_pending"] == [] and _field(body, "diarization.max_speakers")["value"] == 6


async def test_bad_changes_are_rejected_whole(api: Any) -> None:
    client, ctx, saved = api
    r = await client.patch("/api/settings", json={"set": {"brain.fast.min_new_words": 20, "brain.fast.temperature": 5}})
    assert r.status_code == 400 and "Fast lane temperature must be at most 2" in r.json()["detail"]
    assert ctx.config.brain.fast.min_new_words == 40 and not saved.exists()
    r = await client.patch("/api/settings", json={"reset": ["server.port"]})
    assert r.status_code == 400


def test_demo_fixture_matches_the_real_schema() -> None:
    """web/static/fixtures/demo-session.json embeds describe(Config()) for
    ?demo=1. Regenerate it when SETTINGS or a default changes."""
    import json

    fixture = Path(__file__).resolve().parents[1] / "web" / "static" / "fixtures" / "demo-session.json"
    embedded = json.loads(fixture.read_text(encoding="utf-8"))["settings_schema"]
    embedded.pop("saved_to", None)
    assert embedded == json.loads(json.dumps(describe(Config(), saved=set(), pending={})))
