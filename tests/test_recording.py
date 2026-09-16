"""Session recorder: follows capture.state, writes replayable jsonl."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from sophist.config import Config, DiscordBotConfig, RecordingConfig
from sophist.event_bus import EventBus, Topics
from sophist.recording import SessionRecorder


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _config(tmp_path: Path, **rec: object) -> Config:
    return Config(
        recording=RecordingConfig(dir=str(tmp_path / "sessions"), **rec),  # type: ignore[arg-type]
        discord_bot=DiscordBotConfig(token="super-secret-token"),
    )


async def test_session_lifecycle_writes_parseable_files(tmp_path: Path) -> None:
    bus = EventBus()
    rec = SessionRecorder(bus, _config(tmp_path))
    await rec.open()
    try:
        await bus.publish(Topics.TRANSCRIPT_UTTERANCE, {"id": "before", "text": "ignored"})
        await bus.publish(Topics.CAPTURE_STATE, {"state": "listening", "device_name": "x"})
        await bus.publish(
            Topics.TRANSCRIPT_UTTERANCE,
            {"id": "u1", "speaker_label": "A", "text": "we tested rollback", "is_user": False},
        )
        await bus.publish("collab.topic", {"topic": "rollback"})
        await bus.publish("brain.call", {"id": "c1", "ok": True})
        await bus.publish(Topics.SPEAKER_CONFIDENCE, {"speakers": []})  # not recorded
        await _settle()
        session = rec.current_dir
        assert session is not None and session.exists()
        assert rec.append_feedback({"play_id": "p1", "vote": "up"}) is True
        await bus.publish(Topics.CAPTURE_STATE, {"state": "stopped"})
        await _settle()
        assert rec.current_dir is None
    finally:
        await rec.close()

    transcript = [json.loads(l) for l in (session / "transcript.jsonl").read_text("utf-8").splitlines()]
    assert [t["id"] for t in transcript] == ["u1"]
    events = [json.loads(l) for l in (session / "events.jsonl").read_text("utf-8").splitlines()]
    assert [e["topic"] for e in events] == ["collab.topic", "brain.call"]
    assert all("ts" in e and "data" in e for e in events)
    meta = json.loads((session / "meta.json").read_text("utf-8"))
    assert meta["stopped_at"] is not None
    assert meta["counts"] == {"utterances": 1, "events": 2, "feedback": 1}
    # Secrets are masked in the snapshot.
    assert meta["config"]["discord_bot"]["token"].startswith("sup")
    assert "secret" not in meta["config"]["discord_bot"]["token"]
    feedback = (session / "feedback.jsonl").read_text("utf-8").splitlines()
    assert json.loads(feedback[0])["vote"] == "up"


async def test_restart_opens_a_new_session(tmp_path: Path) -> None:
    bus = EventBus()
    rec = SessionRecorder(bus, _config(tmp_path))
    await rec.open()
    try:
        await bus.publish(Topics.CAPTURE_STATE, {"state": "listening"})
        await _settle()
        first = rec.current_dir
        await bus.publish(Topics.CAPTURE_STATE, {"state": "listening"})
        await _settle()
        second = rec.current_dir
        assert first is not None and second is not None and first != second
        assert json.loads((first / "meta.json").read_text("utf-8"))["stopped_at"]
    finally:
        await rec.close()


async def test_disabled_recorder_writes_nothing(tmp_path: Path) -> None:
    bus = EventBus()
    rec = SessionRecorder(bus, _config(tmp_path, enabled=False))
    await rec.open()
    await bus.publish(Topics.CAPTURE_STATE, {"state": "listening"})
    await _settle()
    assert rec.current_dir is None
    assert rec.append_feedback({"play_id": "p"}) is False
    assert not (tmp_path / "sessions").exists()
    await rec.close()
