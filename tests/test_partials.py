"""Streaming partials (WP7): VAD in-progress buffer, publish/clear order,
skip-when-busy, and the brain never quoting partials. No GPU, no silero."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import numpy as np
from brain_fakes import ScriptedProvider, fast_reply, make_pipeline, utt

from sophist.capture.base import AudioFrame
from sophist.capture.vad import SAMPLE_RATE, InProgressSpeech, VadChunk, VadSegmenter
from sophist.config import Config
from sophist.event_bus import EventBus, Topics
from sophist.orchestrator import CaptureOrchestrator
from sophist.transcription.base import TranscriptSegment
from sophist.transcription.partials import PartialGate, PartialStreamer

FRAME = int(SAMPLE_RATE * 0.02)


# ── Fakes ───────────────────────────────────────────────────────────────────


class _FakeSilero:
    def reset_states(self) -> None:
        return None


def _energy_timestamps(tensor: Any, model: Any, sampling_rate: int, return_seconds: bool) -> list[dict[str, float]]:
    """Stand-in for silero: any 20 ms frame with non-zero samples is speech."""
    audio = tensor.numpy()
    n = audio.size // FRAME
    active = [bool(np.any(audio[i * FRAME : (i + 1) * FRAME])) for i in range(n)]
    out: list[dict[str, float]] = []
    start: int | None = None
    for i, a in enumerate([*active, False]):
        if a and start is None:
            start = i
        elif not a and start is not None:
            out.append({"start": start * 0.02, "end": i * 0.02})
            start = None
    return out


def _fake_vad(**kw: Any) -> VadSegmenter:
    vad = VadSegmenter(**kw)
    vad._model = _FakeSilero()
    vad._get_speech_timestamps = _energy_timestamps
    return vad


def _frames(*spans: tuple[float, float]) -> list[AudioFrame]:
    """(seconds, amplitude) spans rendered as 20 ms frames."""
    out: list[AudioFrame] = []
    t = 0.0
    for seconds, amp in spans:
        for _ in range(round(seconds / 0.02)):
            pcm = np.full(FRAME, amp, dtype=np.float32).tobytes()
            out.append(AudioFrame(pcm=pcm, sample_rate=SAMPLE_RATE, channels=1, timestamp_seconds=t))
            t += 0.02
    return out


class _FakeTranscriber:
    backend_name = "fake"

    def __init__(self, text: str = "so what if we do a canary", gate: asyncio.Event | None = None) -> None:
        self.text = text
        self.calls: list[int] = []
        self.gate = gate

    async def transcribe(self, pcm_bytes: bytes, sample_rate: int = 16000) -> list[TranscriptSegment]:
        self.calls.append(len(pcm_bytes))
        if self.gate is not None:
            await self.gate.wait()
        return [TranscriptSegment(text=self.text, start_seconds=0.0, end_seconds=1.0)]


class _FakeVadState:
    """Minimal InProgressSource the tests can drive by hand."""

    def __init__(self) -> None:
        self.generation = 0
        self.pcm: bytes | None = None

    def speak(self, seconds: float) -> None:
        self.pcm = np.full(int(SAMPLE_RATE * seconds), 0.1, dtype=np.float32).tobytes()

    def end_run(self) -> None:
        self.pcm = None
        self.generation += 1

    def in_progress(self) -> InProgressSpeech | None:
        if self.pcm is None:
            return None
        return InProgressSpeech(generation=self.generation, pcm=self.pcm)


async def _partial_queue(bus: EventBus) -> asyncio.Queue[Any]:
    return await bus.open_queue([Topics.TRANSCRIPT_PARTIAL, Topics.TRANSCRIPT_UTTERANCE])


def _drain(queue: asyncio.Queue[Any]) -> list[tuple[str, dict[str, Any]]]:
    out = []
    while not queue.empty():
        ev = queue.get_nowait()
        out.append((ev.topic, ev.payload))
    return out


def _streamer(
    bus: EventBus,
    vad: Any,
    transcriber: Any,
    *,
    busy: bool = False,
    stream: str = "loopback",
) -> PartialStreamer:
    return PartialStreamer(
        bus=bus,
        transcriber=transcriber,
        vad=vad,
        stream=stream,  # type: ignore[arg-type]
        is_user=stream == "mic",
        gate=PartialGate(lambda: busy),
        interval_seconds=0.6,
    )


# ── VAD in-progress buffer ──────────────────────────────────────────────────


async def test_vad_exposes_in_progress_speech_and_bumps_generation() -> None:
    vad = _fake_vad(silence_threshold_seconds=0.8, min_chunk_seconds=1.0, min_bypass_seconds=0.3)
    snapshots: list[InProgressSpeech | None] = []

    async def feed() -> AsyncIterator[AudioFrame]:
        for f in _frames((1.0, 0.0), (2.0, 0.1), (1.5, 0.0)):
            snapshots.append(vad.in_progress())
            yield f

    assert vad.in_progress() is None
    assert vad.generation == 0
    chunks: list[VadChunk] = []
    async for chunk in vad.segment(feed()):
        # The run is closed before the consumer sees the chunk.
        assert vad.in_progress() is None
        assert not vad.speech_active
        chunks.append(chunk)

    assert len(chunks) == 1
    assert chunks[0].generation == 0
    assert vad.generation == 1

    live = [s for s in snapshots if s is not None]
    assert live, "speech in progress should be visible before the chunk closes"
    assert all(s.generation == 0 for s in live)
    # Snapshot starts 0.25 s before the detected onset (1.0 s), not at the
    # start of the silence-padded buffer.
    first = live[0]
    audio = np.frombuffer(first.pcm, dtype=np.float32)
    lead_silence = np.argmax(audio != 0) / SAMPLE_RATE
    assert abs(lead_silence - 0.25) < 0.021
    # And it grows while speech continues.
    assert max(s.seconds for s in live) > first.seconds


async def test_vad_generation_advances_when_short_run_is_dropped() -> None:
    vad = _fake_vad(silence_threshold_seconds=0.8, min_chunk_seconds=3.0, min_bypass_seconds=2.0)
    seen_gen: list[int] = []

    async def feed() -> AsyncIterator[AudioFrame]:
        for f in _frames((0.5, 0.0), (0.5, 0.1), (1.5, 0.0)):
            if vad.in_progress() is not None:
                seen_gen.append(vad.generation)
            yield f

    chunks = [c async for c in vad.segment(feed())]
    assert chunks == []  # 1 s buffered (0.5 s speech) < min_bypass: dropped as noise
    assert seen_gen and set(seen_gen) == {0}
    assert vad.generation == 1


# ── PartialStreamer ────────────────────────────────────────────────────────


async def test_partial_published_then_cleared_after_final() -> None:
    bus = EventBus()
    q = await _partial_queue(bus)
    vad = _FakeVadState()
    tr = _FakeTranscriber()
    s = _streamer(bus, vad, tr, stream="mic")

    vad.speak(0.3)
    assert await s.tick() is False  # below MIN_PARTIAL_SPEECH_SECONDS
    assert tr.calls == []

    vad.speak(1.2)
    assert await s.tick() is True
    assert await s.tick() is False  # same text again: not republished

    vad.end_run()
    s.chunk_closed(0)
    await s.tick()  # the chunk's final is pending: live line stays
    await bus.publish(Topics.TRANSCRIPT_UTTERANCE, {"id": "u1", "text": "final"})
    await s.chunk_done(0)

    events = _drain(q)
    assert [(t, p.get("text")) for t, p in events] == [
        (Topics.TRANSCRIPT_PARTIAL, "so what if we do a canary"),
        (Topics.TRANSCRIPT_UTTERANCE, "final"),
        (Topics.TRANSCRIPT_PARTIAL, ""),
    ]
    first = events[0][1]
    assert set(first) == {"stream", "text", "is_user", "ts"}
    assert first["stream"] == "mic" and first["is_user"] is True


async def test_skip_tick_when_gpu_busy() -> None:
    bus = EventBus()
    q = await _partial_queue(bus)
    vad = _FakeVadState()
    tr = _FakeTranscriber()
    s = _streamer(bus, vad, tr, busy=True)
    vad.speak(2.0)
    assert await s.tick() is False
    assert tr.calls == []
    assert s.skipped_busy == 1
    assert _drain(q) == []


async def test_only_one_partial_transcribe_at_a_time_across_streams() -> None:
    bus = EventBus()
    gate = PartialGate(lambda: False)
    release = asyncio.Event()
    slow = _FakeTranscriber(gate=release)
    v1, v2 = _FakeVadState(), _FakeVadState()
    v1.speak(1.0)
    v2.speak(1.0)
    s1 = PartialStreamer(bus=bus, transcriber=slow, vad=v1, stream="loopback", is_user=False, gate=gate, interval_seconds=0.6)
    s2 = PartialStreamer(bus=bus, transcriber=slow, vad=v2, stream="mic", is_user=True, gate=gate, interval_seconds=0.6)
    t1 = asyncio.create_task(s1.tick())
    await asyncio.sleep(0)
    assert await s2.tick() is False
    assert s2.skipped_busy == 1
    release.set()
    assert await t1 is True


async def test_stale_partial_dropped_when_run_closes_mid_transcribe() -> None:
    bus = EventBus()
    q = await _partial_queue(bus)
    vad = _FakeVadState()
    release = asyncio.Event()
    s = _streamer(bus, vad, _FakeTranscriber(gate=release))
    vad.speak(1.0)
    task = asyncio.create_task(s.tick())
    await asyncio.sleep(0)
    vad.end_run()  # chunk closed while the partial was on the GPU
    release.set()
    assert await task is False
    assert _drain(q) == []


async def test_newer_run_keeps_live_line_when_older_final_lands() -> None:
    bus = EventBus()
    q = await _partial_queue(bus)
    vad = _FakeVadState()
    tr = _FakeTranscriber()
    s = _streamer(bus, vad, tr)
    vad.speak(1.0)
    await s.tick()
    vad.end_run()
    s.chunk_closed(0)
    vad.speak(1.0)
    tr.text = "and the next sentence starts"
    await s.tick()  # gen 1 now owns the live line
    await s.chunk_done(0)  # gen 0's final landed late
    texts = [p["text"] for _, p in _drain(q)]
    assert texts == ["so what if we do a canary", "and the next sentence starts"]


async def test_dropped_run_is_cleared_on_next_tick() -> None:
    bus = EventBus()
    q = await _partial_queue(bus)
    vad = _FakeVadState()
    s = _streamer(bus, vad, _FakeTranscriber())
    vad.speak(1.0)
    await s.tick()
    vad.end_run()  # VAD dropped it as noise: no chunk, no chunk_done
    await s.tick()
    assert [p["text"] for _, p in _drain(q)] == ["so what if we do a canary", ""]


# ── Orchestrator wiring ────────────────────────────────────────────────────


def _mic_ctx(bus: EventBus, transcriber: Any) -> SimpleNamespace:
    from sophist.diarization.speaker_registry import USER_LABEL, SpeakerRegistry

    reg = SpeakerRegistry()
    reg.rename(USER_LABEL, "You")
    return SimpleNamespace(
        bus=bus,
        config=Config(transcription={"partials": True, "partial_interval_ms": 600}),
        speaker_registry=reg,
        transcriber=transcriber,
        embedder=None,
        turn_aggregator=None,
        collab_pipeline=None,
        metrics=None,
    )


async def test_orchestrator_publishes_final_before_clearing_partial() -> None:
    bus = EventBus()
    q = await _partial_queue(bus)
    tr = _FakeTranscriber(text="this is what the user said into their mic")
    ctx = _mic_ctx(bus, tr)
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    orch._sem = asyncio.Semaphore(2)
    vad = _FakeVadState()
    streamer = _streamer(bus, vad, tr, stream="mic")
    orch._partials["mic"] = streamer

    vad.speak(1.0)
    await streamer.tick()
    vad.end_run()
    chunk = VadChunk(pcm=np.zeros(SAMPLE_RATE, dtype=np.float32).tobytes(), generation=0)
    task = orch._spawn_chunk(chunk, "mic")
    assert orch._other_gpu_work() is True  # final in flight -> partials yield
    await task
    assert orch._other_gpu_work() is False

    topics = [(t, p.get("text")) for t, p in _drain(q)]
    assert topics[0][0] == Topics.TRANSCRIPT_PARTIAL and topics[0][1]
    assert topics[1] == (Topics.TRANSCRIPT_UTTERANCE, "this is what the user said into their mic")
    assert topics[2] == (Topics.TRANSCRIPT_PARTIAL, "")


async def test_orchestrator_yields_to_local_llm_round() -> None:
    bus = EventBus()
    ctx = _mic_ctx(bus, _FakeTranscriber())
    fast = SimpleNamespace(busy=True)
    deep = SimpleNamespace(busy=False)
    settings = SimpleNamespace(
        selections={"fast": SimpleNamespace(provider="ollama"), "deep": SimpleNamespace(provider="ollama")}
    )
    ctx.collab_pipeline = SimpleNamespace(fast=fast, deep=deep, settings=settings)
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    assert orch._other_gpu_work() is True
    settings.selections["fast"] = SimpleNamespace(provider="openrouter")  # cloud: not our GPU
    assert orch._other_gpu_work() is False


def test_partials_config_defaults_off() -> None:
    cfg = Config()
    assert cfg.transcription.partials is False
    assert cfg.transcription.partial_interval_ms == 600


# ── Brain never quotes partials ─────────────────────────────────────────────


async def test_brain_ignores_partials_for_quotes() -> None:
    provider = ScriptedProvider()
    partial_text = "we lost thirty percent of users last quarter"
    provider.default = fast_reply(
        play={"kind": "fact", "text": "You could check the churn number", "quote": partial_text, "anchor_id": "u1"}
    )
    bus = EventBus()
    p = make_pipeline(provider, bus=bus)
    await p.open()
    try:
        await bus.publish(
            Topics.TRANSCRIPT_PARTIAL,
            {"stream": "loopback", "text": partial_text, "is_user": False, "ts": "2026-09-16T12:00:00+00:00"},
        )
        await bus.publish(
            Topics.TRANSCRIPT_UTTERANCE,
            utt("u1", "Alice", "we tested rollback on staging last week and it took four minutes end to end"),
        )
        for _ in range(20):
            if p.state.lines:
                break
            await asyncio.sleep(0.01)
        assert [line.text for line in p.state.lines] == [
            "we tested rollback on staging last week and it took four minutes end to end"
        ]
        p.fast._mode = "meeting"
        parsed = await p.fast.run_round()
        assert parsed is not None and parsed.play is None
        assert any("fabricated_quote" in r for r in parsed.rejected)
    finally:
        await p.close()
