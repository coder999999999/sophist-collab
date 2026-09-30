"""API keys: Windows Credential Manager store, lookup order, checks, routes.

Every test uses a throwaway credential prefix and made-up key names, so the
user's real saved keys and environment are never read or touched.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from brain_fakes import ScriptedProvider, make_config, make_pipeline
from fastapi import FastAPI

from sophist.config import Config
from sophist.context import Context
from sophist.event_bus import EventBus, Topics
from sophist.keys import CredentialStore, KeySpec, check_key, key_specs, masked, resolve_key
from sophist.server.routes_api import build_api_router


@pytest.fixture
def store() -> Iterator[CredentialStore]:
    s = CredentialStore(prefix=f"SophistTest-{uuid.uuid4().hex[:8]}/")
    names: list[str] = []
    orig_write = s.write

    def tracking_write(name: str, value: str) -> None:
        names.append(name)
        orig_write(name, value)

    s.write = tracking_write  # type: ignore[method-assign]
    yield s
    for n in names:
        s.delete(n)


def _name() -> str:
    return f"SOPHIST_TEST_KEY_{uuid.uuid4().hex[:8].upper()}"


# ── Credential Manager ─────────────────────────────────────────────────────


def test_store_round_trip_and_delete(store: CredentialStore) -> None:
    name = _name()
    assert store.read(name) == ""
    store.write(name, "sk-or-v1-abcdef123456")
    assert store.read(name) == "sk-or-v1-abcdef123456"
    store.write(name, "sk-replaced-9999")
    assert store.read(name) == "sk-replaced-9999"
    assert store.delete(name) is True
    assert store.read(name) == ""
    assert store.delete(name) is False


def test_saved_key_wins_over_environment(store: CredentialStore, monkeypatch: pytest.MonkeyPatch) -> None:
    name = _name()
    assert resolve_key(name, store) == ("", None)
    monkeypatch.setenv(name, "from-env-1234")
    assert resolve_key(name, store) == ("from-env-1234", "env")
    store.write(name, "saved-key-5678")
    assert resolve_key(name, store) == ("saved-key-5678", "saved")
    store.delete(name)
    assert resolve_key(name, store) == ("from-env-1234", "env")


def test_masked_never_shows_a_short_key() -> None:
    assert masked("sk-or-v1-abcdef123456") == "…3456"
    assert masked("short") == "…"


# ── Key checks ─────────────────────────────────────────────────────────────


def _client(status: int | None) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if status is None:
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(status, json={})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    ("status", "method", "rejected", "expected"),
    [
        (200, "GET", (401, 403), True),
        (401, "GET", (401, 403), False),
        (403, "GET", (401, 403), False),
        (500, "GET", (401, 403), None),
        (404, "GET", (401, 403), None),
        (None, "GET", (401, 403), None),
        (422, "GET", (401, 403, 422), False),  # Brave: bad token
        (400, "POST", (401, 403), True),  # TypeSafe: empty body, good key
        (401, "POST", (401, 403), False),
    ],
)
async def test_check_key(status: int | None, method: str, rejected: tuple[int, ...], expected: bool | None) -> None:
    spec = KeySpec(name="X", label="X", used_for="", url="", check_url="https://example.test/key",
                   check_method=method, rejected=rejected)  # type: ignore[arg-type]
    async with _client(status) as client:
        assert await check_key(spec, "k", client) is expected


async def test_check_sends_the_key_in_the_right_header() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.headers)
        return httpx.Response(200, json={})

    brave = next(s for s in key_specs(Config()) if s.label == "Brave Search")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await check_key(brave, "brave-key", client) is True
    assert seen["x-subscription-token"] == "brave-key"
    assert "authorization" not in seen


# ── Routes ─────────────────────────────────────────────────────────────────


async def _api(store: CredentialStore, status: int) -> tuple[httpx.AsyncClient, Context, str]:
    cfg = make_config()
    name = _name()
    cfg.brain.providers.openrouter.api_key_env = name
    bus = EventBus()
    ctx = Context(config=cfg, bus=bus)
    ctx.collab_pipeline = make_pipeline(ScriptedProvider(), bus=bus, config=cfg)
    app = FastAPI()
    app.include_router(build_api_router(ctx, key_store=store, key_client=_client(status)), prefix="/api")
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return client, ctx, name


async def test_keys_list_save_and_remove(store: CredentialStore) -> None:
    client, ctx, name = await _api(store, 200)
    q = await ctx.bus.open_queue([Topics.BRAIN_SETTINGS_CHANGED])
    async with client:
        body = (await client.get("/api/keys")).json()
        entry = next(k for k in body["keys"] if k["name"] == name)
        assert entry["label"] == "OpenRouter" and entry["source"] is None and entry["hint"] is None
        assert entry["url"].startswith("https://")

        r = await client.put(f"/api/keys/{name}", json={"value": "  sk-or-v1-secret-abcd  "})
        assert r.status_code == 200
        saved: dict[str, Any] = r.json()
        assert saved["source"] == "saved" and saved["hint"] == "…abcd" and saved["verified"] is True
        assert "sk-or-v1-secret" not in r.text
        assert store.read(name) == "sk-or-v1-secret-abcd"
        assert q.get_nowait().topic == Topics.BRAIN_SETTINGS_CHANGED

        r = await client.delete(f"/api/keys/{name}")
        assert r.json()["source"] is None
        assert store.read(name) == ""
    await ctx.collab_pipeline.close()


async def test_rejected_key_is_not_saved(store: CredentialStore) -> None:
    client, ctx, name = await _api(store, 401)
    async with client:
        r = await client.put(f"/api/keys/{name}", json={"value": "sk-wrong-0000"})
        assert r.status_code == 400
        assert "OpenRouter didn't accept this key" in r.json()["detail"]
        assert store.read(name) == ""
    await ctx.collab_pipeline.close()


async def test_unchecked_key_is_saved_and_says_so(store: CredentialStore) -> None:
    client, ctx, name = await _api(store, 503)
    async with client:
        r = await client.put(f"/api/keys/{name}", json={"value": "sk-maybe-1111"})
        assert r.status_code == 200 and r.json()["verified"] is None
    await ctx.collab_pipeline.close()


async def test_bad_input_and_unknown_names(store: CredentialStore) -> None:
    client, ctx, name = await _api(store, 200)
    async with client:
        assert (await client.put(f"/api/keys/{name}", json={"value": "   "})).status_code == 400
        assert (await client.put(f"/api/keys/{name}", json={"value": "two words"})).status_code == 400
        assert (await client.put("/api/keys/PATH", json={"value": "x"})).status_code == 404
        assert (await client.delete("/api/keys/PATH")).status_code == 404
    await ctx.collab_pipeline.close()
