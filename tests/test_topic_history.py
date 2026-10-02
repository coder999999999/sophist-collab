"""BrainState.topics: the session's topic lines, for the recap's "Before:" row."""

from __future__ import annotations

from typing import Any

from sophist.collab.state import TOPIC_HISTORY, BrainState
from sophist.event_bus import EventBus


def _topic(text: str, *, beat_break: bool = False, anchor: str = "u1", ts: str = "t") -> dict[str, Any]:
    return {"topic": text, "beat_break": beat_break, "anchor_utterance_id": anchor, "ts": ts, "gist": ["x"]}


async def test_new_subject_appends_and_rewords_do_not() -> None:
    state = BrainState(EventBus())
    await state.publish_topic(_topic("Greetings", anchor="u1", ts="t1"))
    # Settling redraft (text changes, no beat break): a correction, so the
    # first entry is rewritten in place and keeps its start time.
    await state.publish_topic(_topic("Atlas migration plan", anchor="u3", ts="t2"))
    # Same text again (every round republishes it): nothing new.
    await state.publish_topic(_topic("Atlas migration plan", anchor="u5", ts="t3"))
    await state.publish_topic(_topic("Rollback on Friday", beat_break=True, anchor="u9", ts="t4"))

    assert state.topics == [
        {"topic": "Atlas migration plan", "ts": "t1", "anchor_utterance_id": "u1", "beat_break": False},
        {"topic": "Rollback on Friday", "ts": "t4", "anchor_utterance_id": "u9", "beat_break": True},
    ]


async def test_beat_break_with_same_text_is_not_a_new_entry() -> None:
    state = BrainState(EventBus())
    await state.publish_topic(_topic("Atlas"))
    await state.publish_topic(_topic("Atlas", beat_break=True, anchor="u4"))
    assert [t["topic"] for t in state.topics] == ["Atlas"]


async def test_history_is_capped_and_cleared_with_the_session() -> None:
    state = BrainState(EventBus())
    for i in range(TOPIC_HISTORY + 5):
        await state.publish_topic(_topic(f"subject {i}", beat_break=True, anchor=f"u{i}"))
    assert len(state.topics) == TOPIC_HISTORY
    assert state.topics[-1]["topic"] == f"subject {TOPIC_HISTORY + 4}"
    state.clear()
    assert state.topics == []


async def test_entries_are_copies_not_the_live_payload() -> None:
    state = BrainState(EventBus())
    await state.publish_topic(_topic("Atlas"))
    state.topic["topic"] = "mutated"  # type: ignore[index]
    assert state.topics[0]["topic"] == "Atlas"
