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


# ── Hugging Face token ─────────────────────────────────────────────────────


def test_config_value_ranks_between_saved_and_env(store: CredentialStore, monkeypatch: pytest.MonkeyPatch) -> None:
    name = _name()
    monkeypatch.setenv(name, "from-env-1234")
    assert resolve_key(name, store, config_value="from-config-5678") == ("from-config-5678", "config")
    store.write(name, "saved-key-9999")
    assert resolve_key(name, store, config_value="from-config-5678") == ("saved-key-9999", "saved")


def test_apply_hf_token_order_and_placeholder(store: CredentialStore, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from sophist.keys import HF_TOKEN, apply_hf_token

    monkeypatch.setenv(HF_TOKEN, "hf_from_env_0001")
    cfg = Config()
    cfg.diarization.hf_token = "hf_from_config_0002"
    assert apply_hf_token(cfg, store) == "config"
    assert cfg.diarization.hf_token == "hf_from_config_0002"

    store.write(HF_TOKEN, "hf_saved_0003")
    cfg = Config()
    cfg.diarization.hf_token = "hf_from_config_0002"
    assert apply_hf_token(cfg, store) == "saved"
    assert cfg.diarization.hf_token == "hf_saved_0003"
    assert os.environ[HF_TOKEN] == "hf_saved_0003"  # huggingface_hub downloads use it too

    store.delete(HF_TOKEN)
    monkeypatch.setenv(HF_TOKEN, "hf_from_env_0001")  # the call above set it, as startup does
    cfg = Config()
    cfg.diarization.hf_token = "YOUR_HUGGINGFACE_TOKEN"  # the old example placeholder
    assert apply_hf_token(cfg, store) == "env"
    assert cfg.diarization.hf_token == "hf_from_env_0001"


def test_hf_token_in_file_survives_startup_resolution(tmp_path: Any, store: CredentialStore) -> None:
    from sophist.config import load_config
    from sophist.keys import HF_TOKEN, apply_hf_token, hf_config_value

    path = tmp_path / "config.yaml"
    path.write_text('diarization:\n  hf_token: "hf_in_file_0004"\n', encoding="utf-8")
    cfg = load_config(path)
    store.write(HF_TOKEN, "hf_saved_0005")
    apply_hf_token(cfg, store)
    assert cfg.diarization.hf_token == "hf_saved_0005"
    assert hf_config_value(cfg) == "hf_in_file_0004"


async def test_keys_route_shows_hf_token_from_config(store: CredentialStore) -> None:
    client, ctx, _ = await _api(store, 200)
    ctx.config.diarization.hf_token = "hf_from_config_abcd"
    async with client:
        keys = {k["name"]: k for k in (await client.get("/api/keys")).json()["keys"]}
    hf = keys["HF_TOKEN"]
    assert hf["label"] == "Hugging Face" and hf["restart"] is True
    assert hf["source"] == "config" and hf["hint"] == "…abcd"
    assert all(k["restart"] is False for n, k in keys.items() if n != "HF_TOKEN")
    await ctx.collab_pipeline.close()


def test_cli_keys_set_checks_then_saves(store: CredentialStore, monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    import sophist.keys as keys_mod
    from sophist.cli import main

    async def ok(spec: KeySpec, value: str, client: Any) -> bool:
        return value.startswith("hf_good")

    monkeypatch.setattr(keys_mod, "DEFAULT_STORE", store)
    monkeypatch.setattr(keys_mod, "check_key", ok)
    runner = CliRunner()
    r = runner.invoke(main, ["keys", "set", "hf_token", "--config", "missing.yaml"], input="hf_bad_value\n")
    assert r.exit_code == 1 and "didn't accept" in r.output
    assert store.read("HF_TOKEN") == ""
    r = runner.invoke(main, ["keys", "set", "Hugging Face", "--config", "missing.yaml"], input="hf_good_value_1234\n")
    assert r.exit_code == 0, r.output
    assert "Sophist/HF_TOKEN" in r.output and "hf_good_value" not in r.output
    assert store.read("HF_TOKEN") == "hf_good_value_1234"
    r = runner.invoke(main, ["keys", "remove", "HF_TOKEN", "--config", "missing.yaml"])
    assert r.exit_code == 0 and store.read("HF_TOKEN") == ""
    r = runner.invoke(main, ["keys", "set", "PATH", "--config", "missing.yaml"], input="x\n")
    assert r.exit_code == 2
