"""Lines Discord couldn't name when they were said get the name later.

Someone already talking when Sophist connects has no SPEAKING_START yet,
so their first lines go out as a voice-matched "Speaker A". Once Discord
names a line in the same voice, the earlier lines are merged into that
Discord identity (`speaker.merged`) and later fallback lines use it too.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import numpy as np
import pytest

from sophist.collab.state import BrainState
from sophist.diarization.base import DiarizationResult, SpeakerSegment
from sophist.diarization.speaker_registry import USER_LABEL, SpeakerRegistry
from sophist.diarization.unnamed_voices import UnnamedVoices
from sophist.event_bus import EventBus, Topics
from sophist.integrations.discord_rpc import DiscordVoiceMember
from sophist.orchestrator import CaptureOrchestrator

SY = DiscordVoiceMember(user_id="7", username="sy", global_name="Sy")
SY_VOICE = np.array([1.0, 0.1, 0.0], dtype=np.float32)
OTHER_VOICE = np.array([0.0, 0.1, 1.0], dtype=np.float32)


def _ctx(backend: str = "pyannote") -> SimpleNamespace:
    rpc = SimpleNamespace(is_active=lambda: True, mode="auto", speaker_during=lambda *a, **k: None)
    return SimpleNamespace(
        bus=SimpleNamespace(publish=AsyncMock()),
        config=SimpleNamespace(diarization=SimpleNamespace(backend=backend)),
        discord_rpc=rpc,
        speaker_registry=SpeakerRegistry(),
        transcriber=SimpleNamespace(
            transcribe=AsyncMock(
                return_value=[SimpleNamespace(text="switched models twice since then")]
            )
        ),
        embedder=SimpleNamespace(embed=AsyncMock(return_value=SY_VOICE)),
        diarizer=None,
        turn_aggregator=None,
        metrics=None,
    )


def _pcm(seconds: float = 3.0) -> bytes:
    return np.zeros(int(seconds * 16000), dtype=np.float32).tobytes()


def _published(ctx: SimpleNamespace, topic: str) -> list[dict[str, Any]]:
    return [c.args[1] for c in ctx.bus.publish.await_args_list if c.args[0] == topic]


@pytest.mark.asyncio
async def test_unnamed_voice_takes_the_discord_name_once_discord_names_it() -> None:
    ctx = _ctx()
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]

    await orch._process_bypass(_pcm())  # Discord: nobody covers it
    first = _published(ctx, Topics.TRANSCRIPT_UTTERANCE)[-1]
    assert first["speaker_label"] == "Speaker_A"

    ctx.discord_rpc.speaker_during = lambda *a, **k: SY
    await orch._process_bypass(_pcm())  # same voice, now named
    merged = _published(ctx, Topics.SPEAKER_MERGED)
    assert merged == [{"src_label": "Speaker_A", "dst_label": "Discord_7", "dst_display": "Sy"}]

    # A later line Discord misses again, in the same voice, keeps the name.
    ctx.discord_rpc.speaker_during = lambda *a, **k: None
    await orch._process_bypass(_pcm())
    last = _published(ctx, Topics.TRANSCRIPT_UTTERANCE)[-1]
    assert (last["speaker_label"], last["display_name"]) == ("Discord_7", "Sy")


@pytest.mark.asyncio
async def test_a_different_voice_is_not_renamed() -> None:
    ctx = _ctx()
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    ctx.embedder.embed = AsyncMock(return_value=OTHER_VOICE)
    await orch._process_bypass(_pcm())  # an unnamed voice: Speaker_A

    ctx.embedder.embed = AsyncMock(return_value=SY_VOICE)
    ctx.discord_rpc.speaker_during = lambda *a, **k: SY
    await orch._process_bypass(_pcm())
    assert _published(ctx, Topics.SPEAKER_MERGED) == []


@pytest.mark.asyncio
async def test_sortformer_label_is_matched_without_embeddings() -> None:
    ctx = _ctx(backend="sortformer")
    ctx.embedder = None
    seg = SpeakerSegment(speaker_label="Speaker_A", start_seconds=0.0, end_seconds=3.0)
    ctx.diarizer = SimpleNamespace(
        diarize=AsyncMock(return_value=DiarizationResult(segments=[seg], embeddings={}))
    )
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]

    await orch._process_bypass(_pcm())
    ctx.discord_rpc.speaker_during = lambda *a, **k: SY
    await orch._process_bypass(_pcm())
    merged = _published(ctx, Topics.SPEAKER_MERGED)
    assert [m["src_label"] for m in merged] == ["Speaker_A"]
    assert ctx.speaker_registry.observe_external("Speaker_A") == "Discord_7"


def test_unnamed_voices_skip_names_and_age_out() -> None:
    now = [0.0]
    voices = UnnamedVoices(clock=lambda: now[0], ttl_seconds=120.0)
    for label in ("Speaker_A", USER_LABEL, "Discord_unknown", "Discord_9"):
        voices.note(label)
    assert voices.pending() == ["Speaker_A"]
    now[0] = 121.0
    assert voices.pending() == []


def test_brain_state_merge_moves_lines_and_pseudonym() -> None:
    state = BrainState(EventBus())
    state.add_utterance(
        {
            "id": "u1",
            "speaker_label": "Speaker_A",
            "display_name": "Speaker_A",
            "text": "already talking",
        }
    )
    state.merge_speaker("Speaker_A", "Discord_7", "Sy")
    state.add_utterance(
        {"id": "u2", "speaker_label": "Discord_7", "display_name": "Sy", "text": "still me"}
    )
    assert [(line.speaker, line.speaker_label) for line in state.lines] == [
        ("Speaker A", "Discord_7"),
        ("Speaker A", "Discord_7"),
    ]
    assert state.speaker_map() == {"Speaker A": "Discord_7"}
    assert state.utterances[0]["display_name"] == "Sy"
