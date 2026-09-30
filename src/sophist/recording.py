"""Session recording (WP0).

Every capture session becomes a directory the bench (WP3) can replay:

    sessions/<local-timestamp>/
        meta.json         masked config snapshot + start/stop times
        transcript.jsonl  one transcript.utterance payload per line
        events.jsonl      every collab.* and brain.* event: {"topic","data","ts"}
        feedback.jsonl    play votes from POST /api/collab/feedback (WP9)
        audio/<id>.wav    only with `recording.audio: true`: the exact PCM
                          each utterance was transcribed from, named by the
                          utterance id in transcript.jsonl (16 kHz mono
                          int16). For `scripts/stt_eval` on real calls.

The recorder is always subscribed to the bus (wildcard) and follows
`capture.state`: "listening" opens a new session directory, "stopped"
closes it. Because a single subscription sees events in publish order,
every utterance published after the "listening" state lands in the new
session — no race with the orchestrator.

Transcript text only by default. Audio is written only when
`recording.audio` is true; the orchestrators hand each utterance's PCM to
`record_audio()` right after publishing it. Audio clips are other people's
voices: they follow the same retention and `sophist forget` as transcripts,
and the Discord disclosure and heads-up message say they're being kept.

Retention: sessions older than `recording.retention_days` are deleted when
the recorder opens and whenever a new session starts. `sophist forget`
deletes all of them. Only directories named like a session timestamp are
ever touched, so pointing `recording.dir` somewhere odd can't wipe it.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any

import numpy as np
import structlog

from .config import Config, masked_config_dump
from .event_bus import Event, EventBus, Topics

logger = structlog.get_logger(__name__)

_EVENT_PREFIXES = ("collab.", "brain.")
_STAMP_FORMAT = "%Y-%m-%dT%H-%M-%S"
# `<stamp>` or `<stamp>-<n>` for same-second collisions (see start_session).
_SESSION_DIR = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})(?:-\d+)?$")
# Utterance ids are UUIDs; anything else never becomes a file name.
_CLIP_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
AUDIO_SAMPLE_RATE = 16000


def session_dirs(root: Path) -> list[Path]:
    """Session directories under `root`, oldest first. Nothing else."""
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and _SESSION_DIR.match(p.name))


def _started(path: Path) -> datetime:
    m = _SESSION_DIR.match(path.name)
    assert m is not None
    return datetime.strptime(m.group(1), _STAMP_FORMAT)


def prune_sessions(root: Path, retention_days: int, *, now: datetime | None = None) -> list[Path]:
    """Delete sessions that started more than `retention_days` ago.

    0 keeps everything. Returns the deleted directories.
    """
    if retention_days <= 0:
        return []
    cutoff = (now or datetime.now()) - timedelta(days=retention_days)
    return _delete([p for p in session_dirs(root) if _started(p) < cutoff])


def forget_sessions(root: Path, *, keep: Path | None = None) -> list[Path]:
    """Delete every session under `root` except `keep`. Returns what went."""
    return _delete([p for p in session_dirs(root) if keep is None or p.resolve() != keep.resolve()])


def _delete(paths: list[Path]) -> list[Path]:
    deleted = []
    for path in paths:
        try:
            shutil.rmtree(path)
        except OSError as e:
            logger.warning(
                "recording.delete_failed",
                path=str(path),
                error=str(e),
                hint="Close anything that has a file from this session open, then run `sophist forget` again.",
            )
            continue
        deleted.append(path)
    if deleted:
        logger.info("recording.sessions_deleted", count=len(deleted))
    return deleted


class SessionRecorder:
    def __init__(self, bus: EventBus, config: Config) -> None:
        self._bus = bus
        self._config = config
        self._rec_cfg = config.recording
        self._task: asyncio.Task[None] | None = None
        self._dir: Path | None = None
        self._transcript: IO[str] | None = None
        self._events: IO[str] | None = None
        self._meta: dict[str, Any] = {}
        self._counts = _zero_counts()

    # ── Lifecycle ───────────────────────────────────────────────────────────

    async def open(self) -> None:
        """Subscribe to the bus. Idempotent. No-op when recording is off,
        apart from deleting sessions past `retention_days`."""
        self._prune()
        if not self._rec_cfg.enabled:
            logger.info("recording.disabled")
            return
        if self._task is not None and not self._task.done():
            return
        # Register before returning so a capture.state published right
        # after open() is never missed.
        queue = await self._bus.open_queue(topics=None, maxsize=2048)
        self._task = asyncio.create_task(self._listen(queue))

    async def close(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        self.stop_session()

    @property
    def current_dir(self) -> Path | None:
        return self._dir

    # ── Session files ───────────────────────────────────────────────────────

    def start_session(self, capture: dict[str, Any] | None = None) -> Path:
        """Open a fresh session directory. Closes any open session first."""
        self.stop_session()
        self._prune()
        root = Path(self._rec_cfg.dir)
        stamp = datetime.now().astimezone().strftime(_STAMP_FORMAT)
        path = root / stamp
        suffix = 1
        while path.exists():
            suffix += 1
            path = root / f"{stamp}-{suffix}"
        try:
            path.mkdir(parents=True, exist_ok=False)
        except OSError as e:
            logger.error(
                "recording.mkdir_failed",
                path=str(path),
                error=str(e),
                hint="Check recording.dir in config.yaml is writable, or set recording.enabled: false.",
            )
            raise
        self._dir = path
        self._counts = _zero_counts()
        self._meta = {
            "started_at": _utc_now(),
            "stopped_at": None,
            "capture": capture or {},
            "config": masked_config_dump(self._config),
        }
        self._write_meta()
        if self._rec_cfg.audio:
            (path / "audio").mkdir()
        # Line-buffered so a crash loses at most the line being written.
        self._transcript = (path / "transcript.jsonl").open("a", encoding="utf-8", buffering=1)
        self._events = (path / "events.jsonl").open("a", encoding="utf-8", buffering=1)
        logger.info("recording.session_started", path=str(path))
        return path

    def stop_session(self) -> None:
        if self._dir is None:
            return
        for fh in (self._transcript, self._events):
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
        self._transcript = None
        self._events = None
        self._meta["stopped_at"] = _utc_now()
        self._meta["counts"] = dict(self._counts)
        try:
            self._write_meta()
        except OSError:
            logger.warning("recording.meta_write_failed", path=str(self._dir))
        logger.info("recording.session_stopped", path=str(self._dir), **self._counts)
        self._dir = None

    def record_utterance(self, payload: dict[str, Any]) -> None:
        if self._transcript is None:
            return
        self._transcript.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
        self._counts["utterances"] += 1

    def record_event(self, topic: str, payload: dict[str, Any]) -> None:
        if self._events is None:
            return
        line = {"topic": topic, "data": payload, "ts": _utc_now()}
        self._events.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        self._counts["events"] += 1

    async def record_audio(
        self, utterance_id: str, pcm: bytes, sample_rate: int = AUDIO_SAMPLE_RATE
    ) -> Path | None:
        """Save the float32 mono PCM an utterance was transcribed from as
        `audio/<utterance_id>.wav`. No-op (None) unless `recording.audio` is
        on and a session is open. Never raises: a failed clip is logged and
        capture carries on."""
        if not self._rec_cfg.audio or self._dir is None:
            return None
        if not _CLIP_ID.match(utterance_id):
            logger.warning("recording.audio_bad_id", utterance_id=utterance_id)
            return None
        path = self._dir / "audio" / f"{utterance_id}.wav"
        try:
            await asyncio.to_thread(_write_wav, path, pcm, sample_rate)
        except Exception as e:
            logger.warning(
                "recording.audio_write_failed",
                path=str(path),
                error=str(e),
                hint="Check free disk space and that recording.dir is writable, or set recording.audio: false.",
            )
            return None
        self._counts["audio"] += 1
        return path

    def append_feedback(self, record: dict[str, Any]) -> bool:
        """Append one vote to feedback.jsonl. False when not recording."""
        if self._dir is None:
            return False
        with (self._dir / "feedback.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        self._counts["feedback"] += 1
        return True

    # ── Internals ───────────────────────────────────────────────────────────

    async def _listen(self, queue: asyncio.Queue[Event]) -> None:
        try:
            while True:
                ev = await queue.get()
                self._handle(ev.topic, ev.payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("recording.listen_crashed")
        finally:
            await self._bus.close_queue(queue, topics=None)

    def _handle(self, topic: str, payload: dict[str, Any]) -> None:
        try:
            if topic == Topics.CAPTURE_STATE:
                state = payload.get("state")
                if state == "listening":
                    self.start_session(capture=dict(payload))
                elif state == "stopped":
                    self.stop_session()
            elif topic == Topics.TRANSCRIPT_UTTERANCE:
                self.record_utterance(payload)
            elif topic.startswith(_EVENT_PREFIXES):
                self.record_event(topic, payload)
        except Exception:
            logger.exception("recording.write_failed", topic=topic)

    def _prune(self) -> None:
        try:
            prune_sessions(Path(self._rec_cfg.dir), self._rec_cfg.retention_days)
        except OSError:
            logger.exception("recording.prune_failed", dir=self._rec_cfg.dir)

    def _write_meta(self) -> None:
        if self._dir is None:
            return
        (self._dir / "meta.json").write_text(
            json.dumps(self._meta, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )


def _zero_counts() -> dict[str, int]:
    return {"utterances": 0, "events": 0, "feedback": 0, "audio": 0}


def _write_wav(path: Path, pcm: bytes, sample_rate: int) -> None:
    samples = np.frombuffer(pcm, dtype=np.float32)
    ints = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(ints.tobytes())


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()
