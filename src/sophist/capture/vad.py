"""VAD-based utterance segmenter using silero-vad (CPU)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import numpy as np
import structlog
import torch

from .base import AudioFrame

logger = structlog.get_logger(__name__)

SAMPLE_RATE = 16000
# Force-yield after this much continuous speech. Paired with the diarization
# minimum (see TranscriptionConfig.min_chunk_seconds), this gives pyannote a
# stable 3-10s window for diarization while bounding worst-case latency.
MAX_CHUNK_SECONDS = 10
CHECK_INTERVAL_FRAMES = 25  # ~500ms at 20ms per frame
# Audio kept before the detected speech onset in an in-progress snapshot, so
# the first word is not clipped by silero's onset estimate.
_IN_PROGRESS_PAD_SECONDS = 0.25


@dataclass(frozen=True, slots=True)
class VadChunk:
    """A speech chunk emitted by the VAD.

    `bypass_diarize=True` means the chunk is too short for stable diarization
    (between min_bypass_seconds and min_chunk_seconds) and the orchestrator
    should skip the diarizer, embedding the chunk as a single segment.

    `generation` identifies the speech run this chunk closed (see
    `VadSegmenter.generation`). Streaming partials use it to know which live
    line the chunk's final utterance replaces.

    `ended_at` is the `time.monotonic()` moment the chunk's last sample was
    heard (trailing silence excluded). Discord speaker attribution is timed
    against it: the chunk is processed seconds later, when someone else may
    already be talking. None means "now".
    """

    pcm: bytes
    bypass_diarize: bool = False
    generation: int = 0
    ended_at: float | None = None


@dataclass(frozen=True, slots=True)
class InProgressSpeech:
    """Snapshot of speech the VAD is still accumulating (not yet a chunk)."""

    generation: int
    pcm: bytes

    @property
    def seconds(self) -> float:
        return len(self.pcm) / (SAMPLE_RATE * 4)


class VadSegmenter:
    """Accumulates AudioFrames and yields speech chunks on silence boundaries.

    One instance per audio stream. Besides yielding closed chunks it exposes
    the speech still in progress (`in_progress()`), so a low-priority partial
    transcript loop can show words before the chunk closes. That state lives
    on the instance and is only mutated inside `segment()` on the event loop,
    so readers on the same loop always see a consistent snapshot.
    """

    def __init__(
        self,
        silence_threshold_seconds: float = 0.8,
        min_chunk_seconds: float = 3.0,
        min_bypass_seconds: float = 0.8,
    ) -> None:
        self._silence_threshold = silence_threshold_seconds
        self._min_chunk_bytes = int(min_chunk_seconds * SAMPLE_RATE * 4)
        self._min_bypass_bytes = int(min_bypass_seconds * SAMPLE_RATE * 4)
        self._model: Any | None = None
        self._get_speech_timestamps: Any = None
        self._buffer = bytearray()
        self._speech_active = False
        # Byte offset in _buffer where the current speech run starts.
        self._speech_start_byte = 0
        # Bumped every time a speech run ends (chunk yielded, force-yielded,
        # or dropped as too short). The run in progress carries this number.
        self._generation = 0

    def load(self) -> None:
        from silero_vad import get_speech_timestamps, load_silero_vad
        self._model = load_silero_vad()
        self._get_speech_timestamps = get_speech_timestamps
        logger.info("vad.loaded", device="cpu")

    # ── In-progress speech (streaming partials) ───────────────────────────

    @property
    def speech_active(self) -> bool:
        return self._speech_active

    @property
    def generation(self) -> int:
        """Id of the current (or next) speech run. Increments when a run ends."""
        return self._generation

    def in_progress(self) -> InProgressSpeech | None:
        """Copy of the speech buffered since the current run's onset (plus a
        short pad), or None when no speech is active. Cheap: no model call."""
        if not self._speech_active or not self._buffer:
            return None
        start = self._speech_start_byte - int(_IN_PROGRESS_PAD_SECONDS * SAMPLE_RATE) * 4
        start = max(0, start)
        return InProgressSpeech(generation=self._generation, pcm=bytes(self._buffer[start:]))

    def _end_run(self) -> None:
        self._speech_active = False
        self._speech_start_byte = 0
        self._generation += 1

    # ── Segmentation ──────────────────────────────────────────────────────

    async def segment(
        self,
        frames: AsyncIterator[AudioFrame],
    ) -> AsyncIterator[VadChunk]:
        """Yield speech chunks. Long chunks go through full diarization; short
        ones (between min_bypass and min_chunk) are emitted with bypass_diarize
        so the orchestrator can skip the diarizer. Sub-min_bypass noise is
        still dropped."""
        if self._model is None:
            raise RuntimeError("VAD not loaded. Call load() first.")

        model = self._model
        get_speech_timestamps = self._get_speech_timestamps
        self._buffer = bytearray()
        self._speech_active = False
        self._speech_start_byte = 0
        frame_count = 0
        loop = asyncio.get_running_loop()
        max_bytes = MAX_CHUNK_SECONDS * SAMPLE_RATE * 4  # float32

        async for frame in frames:
            self._buffer.extend(frame.pcm)
            frame_count += 1

            if len(self._buffer) >= max_bytes and self._speech_active:
                logger.info("vad.chunk_force_yield", duration_s=MAX_CHUNK_SECONDS)
                chunk = VadChunk(
                    pcm=bytes(self._buffer),
                    bypass_diarize=False,
                    generation=self._generation,
                    ended_at=time.monotonic(),
                )
                self._buffer = bytearray()
                frame_count = 0
                self._end_run()
                model.reset_states()
                yield chunk
                continue

            if frame_count % CHECK_INTERVAL_FRAMES != 0:
                continue

            # Run VAD inference in a thread to avoid blocking the event loop.
            # Copy the buffer so numpy doesn't hold a resize-blocking
            # reference to the mutable bytearray.
            audio = np.frombuffer(self._buffer, dtype=np.float32).copy()
            tensor = torch.from_numpy(audio)

            timestamps = await loop.run_in_executor(
                None,
                lambda t=tensor: get_speech_timestamps(
                    t,
                    model,
                    sampling_rate=SAMPLE_RATE,
                    return_seconds=True,
                ),
            )

            if not timestamps:
                if self._speech_active:
                    maybe = self._yield_for(self._buffer)
                    self._buffer = bytearray()
                    frame_count = 0
                    self._end_run()
                    model.reset_states()
                    if maybe is not None:
                        yield maybe
                elif len(self._buffer) > max_bytes // 2:
                    self._buffer = bytearray()
                    frame_count = 0
                    model.reset_states()
                continue

            if not self._speech_active:
                logger.info("vad.speech_start")
                self._speech_start_byte = int(timestamps[0]["start"] * SAMPLE_RATE) * 4
            self._speech_active = True
            last_end = timestamps[-1]["end"]
            buffer_duration = len(self._buffer) / (SAMPLE_RATE * 4)
            silence_since_last = buffer_duration - last_end

            if silence_since_last >= self._silence_threshold:
                end_byte = int(last_end * SAMPLE_RATE) * 4
                maybe = self._yield_for(self._buffer[:end_byte], tail_seconds=silence_since_last)
                self._buffer = bytearray(self._buffer[end_byte:])
                frame_count = 0
                self._end_run()
                model.reset_states()
                if maybe is not None:
                    yield maybe

        if self._buffer and self._speech_active:
            final = self._yield_for(self._buffer)
            self._buffer = bytearray()
            self._end_run()
            if final is not None:
                yield final

    def _yield_for(self, buf: bytes | bytearray, tail_seconds: float = 0.0) -> VadChunk | None:
        """Decide what to emit for a completed speech buffer (the current run).

        - >= min_chunk_bytes: normal chunk (full diarization)
        - >= min_bypass_bytes: bypass chunk (orchestrator skips diarize)
        - else: pure noise, drop

        `tail_seconds` is audio heard after `buf` ends (the silence that
        closed it), so `ended_at` marks the end of `buf`, not of the buffer.
        """
        chunk_dur = len(buf) / (SAMPLE_RATE * 4)
        ended_at = time.monotonic() - tail_seconds
        if len(buf) >= self._min_chunk_bytes:
            logger.info("vad.chunk_ready", duration_s=round(chunk_dur, 2))
            return VadChunk(
                pcm=bytes(buf), bypass_diarize=False, generation=self._generation, ended_at=ended_at
            )
        if len(buf) >= self._min_bypass_bytes:
            logger.info("vad.chunk_bypass", duration_s=round(chunk_dur, 2))
            return VadChunk(
                pcm=bytes(buf), bypass_diarize=True, generation=self._generation, ended_at=ended_at
            )
        logger.info("vad.chunk_dropped_short", duration_s=round(chunk_dur, 2))
        return None
