"""Static UI assets must be revalidated so upgrades never serve stale modules."""

from __future__ import annotations

from pathlib import Path

from brain_fakes import make_config
from fastapi.testclient import TestClient

from sophist.context import Context
from sophist.event_bus import EventBus
from sophist.server.app import create_app

STATIC_DIR = Path(__file__).resolve().parents[1] / "web" / "static"


def test_static_assets_send_no_cache() -> None:
    app = create_app(Context(config=make_config(), bus=EventBus()), STATIC_DIR)
    with TestClient(app, base_url="http://localhost:8765") as client:
        first = client.get("/js/app.js")
        assert first.status_code == 200
        assert first.headers["cache-control"] == "no-cache"
        assert "etag" in first.headers

        revalidated = client.get("/js/app.js", headers={"If-None-Match": first.headers["etag"]})
        assert revalidated.status_code == 304
        assert revalidated.headers["cache-control"] == "no-cache"
