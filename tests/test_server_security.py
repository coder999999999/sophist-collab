"""The local-only guard (server/security.py): Host allowlist, token, Origin."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from sophist.config import Config
from sophist.context import Context
from sophist.event_bus import EventBus
from sophist.server import create_app
from sophist.server.security import TOKEN_HEADER, allowed_hosts_for


def _client(tmp_path: Path, **server: object) -> tuple[TestClient, str]:
    (tmp_path / "index.html").write_text("<html><head><title>x</title></head><body></body></html>", encoding="utf-8")
    cfg = Config()
    for k, v in server.items():
        setattr(cfg.server, k, v)
    app = create_app(Context(config=cfg, bus=EventBus()), static_dir=tmp_path)
    return TestClient(app, base_url="http://localhost:8765"), app.state.session_token


def test_index_carries_the_token(tmp_path: Path) -> None:
    client, token = _client(tmp_path)
    r = client.get("/")
    assert r.status_code == 200
    assert f'<meta name="sophist-token" content="{token}" />' in r.text
    assert r.headers["cache-control"] == "no-store"


def test_read_only_get_needs_no_token(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    assert client.get("/api/state").status_code == 200


def test_foreign_host_is_refused(tmp_path: Path) -> None:
    """DNS rebinding: the attacker's page still sends its own Host."""
    client, _ = _client(tmp_path)
    r = client.get("/api/state", headers={"host": "attacker.example:8765"})
    assert r.status_code == 400
    assert client.get("/", headers={"host": "attacker.example"}).status_code == 400
    assert client.get("/api/state", headers={"host": "127.0.0.1:8765"}).status_code == 200


def test_dot_localhost_names_are_loopback(tmp_path: Path) -> None:
    """Browsers pin *.localhost to loopback without asking DNS: no rebinding risk."""
    client, token = _client(tmp_path)
    for host in ("sophist.localhost:8765", "anything.localhost", "SOPHIST.LOCALHOST:8765"):
        assert client.get("/api/state", headers={"host": host}).status_code == 200
    for host in ("localhost.attacker.example", "evil-localhost:8765", "x.localhost.attacker.example"):
        assert client.get("/api/state", headers={"host": host}).status_code == 400
    named = {"host": "sophist.localhost:8765", "origin": "http://sophist.localhost:8765"}
    with client.websocket_connect(f"/ws/events?token={token}", headers=named):
        pass


def test_write_without_token_is_refused(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    r = client.post("/api/capture/stop")
    assert r.status_code == 403
    assert "token" in r.json()["detail"]


def test_write_with_token_reaches_the_route(tmp_path: Path) -> None:
    client, token = _client(tmp_path)
    r = client.put("/api/collab/goal", json={"text": "x"}, headers={TOKEN_HEADER: token})
    assert r.status_code != 403


def test_cross_origin_write_is_refused_even_with_token(tmp_path: Path) -> None:
    client, token = _client(tmp_path)
    r = client.post("/api/capture/stop", headers={TOKEN_HEADER: token, "origin": "https://attacker.example"})
    assert r.status_code == 403
    r = client.post("/api/capture/stop", headers={TOKEN_HEADER: token, "origin": "http://localhost:8765"})
    assert r.status_code != 403


def test_websocket_needs_token(tmp_path: Path) -> None:
    client, token = _client(tmp_path)
    local = {"host": "localhost:8765", "origin": "http://localhost:8765"}
    refused = [
        ("/ws/events", local),
        (f"/ws/events?token={token}", {**local, "origin": "https://attacker.example"}),
        (f"/ws/events?token={token}", {**local, "host": "attacker.example"}),
    ]
    for path, headers in refused:
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(path, headers=headers):
            pass
    with client.websocket_connect(f"/ws/events?token={token}", headers=local):
        pass


def test_wildcard_bind_allows_any_host(tmp_path: Path) -> None:
    assert allowed_hosts_for("0.0.0.0") is None
    assert allowed_hosts_for("192.168.1.5") == {"localhost", "127.0.0.1", "::1", "192.168.1.5"}
    client, _ = _client(tmp_path, host="0.0.0.0")
    assert client.get("/api/state", headers={"host": "192.168.1.5:8765"}).status_code == 200


def test_auth_token_gates_everything_until_cookie_set(tmp_path: Path) -> None:
    client, _ = _client(tmp_path, auth_token="s3cret")
    assert client.get("/api/state").status_code == 401
    assert client.get("/?auth=wrong", follow_redirects=False).status_code == 401
    r = client.get("/?auth=s3cret", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/"
    assert "sophist_auth=s3cret" in r.headers["set-cookie"]
    assert client.get("/api/state").status_code == 200  # cookie jar kept it
