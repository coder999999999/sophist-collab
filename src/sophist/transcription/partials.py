"""Streaming partial transcripts (WP7): `transcript.partial` while someone talks.

Approach: re-run the already-loaded final transcriber (Parakeet, ~90 ms per
call on a 4090 per docs/stt-eval.md) on the VAD's growing in-progress speech
buffer every `transcription.partial_interval_ms`. No second model, no new
dependencies. Why not Nemotron Speech Streaming: see docs/realtime-speech.md.

Priority rules. Partials are cosmetic; final utterances are not:
- A tick is skipped (not queued) whenever other GPU work is in flight: a
  final chunk being diarized/transcribed on any stream, a local LLM round,
  or another stream's partial. `skipped_busy` counts these.
- A partial never takes the orchestrator's chunk semaphore, so a final chunk
  never waits for a permit behind a partial. (It can still share the GPU
  with one ~0.1 s ONNX call that already started.)
- A partial whose speech run closed while it was being transcribed is
  dropped, so a stale live line never appears after the final utterance.

Event order per stream (payload frozen in docs/sidekick-contract.md):
    partial "so what" -> partial "so what if we" -> utterance(s) -> partial ""
The empty partial is published once the closed chunk's final utterances are
out (`chunk_done`), or on the next tick when the VAD dropped the run as noise.
It is skipped when a newer run already owns the live line.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, Protocol

import structlog

from ..event_bus import Topics

if TYPE_CHECKING:
    from ..capture.vad import InProgressSpeech
    from ..event_bus import EventBus
    from .base import Transcriber

logger = structlog.get_logger(__name__)

PartialStream = Literal["loopback", "mic", "bot"]

# Don't transcribe less than this much in-progress speech: sub-half-second
# snapshots are mostly onset noise and produce junk one-word partials.
MIN_PARTIAL_SPEECH_SECONDS = 0.5


class InProgressSource(Protocol):
    """What the partial loop needs from a VAD (VadSegmenter implements it)."""

    @property
    def generation(self) -> int: ...

    def in_progress(self) -> InProgressSpeech | None: ...


class PartialGate:
    """Process-wide "is the GPU busy?" check shared by every stream's
    partial loop. At most one partial transcribe runs at a time."""

    def __init__(self, other_gpu_work: Callable[[], bool]) -> None:
        self._other_gpu_work = other_gpu_work
        self._partial_running = False

    def try_acquire(self) -> bool:
        if self._partial_running or self._other_gpu_work():
            return False
        self._partial_running = True
        return True

    def release(self) -> None:
        self._partial_running = False


class PartialStreamer:
    """Partial-transcript loop for one audio stream."""

    def __init__(
        self,
        *,
        bus: EventBus,
        transcriber: Transcriber,
        vad: InProgressSource,
        stream: PartialStream,
        is_user: bool,
        gate: PartialGate,
        interval_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._bus = bus
        self._transcriber = transcriber
        self._vad = vad
        self.stream = stream
        self._is_user = is_user
        self._gate = gate
        self._interval = interval_seconds
        self._clock = clock
        # Generation of the speech run whose partial is on screen, or None.
        self._live_gen: int | None = None
        self._last_text = ""
        # Runs the VAD closed into chunks whose finals aren't published yet.
        self._pending_finals: set[int] = set()
        self.ticks_run = 0
        self.skipped_busy = 0
        self._skips_at_first = 0  # skipped_busy when the last run's first partial went out
        self.partials_published = 0
        self.last_call_ms: float | None = None

    # ── Loop ───────────────────────────────────────────────────────────────

    async def run(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._interval)
                try:
                    await self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("partials.tick_failed", stream=self.stream)
        except asyncio.CancelledError:
            raise

    async def tick(self) -> bool:
        """One partial attempt. Returns True when a partial was published."""
        await self._clear_if_dropped()
        snap = self._vad.in_progress()
        if snap is None or snap.seconds < MIN_PARTIAL_SPEECH_SECONDS:
            return False
        if not self._gate.try_acquire():
            self.skipped_busy += 1
            return False
        try:
            t0 = self._clock()
            segments = await self._transcriber.transcribe(snap.pcm)
            self.last_call_ms = (self._clock() - t0) * 1000.0
            self.ticks_run += 1
        finally:
            self._gate.release()
        if self._vad.generation != snap.generation:
            # The run closed while we transcribed; its final is on the way.
            return False
        text = " ".join(s.text.strip() for s in segments).strip()
        if not text or text == self._last_text:
            return False
        if self._live_gen != snap.generation:
            # First live line of this speech run: how long the talker had been
            # going, and how many ticks we skipped for busier GPU work first.
            logger.info(
                "partials.first",
                stream=self.stream,
                speech_s=round(snap.seconds, 2),
                call_ms=round(self.last_call_ms or 0.0),
                skipped_busy=self.skipped_busy - self._skips_at_first,
            )
            self._skips_at_first = self.skipped_busy
        self._live_gen = snap.generation
        self._last_text = text
        self.partials_published += 1
        await self._publish(text)
        return True

    # ── Chunk lifecycle hooks (called by the orchestrator) ─────────────────

    def chunk_closed(self, generation: int) -> None:
        """The VAD yielded a chunk for `generation`; its final is pending.
        Synchronous: call it in the VAD loop right when the chunk arrives."""
        self._pending_finals.add(generation)

    async def chunk_done(self, generation: int) -> None:
        """The chunk's final utterances (if any) are published. Clear the
        live line unless a newer speech run already replaced it."""
        self._pending_finals.discard(generation)
        if self._live_gen is not None and self._live_gen <= generation:
            await self.clear()

    async def clear(self) -> None:
        if self._live_gen is None:
            return
        self._live_gen = None
        self._last_text = ""
        await self._publish("")

    async def _clear_if_dropped(self) -> None:
        """A run that ended without a chunk (VAD dropped it as noise) never
        gets chunk_done; clear its live line here."""
        live = self._live_gen
        if live is not None and self._vad.generation > live and live not in self._pending_finals:
            await self.clear()

    async def _publish(self, text: str) -> None:
        await self._bus.publish(
            Topics.TRANSCRIPT_PARTIAL,
            {
                "stream": self.stream,
                "text": text,
                "is_user": self._is_user,
                "ts": datetime.now(UTC).isoformat(),
            },
        )
