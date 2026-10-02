"""Discord names must come from when the words were spoken, not from when the
GPU got around to the chunk. A line finished at t=103 and processed at t=106
belongs to whoever talked at t≈100-103, even if someone else is talking now."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from sophist.capture import vad as vad_mod
from sophist.capture.vad import SAMPLE_RATE, VadSegmenter
from sophist.config import Config, DiscordConfig
from sophist.diarization.base import DiarizationResult, SpeakerSegment
from sophist.diarization.speaker_registry import SpeakerRegistry
from sophist.event_bus import EventBus, Topics
from sophist.integrations.discord_rpc import DiscordRPCClient, DiscordVoiceMember
from sophist.orchestrator import CaptureOrchestrator
from sophist.transcription.base import TranscriptSegment

NOW = 106.0  # processing time: bob is mid-sentence


class _Diarizer:
    def __init__(self, segments: list[SpeakerSegment]) -> None:
        self.segments = segments

    async def diarize(self, pcm_bytes: bytes, sample_rate: int = 16000) -> DiarizationResult:
        return DiarizationResult(segments=self.segments, embeddings={})


class _Transcriber:
    async def transcribe(self, pcm_bytes: bytes, sample_rate: int = 16000) -> list[TranscriptSegment]:
        n = len(pcm_bytes) // 4
        return [TranscriptSegment(text=f"words spoken for {n} samples", start_seconds=0.0, end_seconds=1.0)]


def _rpc(history: list[list[Any]], monkeypatch: pytest.MonkeyPatch) -> DiscordRPCClient:
    rpc = DiscordRPCClient(config=DiscordConfig(enabled=True), bus=SimpleNamespace())  # type: ignore[arg-type]
    rpc.connected = True
    rpc.current_channel_id = "chan"
    rpc.members = {
        "alice": DiscordVoiceMember(user_id="alice", username="Alice"),
        "bob": DiscordVoiceMember(user_id="bob", username="Bob"),
    }
    rpc._speaking_history = history
    monkeypatch.setattr(rpc, "_now", lambda: NOW)
    return rpc


def _orch(rpc: DiscordRPCClient, segments: list[SpeakerSegment], bus: EventBus) -> CaptureOrchestrator:
    ctx = SimpleNamespace(
        bus=bus,
        config=Config(diarization={"backend": "sortformer"}),
        diarizer=_Diarizer(segments),
        transcriber=_Transcriber(),
        embedder=None,
        speaker_registry=SpeakerRegistry(),
        discord_rpc=rpc,
        turn_aggregator=None,
        collab_pipeline=None,
        metrics=None,
    )
    return CaptureOrchestrator(ctx)  # type: ignore[arg-type]


def _pcm(seconds: float) -> bytes:
    return np.full(int(SAMPLE_RATE * seconds), 0.1, dtype=np.float32).tobytes()


async def _names(bus: EventBus, run: Any) -> list[str]:
    q = await bus.open_queue([Topics.TRANSCRIPT_UTTERANCE])
    await run()
    out = []
    while not q.empty():
        out.append(q.get_nowait().payload["display_name"])
    return out


@pytest.fixture(autouse=True)
def _late_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    monkeypatch.setattr(time, "monotonic", lambda: NOW)


async def test_bypass_chunk_named_by_when_it_was_spoken(monkeypatch: pytest.MonkeyPatch) -> None:
    # Alice 100-103, Bob answers at 103.5 and is still talking at "now".
    rpc = _rpc([[100.0, 103.0, "alice"], [103.5, None, "bob"]], monkeypatch)
    bus = EventBus()
    orch = _orch(rpc, [], bus)
    assert await _names(bus, lambda: orch._process_bypass(_pcm(3.0), ended_at=103.0)) == ["Alice"]


async def test_segments_named_by_their_position_in_the_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    # 6 s chunk ending at 106: Alice for its first 3 s, Bob for the last 3 s.
    rpc = _rpc([[100.0, 103.0, "alice"], [103.0, 106.0, "bob"]], monkeypatch)
    bus = EventBus()
    segs = [
        SpeakerSegment(speaker_label="Speaker_A", start_seconds=0.0, end_seconds=3.0),
        # Different length so the fake transcript isn't deduped.
        SpeakerSegment(speaker_label="Speaker_B", start_seconds=3.0, end_seconds=5.5),
    ]
    orch = _orch(rpc, segs, bus)
    assert await _names(bus, lambda: orch._process_chunk(_pcm(6.0), ended_at=106.0)) == ["Alice", "Bob"]


def test_single_speaker_check_uses_chunk_end(monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = _rpc([[100.0, 103.0, "alice"], [103.5, None, "bob"]], monkeypatch)
    orch = _orch(rpc, [], EventBus())
    assert orch._discord_single_speaker(_pcm(3.0), ended_at=103.0) is True
    # Judged ~1.5 s late the same chunk looks like Alice-and-Bob.
    assert orch._discord_single_speaker(_pcm(3.0), ended_at=104.5) is False


def test_vad_chunk_end_excludes_trailing_silence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vad_mod.time, "monotonic", lambda: 200.0)
    seg = VadSegmenter(min_chunk_seconds=1.0)
    chunk = seg._yield_for(_pcm(2.0), tail_seconds=0.9)
    assert chunk is not None
    assert chunk.ended_at == pytest.approx(199.1)


def test_lit_during_lists_bursts_in_the_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    # Alice talks 98-104, Bob blinks 101-101.7, Bob again from 105 (after the chunk).
    rpc = _rpc([[98.0, 104.0, "alice"], [101.0, 101.7, "bob"], [105.0, None, "bob"]], monkeypatch)
    assert rpc.lit_during(104.0, 5.0) == ["Alice 5.00/6.00s", "Bob 0.70/0.70s"]
    # A burst still open at the window end is marked "+".
    assert rpc.lit_during(106.0, 2.0) == ["Bob 1.00/1.00+s"]


def test_own_speaking_ignored_for_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    # Bob talks 100-106 while we ("me") say "yeah" 102-104 into our mic.
    # Loopback never carries our voice: still one speaker, and it's Bob.
    rpc = _rpc([[100.0, 106.0, "bob"], [102.0, 104.0, "me"]], monkeypatch)
    rpc.self_user_id = "me"
    orch = _orch(rpc, [], EventBus())
    assert orch._discord_single_speaker(_pcm(6.0), ended_at=106.0) is True
    member = rpc.speaker_during(104.0, window_duration_seconds=2.0)
    assert member is not None and member.user_id == "bob"
    assert rpc.lit_during(106.0, 6.0) == ["Bob 6.00/6.00s"]
