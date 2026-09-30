"""Session recorder: follows capture.state, writes replayable jsonl."""

from __future__ import annotations

import asyncio
import json
import wave
from pathlib import Path

import numpy as np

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
    assert meta["counts"] == {"utterances": 1, "events": 2, "feedback": 1, "audio": 0}
    assert not (session / "audio").exists()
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


# ── Retention ────────────────────────────────────────────────────────────────


def _make_sessions(root: Path, *names: str) -> None:
    for name in names:
        (root / name).mkdir(parents=True)
        (root / name / "transcript.jsonl").write_text("{}\n", encoding="utf-8")


def test_prune_deletes_only_sessions_past_retention(tmp_path: Path) -> None:
    from datetime import datetime

    from sophist.recording import prune_sessions

    root = tmp_path / "sessions"
    _make_sessions(root, "2026-08-01T10-00-00", "2026-08-01T10-00-00-2", "2026-09-20T09-00-00")
    (root / "notes").mkdir()  # not a session: never touched
    (root / "README.txt").write_text("keep", encoding="utf-8")

    deleted = prune_sessions(root, 30, now=datetime(2026, 9, 29, 12, 0, 0))

    assert sorted(p.name for p in deleted) == ["2026-08-01T10-00-00", "2026-08-01T10-00-00-2"]
    assert sorted(p.name for p in root.iterdir()) == ["2026-09-20T09-00-00", "README.txt", "notes"]


def test_zero_retention_keeps_everything(tmp_path: Path) -> None:
    from datetime import datetime

    from sophist.recording import prune_sessions

    root = tmp_path / "sessions"
    _make_sessions(root, "2020-01-01T00-00-00")
    assert prune_sessions(root, 0, now=datetime(2026, 9, 29)) == []
    assert (root / "2020-01-01T00-00-00").exists()


def test_forget_deletes_every_session_and_nothing_else(tmp_path: Path) -> None:
    from sophist.recording import forget_sessions

    root = tmp_path / "sessions"
    _make_sessions(root, "2026-09-16T15-31-22", "2026-09-28T08-00-00")
    (root / "keep.me").write_text("x", encoding="utf-8")
    assert len(forget_sessions(root)) == 2
    assert [p.name for p in root.iterdir()] == ["keep.me"]
    assert forget_sessions(tmp_path / "missing") == []


async def test_recorder_prunes_old_sessions_on_open(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    _make_sessions(root, "2001-01-01T00-00-00")
    rec = SessionRecorder(EventBus(), _config(tmp_path, retention_days=30))
    await rec.open()
    await rec.close()
    assert not (root / "2001-01-01T00-00-00").exists()


def test_forget_cli_asks_first_and_can_be_declined(tmp_path: Path) -> None:
    from click.testing import CliRunner

    from sophist.cli import main

    root = tmp_path / "sessions"
    _make_sessions(root, "2026-09-16T15-31-22")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"recording:\n  dir: '{root.as_posix()}'\n", encoding="utf-8")
    runner = CliRunner()

    declined = runner.invoke(main, ["forget", "--config", str(cfg)], input="n\n")
    assert declined.exit_code == 0, declined.output
    assert (root / "2026-09-16T15-31-22").exists()

    accepted = runner.invoke(main, ["forget", "--config", str(cfg)], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert "Deleted 1 session" in accepted.output
    assert not (root / "2026-09-16T15-31-22").exists()


async def test_audio_clips_saved_per_utterance_when_on(tmp_path: Path) -> None:
    bus = EventBus()
    rec = SessionRecorder(bus, _config(tmp_path, audio=True))
    await rec.open()
    try:
        # Before a session opens there's nowhere to put it.
        assert await rec.record_audio("early", np.zeros(160, np.float32).tobytes()) is None
        await bus.publish(Topics.CAPTURE_STATE, {"state": "listening"})
        await _settle()
        session = rec.current_dir
        assert session is not None
        pcm = np.array([0.0, 0.5, -0.5, 2.0], dtype=np.float32)
        clip = await rec.record_audio("3f2a9c1e-uuid", pcm.tobytes())
        assert clip == session / "audio" / "3f2a9c1e-uuid.wav"
        # Ids never become paths outside audio/.
        assert await rec.record_audio("../../evil", pcm.tobytes()) is None
        await bus.publish(Topics.CAPTURE_STATE, {"state": "stopped"})
        await _settle()
    finally:
        await rec.close()

    with wave.open(str(clip), "rb") as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
        frames = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
    # Clipped to [-1, 1] and scaled to int16.
    assert frames.tolist() == [0, 16383, -16383, 32767]
    assert [p.name for p in (session / "audio").iterdir()] == ["3f2a9c1e-uuid.wav"]
    meta = json.loads((session / "meta.json").read_text("utf-8"))
    assert meta["counts"]["audio"] == 1


async def test_audio_off_writes_nothing(tmp_path: Path) -> None:
    bus = EventBus()
    rec = SessionRecorder(bus, _config(tmp_path))
    await rec.open()
    try:
        await bus.publish(Topics.CAPTURE_STATE, {"state": "listening"})
        await _settle()
        session = rec.current_dir
        assert session is not None
        assert await rec.record_audio("u1", np.zeros(160, np.float32).tobytes()) is None
        assert not (session / "audio").exists()
    finally:
        await rec.close()
