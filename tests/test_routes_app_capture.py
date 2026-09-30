"""/api/capture/apps and the app field on /api/capture/start."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI

from sophist.capture.app_capture import AppCaptureError, AppList, AudioApp
from sophist.config import Config
from sophist.context import Context
from sophist.event_bus import EventBus
from sophist.server.routes_api import build_api_router


def _client(ctx: Context) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(build_api_router(ctx), prefix="/api")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_apps_listed() -> None:
    ctx = Context(config=Config(), bus=EventBus())
    ctx.capture_app = SimpleNamespace(list_apps=AsyncMock(return_value=AppList(True, [  # type: ignore[assignment]
        AudioApp(pid=7, exe="Discord.exe", active=True),
    ])))
    async with _client(ctx) as c:
        r = await c.get("/api/capture/apps")
    assert r.json() == {"supported": True, "reason": None, "apps": [
        {"exe": "Discord.exe", "name": "Discord", "pid": 7, "active": True},
    ]}


async def test_apps_unsupported_has_reason() -> None:
    ctx = Context(config=Config(), bus=EventBus())
    ctx.capture_app = SimpleNamespace(list_apps=AsyncMock(return_value=AppList(False, [])))  # type: ignore[assignment]
    async with _client(ctx) as c:
        body = (await c.get("/api/capture/apps")).json()
    assert body["supported"] is False
    assert "Windows 11" in body["reason"]


async def test_apps_without_helper() -> None:
    ctx = Context(config=Config(), bus=EventBus())
    async with _client(ctx) as c:
        body = (await c.get("/api/capture/apps")).json()
    assert body == {"supported": False, "reason": "sophist-capture.exe is missing.", "apps": []}


async def test_apps_helper_error_is_not_a_500() -> None:
    ctx = Context(config=Config(), bus=EventBus())
    ctx.capture_app = SimpleNamespace(list_apps=AsyncMock(side_effect=AppCaptureError("boom")))  # type: ignore[assignment]
    async with _client(ctx) as c:
        r = await c.get("/api/capture/apps")
    assert r.status_code == 200
    assert r.json()["reason"] == "boom"


async def test_start_passes_app_and_reports_not_running() -> None:
    ctx = Context(config=Config(), bus=EventBus())
    ctx.orchestrator = SimpleNamespace(start=AsyncMock())  # type: ignore[assignment]
    async with _client(ctx) as c:
        r = await c.post("/api/capture/start", json={"app": "Discord.exe", "mic_device_index": 2})
        assert r.status_code == 200
        ctx.orchestrator.start.assert_awaited_once_with(
            loopback_device_index=None, mic_device_index=2, app="Discord.exe"
        )
        ctx.orchestrator.start = AsyncMock(side_effect=AppCaptureError("Discord isn't running."))  # type: ignore[union-attr]
        r = await c.post("/api/capture/start", json={"app": "Discord.exe"})
    assert r.status_code == 400
    assert r.json()["detail"] == "Discord isn't running."
