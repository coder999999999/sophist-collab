"""Settings panel changes survive a restart (config/settings.yaml)."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import yaml

from sophist.collab.goal import GoalStore
from sophist.collab.providers import BrainSettings, build_providers
from sophist.config import load_config
from sophist.event_bus import EventBus, Topics
from sophist.user_settings import UserSettingsFile

_INSTALLED = ["llama3.1:8b-instruct-q4_K_M", "qwen2.5:14b-instruct-q4_K_M", "qwen2.5:3b-instruct"]


def _write_config(tmp_path: Path, body: str = "") -> Path:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(body, encoding="utf-8")
    return cfg


def _brain(cfg_path: Path, env: dict[str, str] | None = None) -> BrainSettings:
    cfg = load_config(cfg_path)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"models": [{"name": m} for m in _INSTALLED]})
        )
    )
    assert cfg.user_settings_path is not None
    return BrainSettings(
        cfg.brain,
        build_providers(cfg.brain, client=client, env=env or {}),
        persist=UserSettingsFile(cfg.user_settings_path),
    )


def test_no_saved_settings_leaves_config_alone(tmp_path: Path) -> None:
    cfg = load_config(_write_config(tmp_path, "collab:\n  goal: from yaml\n"))
    assert cfg.collab.goal == "from yaml"
    assert cfg.user_settings_path == tmp_path / "settings.yaml"
    assert not (tmp_path / "settings.yaml").exists()


def test_saved_settings_override_config_yaml(tmp_path: Path) -> None:
    path = _write_config(tmp_path, "brain:\n  fast:\n    max_tokens: 300\n  deep:\n    model: deep-from-yaml\n")
    (tmp_path / "settings.yaml").write_text(
        "brain:\n  fast:\n    model: qwen2.5:3b-instruct\n  cloud_transcript_consent: true\n", encoding="utf-8"
    )
    cfg = load_config(path)
    assert cfg.brain.fast.model == "qwen2.5:3b-instruct"
    assert cfg.brain.fast.max_tokens == 300  # merged, not replaced
    assert cfg.brain.deep.model == "deep-from-yaml"
    assert cfg.brain.cloud_transcript_consent is True


def test_broken_settings_file_is_a_loud_error(tmp_path: Path) -> None:
    path = _write_config(tmp_path)
    (tmp_path / "settings.yaml").write_text("brain: [unclosed\n", encoding="utf-8")
    with pytest.raises(ValueError, match="delete it"):
        load_config(path)


async def test_model_and_consent_changes_survive_a_restart(tmp_path: Path) -> None:
    path = _write_config(tmp_path)
    env = {"OPENROUTER_API_KEY": "sk-test"}
    s = _brain(path, env)
    await s.update({"fast": {"provider": "ollama", "model": "qwen2.5:3b-instruct"}})
    await s.update(
        {"cloud_transcript_consent": True, "deep": {"provider": "openrouter", "model": "anthropic/claude-sonnet-5"}}
    )

    saved = yaml.safe_load((tmp_path / "settings.yaml").read_text(encoding="utf-8"))
    assert saved == {
        "brain": {
            "fast": {"provider": "ollama", "model": "qwen2.5:3b-instruct"},
            "deep": {"provider": "openrouter", "model": "anthropic/claude-sonnet-5"},
            "cloud_transcript_consent": True,
        }
    }

    again = _brain(path, env)
    assert again.selections["fast"].model == "qwen2.5:3b-instruct"
    assert again.selections["deep"].provider == "openrouter"
    assert again.cloud_transcript_consent is True
    assert again.startup_errors() == []


async def test_withdrawn_consent_saves_the_local_fallback(tmp_path: Path) -> None:
    path = _write_config(tmp_path)
    env = {"OPENROUTER_API_KEY": "sk-test"}
    s = _brain(path, env)
    await s.update(
        {"cloud_transcript_consent": True, "deep": {"provider": "openrouter", "model": "anthropic/claude-sonnet-5"}}
    )
    await s.update({"cloud_transcript_consent": False})

    again = _brain(path, env)
    assert again.cloud_transcript_consent is False
    assert again.selections["deep"].provider == "ollama"
    assert again.startup_errors() == []


async def test_rejected_or_unchanged_update_writes_nothing(tmp_path: Path) -> None:
    s = _brain(_write_config(tmp_path))
    with pytest.raises(ValueError):
        await s.update({"fast": {"provider": "ollama", "model": "not-installed:1b"}})
    await s.update({"fast": {"provider": "ollama", "model": s.selections["fast"].model}})
    assert not (tmp_path / "settings.yaml").exists()


async def test_goal_and_chattiness_persist_but_mode_pin_does_not(tmp_path: Path) -> None:
    path = _write_config(tmp_path)
    cfg = load_config(path)
    assert cfg.user_settings_path is not None
    store = GoalStore.from_config(None, cfg.collab, UserSettingsFile(cfg.user_settings_path))
    await store.update(text="  Ship the migration  ", chattiness="quiet")
    await store.update(mode_override="debate")

    saved = yaml.safe_load((tmp_path / "settings.yaml").read_text(encoding="utf-8"))
    assert saved == {"collab": {"goal": "Ship the migration", "chattiness": "quiet"}}
    again = GoalStore.from_config(None, load_config(path).collab)
    assert again.current.text == "Ship the migration"
    assert again.current.chattiness == "quiet"
    assert again.current.mode_override is None


async def test_brain_and_goal_saves_share_one_file(tmp_path: Path) -> None:
    path = _write_config(tmp_path)
    s = _brain(path)
    await s.update({"fast": {"provider": "ollama", "model": "qwen2.5:3b-instruct"}})
    cfg = load_config(path)
    assert cfg.user_settings_path is not None
    await GoalStore.from_config(None, cfg.collab, UserSettingsFile(cfg.user_settings_path)).update(text="x")
    cfg = load_config(path)
    assert cfg.brain.fast.model == "qwen2.5:3b-instruct"
    assert cfg.collab.goal == "x"


async def test_failed_write_reports_an_error_and_keeps_going(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("", encoding="utf-8")
    bus = EventBus()
    q = await bus.open_queue([Topics.ERROR])
    ok = await UserSettingsFile(blocker / "settings.yaml", bus).save({"collab": {"goal": "x"}})
    assert ok is False
    ev = q.get_nowait()
    assert ev.payload["source"] == "settings"
    assert "until Sophist restarts" in ev.payload["message"]
