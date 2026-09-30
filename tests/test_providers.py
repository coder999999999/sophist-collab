"""Provider backends + settings + ledger, against httpx.MockTransport."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from sophist.collab.ledger import BrainLedger
from sophist.collab.providers import (
    CONSENT_REQUIRED_DETAIL,
    BrainSettings,
    OllamaProvider,
    OpenAICompatProvider,
    SettingsError,
    build_providers,
    cost_for,
    parse_json_object,
)
from sophist.config import BrainConfig, ModelPrice, OllamaProviderConfig, ProvidersConfig
from sophist.event_bus import EventBus, Topics

SCHEMA = {
    "type": "object",
    "properties": {"topic": {"type": "string"}},
    "required": ["topic"],
    "additionalProperties": False,
}


def _client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def _call(provider: Any, model: str = "m") -> Any:
    return await provider.complete_json(
        model=model,
        system="sys",
        user="usr",
        schema=SCHEMA,
        schema_name="fast_round",
        max_tokens=100,
        temperature=0.2,
    )


# ── Ollama ──────────────────────────────────────────────────────────────────


async def test_ollama_parses_json_and_usage_and_sends_schema() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "message": {"content": '{"topic": "rollback plan"}'},
                "prompt_eval_count": 1480,
                "eval_count": 42,
                "done_reason": "stop",
            },
        )

    provider = OllamaProvider(OllamaProviderConfig(), client=_client(handler))
    result = await _call(provider, "qwen2.5:3b-instruct")
    assert result.ok
    assert result.data == {"topic": "rollback plan"}
    assert result.usage.input_tokens == 1480
    assert result.usage.output_tokens == 42
    assert result.usage.cost_usd == 0.0
    assert result.usage.provider == "ollama"
    assert seen["url"] == "http://127.0.0.1:11434/api/chat"
    assert seen["body"]["format"] == SCHEMA
    assert seen["body"]["options"]["num_predict"] == 100
    assert seen["body"]["stream"] is False


async def test_ollama_bad_json_is_not_ok() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"content": "{not json"}, "eval_count": 3})

    result = await _call(OllamaProvider(OllamaProviderConfig(), client=_client(handler)))
    assert not result.ok
    assert result.usage.ok is False
    assert "not a JSON object" in (result.usage.error or "")


async def test_ollama_unreachable_and_missing_model_errors_are_actionable() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    result = await _call(OllamaProvider(OllamaProviderConfig(), client=_client(down)))
    assert not result.ok and "Start Ollama" in (result.usage.error or "")

    def missing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "model 'x' not found"})

    result = await _call(OllamaProvider(OllamaProviderConfig(), client=_client(missing)), "x")
    assert not result.ok and "ollama pull x" in (result.usage.error or "")


async def test_ollama_list_models() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/tags"
        return httpx.Response(200, json={"models": [{"name": "b"}, {"name": "a"}]})

    assert await OllamaProvider(OllamaProviderConfig(), client=_client(handler)).list_models() == ["a", "b"]


# ── OpenAI-compatible ───────────────────────────────────────────────────────


def _openai_ok(content: str, usage: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"role": "assistant", "content": content}}], "usage": usage},
    )


def _compat(pid: str, handler: Any, prices: dict[str, ModelPrice] | None = None) -> OpenAICompatProvider:
    presets = ProvidersConfig()
    return OpenAICompatProvider(
        pid,
        getattr(presets, pid),
        prices if prices is not None else {"gpt-5.4-mini": ModelPrice(input=0.75, output=4.5, cache_read=0.075)},
        client=_client(handler),
        env={"OPENAI_API_KEY": "sk-test", "OPENROUTER_API_KEY": "or-test"},
    )


async def test_openai_json_schema_usage_and_cost_math() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"headers": dict(request.headers), "body": json.loads(request.content), "url": str(request.url)})
        return _openai_ok(
            '{"topic": "pricing"}',
            {
                "prompt_tokens": 1_000_000,
                "completion_tokens": 100_000,
                "prompt_tokens_details": {"cached_tokens": 200_000},
            },
        )

    result = await _call(_compat("openai", handler), "gpt-5.4-mini")
    assert result.ok and result.data == {"topic": "pricing"}
    body = seen[0]["body"]
    assert seen[0]["url"] == "https://api.openai.com/v1/chat/completions"
    assert seen[0]["headers"]["authorization"] == "Bearer sk-test"
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"] == {"name": "fast_round", "schema": SCHEMA, "strict": True}
    assert body["max_completion_tokens"] == 100
    u = result.usage
    assert (u.input_tokens, u.output_tokens, u.cache_read_tokens) == (1_000_000, 100_000, 200_000)
    # 800k uncached * 0.75 + 200k cached * 0.075 + 100k out * 4.5, per 1M.
    assert u.cost_usd == pytest.approx(0.6 + 0.015 + 0.45)


async def test_json_schema_400_falls_back_to_json_object_and_remembers() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if body["response_format"]["type"] == "json_schema":
            return httpx.Response(
                400,
                json={"error": {"message": "This model does not support response_format json_schema."}},
            )
        return _openai_ok('```json\n{"topic": "fallback"}\n```', {"prompt_tokens": 10, "completion_tokens": 5})

    provider = _compat("openrouter", handler)
    result = await _call(provider, "some/model")
    assert result.ok and result.data == {"topic": "fallback"}
    assert [b["response_format"]["type"] for b in bodies] == ["json_schema", "json_object"]
    # Schema is pasted into the system prompt in json_object mode.
    assert '"topic"' in bodies[1]["messages"][0]["content"]
    await _call(provider, "some/model")
    assert bodies[-1]["response_format"]["type"] == "json_object"
    assert len(bodies) == 3


async def test_openrouter_prefers_reported_cost_and_sends_attribution() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        return _openai_ok(
            '{"topic": "x"}',
            {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000, "cost": 0.0123},
        )

    prices = {"claude-haiku-4.5": ModelPrice(input=1.0, output=5.0)}
    result = await _call(_compat("openrouter", handler, prices), "anthropic/claude-haiku-4.5")
    assert result.usage.cost_usd == pytest.approx(0.0123)
    assert seen["headers"]["http-referer"]
    assert seen["headers"]["x-title"] == "Sophist Collab"
    # Claude on OpenRouter: no reasoning setting (it would turn thinking on),
    # but headroom for the thinking Claude 5 does on its own.
    assert seen["body"]["max_tokens"] == 100 + 1024
    assert "reasoning" not in seen["body"]
    assert seen["body"]["usage"] == {"include": True}


async def test_openrouter_cost_from_table_matches_suffix_when_not_reported() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _openai_ok('{"topic": "x"}', {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000})

    prices = {"claude-haiku-4.5": ModelPrice(input=1.0, output=5.0)}
    result = await _call(_compat("openrouter", handler, prices), "anthropic/claude-haiku-4.5")
    assert result.usage.cost_usd == pytest.approx(6.0)


async def test_openai_http_error_is_ok_false_with_actionable_message() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Incorrect API key provided"}})

    result = await _call(_compat("openai", handler), "gpt-5.4-mini")
    assert not result.ok
    assert result.usage.ok is False
    assert "OPENAI_API_KEY" in (result.usage.error or "")


async def test_missing_key_fails_without_network() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not be called
        raise AssertionError("no request expected")

    provider = OpenAICompatProvider(
        "openai", ProvidersConfig().openai, {}, client=_client(handler), env={}
    )
    assert provider.availability() == (False, "Add your OpenAI key in Settings → Keys (or set the OPENAI_API_KEY environment variable).")
    result = await _call(provider)
    assert not result.ok and "OPENAI_API_KEY" in (result.usage.error or "")


def test_parse_json_object_tolerates_prose() -> None:
    assert parse_json_object('Sure! {"a": 1} hope that helps') == {"a": 1}
    assert parse_json_object("[1, 2]") is None
    assert parse_json_object("") is None


def test_cost_for_unknown_model_is_none() -> None:
    assert cost_for("nope", 10, 10, 0, {}) is None


# ── Settings (consent gate) + ledger ────────────────────────────────────────


def _settings(env: dict[str, str], consent: bool = False, **lanes: Any) -> BrainSettings:
    cfg = BrainConfig(cloud_transcript_consent=consent, **lanes)

    def tags(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"models": [{"name": "qwen2.5:3b-instruct"}, {"name": "llama3.1:8b-instruct-q4_K_M"}, {"name": "qwen2.5:14b-instruct-q4_K_M"}]}
        )

    return BrainSettings(cfg, build_providers(cfg, client=_client(tags), env=env))


def test_startup_errors_for_cloud_without_consent_and_key() -> None:
    s = _settings({}, fast={"provider": "openai", "model": "gpt-5.4-mini"})
    errors = s.startup_errors()
    assert any("cloud_transcript_consent" in e and "brain.fast.provider: ollama" in e for e in errors)
    assert any("OPENAI_API_KEY" in e and "setx" in e for e in errors)
    assert _settings({}).startup_errors() == []


async def test_settings_update_consent_gate() -> None:
    s = _settings({"OPENAI_API_KEY": "sk"})
    with pytest.raises(SettingsError) as ei:
        await s.update({"fast": {"provider": "openai", "model": "gpt-5.4-mini"}})
    assert str(ei.value) == CONSENT_REQUIRED_DETAIL
    assert s.selections["fast"].provider == "ollama"  # atomic: nothing changed

    snap = await s.update(
        {"cloud_transcript_consent": True, "fast": {"provider": "openai", "model": "gpt-5.4-mini"}}
    )
    assert snap["fast"] == {"provider": "openai", "model": "gpt-5.4-mini"}
    # Withdrawing consent reverts cloud lanes to local immediately.
    snap = await s.update({"cloud_transcript_consent": False})
    assert snap["fast"]["provider"] == "ollama"
    assert snap["cloud_transcript_consent"] is False


async def test_settings_rejects_missing_key_and_uninstalled_ollama_model() -> None:
    s = _settings({}, consent=True)
    with pytest.raises(SettingsError, match="OPENROUTER_API_KEY"):
        await s.update({"deep": {"provider": "openrouter", "model": "anthropic/claude-haiku-4.5"}})
    with pytest.raises(SettingsError, match="ollama pull"):
        await s.update({"fast": {"provider": "ollama", "model": "not-installed:1b"}})


async def test_settings_snapshot_shape() -> None:
    snap = await _settings({"OPENAI_API_KEY": "sk"}).snapshot()
    assert set(snap) == {"fast", "deep", "cloud_transcript_consent", "providers", "jev"}
    assert snap["jev"]["enabled"] is False
    by_id = {p["id"]: p for p in snap["providers"]}
    assert by_id["ollama"]["available"] is True and by_id["ollama"]["cloud"] is False
    assert "qwen2.5:3b-instruct" in by_id["ollama"]["models"]
    assert by_id["openai"]["available"] is True and by_id["openai"]["reason"] is None
    assert by_id["openrouter"]["available"] is False
    assert by_id["openrouter"]["reason"] == "Add your OpenRouter key in Settings → Keys (or set the OPENROUTER_API_KEY environment variable)."


async def test_ledger_records_publishes_and_summarises() -> None:
    bus = EventBus()
    queue = await bus.open_queue([Topics.BRAIN_CALL])
    ledger = BrainLedger(bus)
    s = _settings({})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"content": '{"topic": "t"}'}, "prompt_eval_count": 5, "eval_count": 2})

    provider = OllamaProvider(OllamaProviderConfig(), client=_client(handler))
    for _ in range(3):
        await ledger.record(lane="fast", action="round", result=await _call(provider))
    row = await ledger.record(lane="deep", action="lookup", result=await _call(provider))
    assert row["id"] == "c4" and row["lane"] == "deep" and row["ok"] is True
    assert queue.qsize() == 4
    ev = queue.get_nowait()
    assert set(ev.payload) >= {
        "id", "lane", "action", "provider", "model", "input_tokens", "output_tokens",
        "ttft_ms", "total_ms", "cost_usd", "ok", "error", "ts",
    }
    snap = ledger.snapshot(s)
    assert snap["totals"]["calls"] == 4
    assert snap["lanes"]["fast"]["calls"] == 3
    assert snap["lanes"]["fast"]["provider"] == "ollama"
    assert snap["lanes"]["fast"]["p50_ms"] is not None
    assert len(snap["recent"]) == 4


async def test_openrouter_routes_by_latency_and_sheds_params_on_no_endpoints_404() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if body["response_format"]["type"] == "json_schema":
            return httpx.Response(
                404,
                json={"error": {"message": "No endpoints found that can handle the requested parameters."}},
            )
        return _openai_ok('{"topic": "ok"}', {"prompt_tokens": 10, "completion_tokens": 5})

    result = await _call(_compat("openrouter", handler), "vendor/some-model")
    assert result.ok and result.data == {"topic": "ok"}
    assert bodies[0]["provider"] == {
        "sort": "latency",
        "require_parameters": True,
        "data_collection": "deny",
    }
    assert "reasoning" in bodies[0] and "temperature" in bodies[0]
    assert "reasoning" not in bodies[1]  # shed first
    assert "temperature" not in bodies[2]  # then sampling
    assert bodies[3]["response_format"]["type"] == "json_object"  # then strict schema
    assert len(bodies) == 4


async def test_claude_5_and_gpt_5_skip_temperature_up_front() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _openai_ok('{"topic": "x"}', {"prompt_tokens": 1, "completion_tokens": 1})

    provider = _compat("openrouter", handler)
    await _call(provider, "anthropic/claude-sonnet-5")
    await _call(provider, "openai/gpt-5.4-mini")
    await _call(provider, "anthropic/claude-haiku-4.5")
    assert "temperature" not in seen[0] and "temperature" not in seen[1]
    assert "temperature" in seen[2]


async def test_openrouter_only_providers_allowlist_is_forwarded() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _openai_ok('{"topic": "x"}', {"prompt_tokens": 1, "completion_tokens": 1})

    presets = ProvidersConfig()
    presets.openrouter.only_providers = ["anthropic"]
    provider = OpenAICompatProvider(
        "openrouter",
        presets.openrouter,
        {},
        client=_client(handler),
        env={"OPENROUTER_API_KEY": "or-test"},
    )
    await _call(provider, "anthropic/claude-haiku-4.5")
    assert seen["body"]["provider"]["only"] == ["anthropic"]
    assert seen["body"]["provider"]["data_collection"] == "deny"


async def test_openai_preset_sends_no_openrouter_routing() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _openai_ok('{"topic": "x"}', {"prompt_tokens": 1, "completion_tokens": 1})

    await _call(_compat("openai", handler), "gpt-5.4-mini")
    assert "provider" not in seen["body"]


async def test_openrouter_non_claude_gets_low_reasoning_and_headroom() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _openai_ok('{"topic": "x"}', {"prompt_tokens": 1, "completion_tokens": 1})

    await _call(_compat("openrouter", handler), "google/gemini-3.5-flash")
    assert seen["body"]["reasoning"] == {"effort": "low", "exclude": True}
    assert seen["body"]["max_tokens"] == 100 + 1024
