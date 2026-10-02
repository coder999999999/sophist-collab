"""Settings → Lookups and Settings → Privacy: live changes, saved to settings.yaml."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from brain_fakes import FakeSource, ScriptedProvider, make_config, make_pipeline

from sophist.collab.lexicon import RoomLexicon
from sophist.collab.lookups import LookupSettings, LookupSettingsError
from sophist.collab.retrieval import LookupSource
from sophist.collab.triggers import LookupBudget
from sophist.config import CollabConfig, RecordingConfig
from sophist.context import Context
from sophist.event_bus import EventBus
from sophist.recording import SessionRecorder, sessions_summary
from sophist.server.routes_api import build_api_router
from sophist.user_settings import UserSettingsFile

# ── Lookups ────────────────────────────────────────────────────────────────


class FakeFast:
    def __init__(self) -> None:
        self.sources: list[str] | None = None

    def set_sources(self, sources: list[str]) -> None:
        self.sources = list(sources)


class WarmSource(FakeSource):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.warmed = False
        self.closed = False

    async def warm(self) -> None:
        self.warmed = True

    async def aclose(self) -> None:
        self.closed = True


def _build(name: str, cfg: CollabConfig) -> LookupSource | None:
    if name == "notes" and cfg.notes_path is None:
        return None
    return WarmSource(name)


def _lookups(tmp_path: Path, **cfg: Any) -> tuple[LookupSettings, dict[str, LookupSource], FakeFast, LookupBudget, RoomLexicon]:
    collab = CollabConfig(**cfg)
    sources: dict[str, LookupSource] = {n: WarmSource(n) for n in collab.sources if n != "notes" or collab.notes_path}
    fast = FakeFast()
    budget = LookupBudget(per_minute=collab.lookup_budget_per_minute)
    lexicon = RoomLexicon(collab.glossary)
    ls = LookupSettings(
        collab, sources, budget=budget, lexicon=lexicon, fast=fast,  # type: ignore[arg-type]
        persist=UserSettingsFile(tmp_path / "settings.yaml"), build=_build,
    )
    return ls, sources, fast, budget, lexicon


def _saved(tmp_path: Path) -> dict[str, Any]:
    path = tmp_path / "settings.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}


def test_snapshot_shape(tmp_path: Path) -> None:
    ls, *_ = _lookups(tmp_path)
    snap = ls.snapshot()
    by_id = {s["id"]: s for s in snap["sources"]}
    assert list(by_id) == ["notes", "wikipedia", "web"]
    assert by_id["notes"]["enabled"] is False and by_id["notes"]["available"] is False
    assert by_id["wikipedia"]["enabled"] is True and by_id["web"]["enabled"] is False
    assert snap["notes"] == {"path": None, "state": "off", "files": 0, "passages": 0, "error": None}
    assert snap["lookup_budget_per_minute"] == 6 and snap["glossary"] == []


async def test_turning_sources_on_and_off_applies_live_and_saves(tmp_path: Path) -> None:
    ls, sources, fast, *_ = _lookups(tmp_path)
    wiki = sources["wikipedia"]
    snap = await ls.update({"sources": ["web", "wikipedia"]})
    assert list(sources) == ["wikipedia", "web"] and sources["wikipedia"] is wiki
    assert fast.sources == ["wikipedia", "web"]
    assert {s["id"]: s["enabled"] for s in snap["sources"]}["web"] is True

    await ls.update({"sources": ["web"]})
    assert list(sources) == ["web"] and wiki.closed  # type: ignore[attr-defined]
    assert _saved(tmp_path) == {"collab": {"sources": ["web"]}}


async def test_notes_need_a_folder_and_picking_one_turns_them_on(tmp_path: Path) -> None:
    ls, sources, fast, *_ = _lookups(tmp_path, sources=["wikipedia"])
    with pytest.raises(LookupSettingsError, match="notes folder"):
        await ls.update({"sources": ["notes", "wikipedia"]})
    notes_dir = tmp_path / "notes"
    notes_dir.mkdir()

    snap = await ls.update({"notes_path": str(notes_dir)})
    assert list(sources) == ["notes", "wikipedia"] and fast.sources == ["notes", "wikipedia"]
    assert snap["notes"]["path"] == str(notes_dir)
    await ls._warm  # type: ignore[misc]
    assert sources["notes"].warmed  # type: ignore[attr-defined]

    old = sources["notes"]
    await ls.update({"notes_path": ""})
    assert "notes" not in sources and old.closed  # type: ignore[attr-defined]
    assert _saved(tmp_path) == {"collab": {"notes_path": None, "sources": ["wikipedia"]}}


async def test_bad_folders_are_rejected_with_a_fix(tmp_path: Path) -> None:
    ls, *_ = _lookups(tmp_path)
    with pytest.raises(LookupSettingsError, match="full folder path"):
        await ls.update({"notes_path": "notes"})
    with pytest.raises(LookupSettingsError, match="isn't a folder"):
        await ls.update({"notes_path": str(tmp_path / "missing")})
    with pytest.raises(LookupSettingsError, match="Unknown source"):
        await ls.update({"sources": ["bing"]})
    assert not (tmp_path / "settings.yaml").exists()


async def test_budget_and_glossary(tmp_path: Path) -> None:
    ls, _, _, budget, lexicon = _lookups(tmp_path, glossary=["Jev"])
    with pytest.raises(LookupSettingsError, match="1 to 60"):
        await ls.update({"lookup_budget_per_minute": 0})
    snap = await ls.update({"lookup_budget_per_minute": 3, "glossary": ["  Atlas  ", "atlas", "Sonnet 5", ""]})
    assert budget.per_minute == 3
    assert snap["glossary"] == ["Atlas", "Sonnet 5"]
    assert lexicon.terms()[:2] == ["Atlas", "Sonnet 5"]
    assert _saved(tmp_path) == {"collab": {"glossary": ["Atlas", "Sonnet 5"], "lookup_budget_per_minute": 3}}
    with pytest.raises(LookupSettingsError, match="characters"):
        await ls.update({"glossary": ["x" * 61]})


async def test_unchanged_update_writes_nothing(tmp_path: Path) -> None:
    ls, *_ = _lookups(tmp_path)
    await ls.update({"sources": ["notes", "wikipedia"], "lookup_budget_per_minute": 6, "glossary": []})
    assert not (tmp_path / "settings.yaml").exists()


# ── Routes ─────────────────────────────────────────────────────────────────


async def _app(tmp_path: Path, *, recording: bool = True) -> tuple[httpx.AsyncClient, Context]:
    cfg = make_config()
    cfg.recording = RecordingConfig(dir=str(tmp_path / "sessions"), enabled=recording)
    bus = EventBus()
    pipeline = make_pipeline(ScriptedProvider(), bus=bus, config=cfg, sources={"wikipedia": FakeSource("wikipedia")})
    pipeline.lookups._build = _build
    pipeline.persist = UserSettingsFile(tmp_path / "settings.yaml")
    ctx = Context(config=cfg, bus=bus)
    ctx.collab_pipeline = pipeline
    ctx.recorder = SessionRecorder(bus, cfg)
    await ctx.recorder.open()
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(build_api_router(ctx), prefix="/api")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test"), ctx


@pytest.fixture
async def api(tmp_path: Path) -> Any:
    client, ctx = await _app(tmp_path)
    try:
        yield client, ctx
    finally:
        await client.aclose()
        await ctx.collab_pipeline.close()
        await ctx.recorder.close()  # type: ignore[union-attr]


async def test_lookups_routes(api: Any) -> None:
    client, ctx = api
    body = (await client.get("/api/collab/lookups")).json()
    assert {s["id"] for s in body["sources"]} == {"notes", "wikipedia", "web"}
    r = await client.put("/api/collab/lookups", json={"sources": ["wikipedia", "web"]})
    assert r.status_code == 200 and "web" in ctx.collab_pipeline.deep.source_names
    r = await client.put("/api/collab/lookups", json={"lookup_budget_per_minute": 99})
    assert r.status_code == 400 and "1 to 60" in r.json()["detail"]


def _fake_sessions(root: Path, *names: str) -> None:
    for n in names:
        (root / n).mkdir(parents=True)
        (root / n / "transcript.jsonl").write_text('{"text": "hi"}\n', encoding="utf-8")


def _days_ago(days: int) -> str:
    """A session folder name inside the 30-day retention window, so
    starting a session doesn't prune it before the test looks."""
    return (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%dT%H-%M-%S")


async def test_privacy_snapshot_and_settings(api: Any, tmp_path: Path) -> None:
    client, ctx = api
    _fake_sessions(tmp_path / "sessions", "2026-09-01T10-00-00", "2026-09-20T09-30-00")
    body = (await client.get("/api/privacy")).json()
    assert body["recording_enabled"] is True and body["retention_days"] == 30
    assert body["dir"] == str((tmp_path / "sessions").resolve())
    assert body["sessions"]["count"] == 2 and body["sessions"]["bytes"] > 0
    assert body["sessions"]["oldest"].startswith("2026-09-01T10:00")
    assert body["recording_now"] is False

    r = await client.put("/api/privacy", json={"recording_enabled": False, "retention_days": 7})
    assert r.json()["recording_enabled"] is False and r.json()["retention_days"] == 7
    assert ctx.recorder._task is None and ctx.config.recording.enabled is False
    assert _saved(tmp_path) == {"recording": {"enabled": False, "retention_days": 7}}
    assert (await client.put("/api/privacy", json={"retention_days": -1})).status_code == 422

    r = await client.put("/api/privacy", json={"recording_enabled": True})
    assert ctx.recorder._task is not None


async def test_forget_keeps_the_session_being_written(api: Any, tmp_path: Path) -> None:
    client, ctx = api
    root = tmp_path / "sessions"
    _fake_sessions(root, _days_ago(3), _days_ago(2))
    current = ctx.recorder.start_session()
    r = (await client.post("/api/privacy/forget")).json()
    assert r["deleted"] == 2 and r["failed"] == 0 and r["kept_current"] is True
    assert r["sessions"]["count"] == 1 and current.exists()
    assert sessions_summary(root)["count"] == 1


async def test_open_folder_opens_explorer(api: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = api
    opened: list[Path] = []
    monkeypatch.setattr(os, "startfile", lambda p: opened.append(Path(p)))
    assert (await client.post("/api/privacy/open-folder")).status_code == 204
    assert opened == [(tmp_path / "sessions").resolve()]
