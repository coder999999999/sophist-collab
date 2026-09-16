"""Shared brain state: ring buffers for reconnect + id counters.

The UI rebuilds itself from GET /api/state plus these rings, so they hold
exactly the payloads that went out on the bus.
"""

from __future__ import annotations

import itertools
from collections import deque
from typing import Any

from ..event_bus import EventBus, Topics
from .plays import BufferedLine, Play

UTTERANCE_RING = 300
PLAY_RING = 200


class BrainState:
    def __init__(self, bus: EventBus, user_display_name: str = "You") -> None:
        self._bus = bus
        self.user_display_name = user_display_name
        self.utterances: deque[dict[str, Any]] = deque(maxlen=UTTERANCE_RING)
        self.lines: deque[BufferedLine] = deque(maxlen=UTTERANCE_RING)
        self.plays: deque[dict[str, Any]] = deque(maxlen=PLAY_RING)
        self.topic: dict[str, Any] | None = None
        self.capture: dict[str, Any] = {"state": "stopped"}
        self._play_ids = itertools.count(1)
        self._request_ids = itertools.count(1)

    def clear(self) -> None:
        """New capture session: forget the previous conversation. Id
        counters keep counting so ids never repeat within a process."""
        self.utterances.clear()
        self.lines.clear()
        self.plays.clear()
        self.topic = None

    def add_utterance(self, payload: dict[str, Any]) -> BufferedLine | None:
        line = BufferedLine.from_payload(payload, self.user_display_name)
        if line is None:
            return None
        self.utterances.append(dict(payload))
        self.lines.append(line)
        return line

    def rename_speaker(self, speaker_label: str, display_name: str) -> None:
        if not speaker_label:
            return
        for i, line in enumerate(self.lines):
            if line.speaker_label == speaker_label:
                self.lines[i] = BufferedLine(
                    id=line.id,
                    speaker=display_name,
                    text=line.text,
                    ts=line.ts,
                    is_user=line.is_user,
                    speaker_label=line.speaker_label,
                )

    def line(self, utterance_id: str | None) -> BufferedLine | None:
        if not utterance_id:
            return None
        for line in reversed(self.lines):
            if line.id == utterance_id:
                return line
        return None

    def recent_lines(self, n: int) -> list[BufferedLine]:
        if n <= 0:
            return []
        return list(self.lines)[-n:]

    def lines_around(self, utterance_id: str, before: int = 12, after: int = 3) -> list[BufferedLine]:
        lines = list(self.lines)
        for i, line in enumerate(lines):
            if line.id == utterance_id:
                return lines[max(0, i - before) : i + after + 1]
        return []

    def find_play(self, play_id: str) -> dict[str, Any] | None:
        for p in reversed(self.plays):
            if p.get("id") == play_id:
                return p
        return None

    def recent_play_titles(self, n: int = 5) -> list[str]:
        return [str(p.get("title") or "") for p in list(self.plays)[-n:]]

    def next_play_id(self) -> str:
        return f"p{next(self._play_ids)}"

    def next_request_id(self) -> str:
        return f"r{next(self._request_ids)}"

    async def publish_play(self, play: Play) -> dict[str, Any]:
        payload = play.to_payload()
        self.plays.append(payload)
        await self._bus.publish(Topics.COLLAB_PLAY, payload)
        return payload

    async def publish_topic(self, payload: dict[str, Any]) -> None:
        self.topic = payload
        await self._bus.publish(Topics.COLLAB_TOPIC, payload)
