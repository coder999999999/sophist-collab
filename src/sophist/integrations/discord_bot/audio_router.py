"""Cross-thread audio bridge from py-cord's voice receive into asyncio.

py-cord delivers decoded PCM via `Sink.write(data, user_id)` from an
internal voice-receive thread (NOT the asyncio loop). This module:

1. Owns per-user `asyncio.Queue[AudioFrame]` instances on the main loop.
2. Resamples 48 kHz stereo s16le PCM (Discord's native format) to 16 kHz
   mono float32 — the format silero-VAD + faster-whisper expect.
3. Injects synthetic zero-frames during user silence so silero's
   silence detector sees continuous audio. Discord stops transmitting
   voice packets entirely when a user isn't speaking; without padding,
   silero would never observe the silence threshold and would never
   close a chunk.
4. Bridges with `loop.call_soon_threadsafe` — same pattern as the
   WASAPI loopback path at `capture/windows.py` line 226.

The router is created once per bot session in `BotCaptureOrchestrator`
and torn down when the bot leaves voice.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import numpy as np
import structlog
from scipy.signal import resample_poly

from ...capture.base import AudioFrame

logger = structlog.get_logger(__name__)

# Discord delivers 48 kHz stereo s16le PCM at 20 ms per packet (3840
# bytes/packet). After resampling to 16 kHz mono float32, that's 640
# samples = 2560 bytes per frame.
_DISCORD_SAMPLE_RATE = 48000
_DISCORD_CHANNELS = 2
_DISCORD_BYTES_PER_SAMPLE = 2  # int16
_FRAME_MS = 20

_TARGET_SAMPLE_RATE = 16000

# Resampling 48k → 16k = divide by 3. resample_poly takes (up, down).
_RESAMPLE_UP = 1
_RESAMPLE_DOWN = 3

# Bytes of one inbound Discord packet (20ms × 48000Hz × 2ch × 2B = 3840).
_DISCORD_FRAME_BYTES = _DISCORD_SAMPLE_RATE * _DISCORD_CHANNELS * _DISCORD_BYTES_PER_SAMPLE * _FRAME_MS // 1000

# Samples in one 16k mono frame at 20ms (= 320 samples). float32 PCM.
_TARGET_FRAME_SAMPLES = _TARGET_SAMPLE_RATE * _FRAME_MS // 1000

# Per-user queue depth in frames. 4096 × 20ms = ~80 s of buffer per user.
# Generous because GPU work (transcribe) can take 1-2 s and we don't want
# to drop audio during normal busts.
_QUEUE_MAXSIZE = 4096

# Inject zero-frames after this many seconds of no real packets from a user.
# Discord stops transmitting entirely when a user isn't speaking. silero
# needs continuous audio to detect silence boundaries; without padding it
# would never see the silence threshold elapse and never close a chunk.
# 40 ms is two missed packet intervals — long enough that a normal jitter
# doesn't trigger but short enough that the silence boundary fires close
# to real time.
_SILENCE_INJECT_THRESHOLD_S = 0.04


@dataclass
class _UserState:
    """Per-user audio plumbing."""

    user_id: int
    queue: asyncio.Queue[AudioFrame | None]
    # Monotonic timestamp of the last real (non-injected) packet.
    last_real_packet: float = 0.0
    # Monotonic timestamp of the last frame we put on the queue (real
    # or injected). Drives the zero-injector tick.
    last_emit: float = 0.0
    # Synthetic timeline for the user. Increments on every emitted frame
    # so consumers see strictly increasing timestamps.
    frames_emitted: int = 0
    # When False, no zero-injection happens for this user even if silent.
    # Used to suspend a user temporarily without removing their queue.
    active: bool = True


@dataclass
class AudioRouter:
    """Per-user PCM router with silence padding for silero-VAD.

    Lives on the main asyncio loop. Voice-receive thread pushes into
    `push()`; an asyncio task per user reads from the resulting queue via
    `frames(user_id)`.
    """

    loop: asyncio.AbstractEventLoop
    _users: dict[int, _UserState] = field(default_factory=dict)
    _injector_task: asyncio.Task[None] | None = None
    _stopped: bool = False

    # ── Lifecycle ───────────────────────────────────────────────────────────

    def start(self) -> None:
        """Start the silence-injector tick."""
        if self._injector_task is not None and not self._injector_task.done():
            return
        self._stopped = False
        self._injector_task = self.loop.create_task(self._inject_silence_loop())
        logger.info("audio_router.started")

    async def stop(self) -> None:
        """Shut down: cancel injector, close all per-user queues."""
        self._stopped = True
        if self._injector_task is not None:
            self._injector_task.cancel()
            try:
                await self._injector_task
            except asyncio.CancelledError:
                pass
            self._injector_task = None
        # Signal EOF to any consumer awaiting on a queue.
        for state in self._users.values():
            try:
                state.queue.put_nowait(None)
            except asyncio.QueueFull:
                pass
        self._users.clear()
        logger.info("audio_router.stopped")

    # ── Cross-thread push (called from py-cord's voice thread) ──────────────

    def push(self, user_id: int, data: bytes) -> None:
        """Forward a raw Discord PCM packet to the user's queue.

        Called from py-cord's voice-receive thread. Resampling happens
        synchronously here (cheap) but the actual queue.put happens via
        `call_soon_threadsafe` so the asyncio side observes a normal
        async put.
        """
        if self._stopped:
            return
        # Defensive: occasional packets arrive with truncated payloads
        # (typically the very first packet after a SPEAKING_START).
        # Drop these silently rather than producing a garbage frame.
        if len(data) < _DISCORD_FRAME_BYTES:
            return
        try:
            frame = self._convert(data)
        except Exception as e:
            # Decoding errors here are usually transient (one bad packet
            # in a thousand). Log at debug level so we don't spam INFO.
            logger.debug("audio_router.convert_failed", user_id=user_id, error=str(e))
            return
        self.loop.call_soon_threadsafe(self._enqueue_real, user_id, frame)

    @staticmethod
    def _convert(data: bytes) -> AudioFrame:
        """48k stereo s16le → 16k mono float32 AudioFrame."""
        # Stereo s16 → mono s16: reshape and average the two channels.
        # `frombuffer` is zero-copy; reshape + mean are tiny ops on a
        # 1920-sample buffer (~7 µs on a modern CPU).
        stereo = np.frombuffer(data, dtype=np.int16)
        # Trim to a multiple of 2 in case the packet length isn't exactly
        # 3840 bytes — defensive against py-cord ever delivering odd-sized
        # buffers (it shouldn't, but a half-stereo-sample would crash the
        # reshape).
        if stereo.size % 2 != 0:
            stereo = stereo[: stereo.size - 1]
        mono_s16 = stereo.reshape(-1, 2).mean(axis=1).astype(np.int16)
        # s16 → float32 in [-1.0, 1.0).
        mono_f32 = mono_s16.astype(np.float32) / 32768.0
        # 48 kHz → 16 kHz. resample_poly is filter-quality + fast enough
        # to run synchronously at 50 Hz (per-packet rate).
        resampled = resample_poly(mono_f32, _RESAMPLE_UP, _RESAMPLE_DOWN).astype(np.float32)
        return AudioFrame(
            pcm=resampled.tobytes(),
            sample_rate=_TARGET_SAMPLE_RATE,
            channels=1,
            timestamp_seconds=0.0,  # filled in by the enqueue path
        )

    # ── Main-loop helpers ───────────────────────────────────────────────────

    def _ensure_user(self, user_id: int) -> _UserState:
        state = self._users.get(user_id)
        if state is None:
            state = _UserState(
                user_id=user_id,
                queue=asyncio.Queue(maxsize=_QUEUE_MAXSIZE),
            )
            self._users[user_id] = state
            logger.info("audio_router.user_added", user_id=user_id)
        return state

    def _enqueue_real(self, user_id: int, frame: AudioFrame) -> None:
        """Receive a real (non-injected) frame on the main loop."""
        if self._stopped:
            return
        state = self._ensure_user(user_id)
        now = time.monotonic()
        state.last_real_packet = now
        state.last_emit = now
        # Replace the frame's timestamp with the synthetic per-user
        # timeline so VadSegmenter sees monotonically-increasing stamps.
        stamped = AudioFrame(
            pcm=frame.pcm,
            sample_rate=frame.sample_rate,
            channels=frame.channels,
            timestamp_seconds=state.frames_emitted * (_FRAME_MS / 1000.0),
        )
        state.frames_emitted += 1
        try:
            state.queue.put_nowait(stamped)
        except asyncio.QueueFull:
            logger.warning("audio_router.queue_full", user_id=user_id)

    async def _inject_silence_loop(self) -> None:
        """20 ms tick that pads each user's stream with zeros during silence.

        Without this, silero never observes the silence threshold and
        chunks never close. Real packets win — when a real packet has
        arrived within the inject threshold, no zeros are emitted for
        that user.
        """
        # Pre-build the zero buffer once. float32 mono, 320 samples = 1280 B.
        zero_pcm = (np.zeros(_TARGET_FRAME_SAMPLES, dtype=np.float32)).tobytes()
        try:
            while not self._stopped:
                await asyncio.sleep(_FRAME_MS / 1000.0)
                now = time.monotonic()
                for state in list(self._users.values()):
                    if not state.active:
                        continue
                    # If the last real packet arrived recently, py-cord is
                    # delivering — skip injection. (Real packets land via
                    # _enqueue_real and update last_real_packet.)
                    if now - state.last_real_packet < _SILENCE_INJECT_THRESHOLD_S:
                        continue
                    # Also skip if we already emitted a frame within the
                    # last frame interval — avoid double-pacing if real
                    # and injected ticks fight.
                    if now - state.last_emit < (_FRAME_MS / 1000.0) * 0.8:
                        continue
                    state.last_emit = now
                    frame = AudioFrame(
                        pcm=zero_pcm,
                        sample_rate=_TARGET_SAMPLE_RATE,
                        channels=1,
                        timestamp_seconds=state.frames_emitted * (_FRAME_MS / 1000.0),
                    )
                    state.frames_emitted += 1
                    try:
                        state.queue.put_nowait(frame)
                    except asyncio.QueueFull:
                        # Consumer is way behind. Drop the zero frame —
                        # losing silence is harmless; losing real audio
                        # would be the bigger problem.
                        pass
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover — defensive
            logger.exception("audio_router.injector_crashed")

    # ── Consumer API ────────────────────────────────────────────────────────

    async def frames(self, user_id: int) -> AsyncIterator[AudioFrame]:
        """Yield AudioFrames for one user until the router stops or the
        user is removed. Mirrors `WasapiCapture.frames()` so it plugs into
        `VadSegmenter.segment(...)` unchanged.
        """
        state = self._ensure_user(user_id)
        queue = state.queue
        while True:
            frame = await queue.get()
            if frame is None:
                return
            yield frame

    def remove_user(self, user_id: int) -> None:
        """Stop tracking a user. Sends EOF to their frames() consumer."""
        state = self._users.pop(user_id, None)
        if state is None:
            return
        try:
            state.queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        logger.info("audio_router.user_removed", user_id=user_id)

    def set_active(self, user_id: int, active: bool) -> None:
        """Pause/resume zero-injection for a user. Real packets still get
        through either way — this only affects synthetic silence frames.
        Useful for muted/deafened users whose VAD pipeline should pause.
        """
        state = self._users.get(user_id)
        if state is None:
            return
        state.active = active

    @property
    def known_users(self) -> tuple[int, ...]:
        """Set of user_ids currently tracked. For dev-console snapshots."""
        return tuple(self._users.keys())


def discord_to_target_resample_ratio() -> tuple[int, int]:
    """For tests + the embedding ratio module to verify the same constants."""
    g = math.gcd(_DISCORD_SAMPLE_RATE, _TARGET_SAMPLE_RATE)
    return _TARGET_SAMPLE_RATE // g, _DISCORD_SAMPLE_RATE // g
