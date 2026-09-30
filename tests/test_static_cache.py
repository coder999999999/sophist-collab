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


def test_index_loads_every_module_from_one_build() -> None:
    """An upgrade can't link a new module against a cached old one."""
    app = create_app(Context(config=make_config(), bus=EventBus()), STATIC_DIR)
    build = app.state.build_id
    with TestClient(app, base_url="http://localhost:8765") as client:
        html = client.get("/").text
        assert f'src="/v/{build}/js/app.js' in html
        assert f'href="/v/{build}/css/main.css' in html
        assert 'src="js/' not in html

        entry = client.get(f"/v/{build}/js/app.js")
        assert entry.status_code == 200
        assert "immutable" in entry.headers["cache-control"]
        # app.js imports "./api.js", which resolves under the same build.
        assert client.get(f"/v/{build}/js/api.js").text == client.get("/js/api.js").text


def test_build_id_changes_when_a_module_changes(tmp_path: Path) -> None:
    from sophist.server.app import build_id

    (tmp_path / "js").mkdir()
    (tmp_path / "js" / "api.js").write_text("export const a = 1;", encoding="utf-8")
    before = build_id(tmp_path)
    assert build_id(tmp_path) == before
    (tmp_path / "js" / "api.js").write_text("export const a = 1; export function apiFetch() {}", encoding="utf-8")
    assert build_id(tmp_path) != before
