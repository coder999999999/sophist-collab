"""Shared brain state: ring buffers for reconnect + id counters.

The UI rebuilds itself from GET /api/state plus these rings, so they hold
exactly the payloads that went out on the bus.

`lines` (BufferedLine) is what the brain — every prompt, local or cloud —
actually reads. Real names never reach it: speakers are relabelled "You" /
"Speaker A" / "Speaker B" (stable per speaker_label, for the length of one
capture session) before a line is buffered. `utterances` keeps the raw
payload, real display name included, for the UI's own transcript pane.
"""

from __future__ import annotations

import itertools
import string
from collections import deque
from typing import Any

from ..event_bus import EventBus, Topics
from .plays import BufferedLine, Play

UTTERANCE_RING = 300
PLAY_RING = 200
GATE_RING = 100
# Topic lines kept for the recap's "Before:" row; far more than one call has.
TOPIC_HISTORY = 50

ANON_USER_LABEL = "You"
# Card kinds whose body is something we found out (not something we
# suggested the user say). These feed back into the fast-lane prompt.
_FACT_KINDS = frozenset({"fact", "check", "explain", "answer"})


def _pseudonym(index: int) -> str:
    """0, 1, ..., 25, 26, 27 -> "Speaker A", ..., "Speaker Z", "Speaker AA", ..."""
    letters = ""
    n = index
    while True:
        n, rem = divmod(n, 26)
        letters = string.ascii_uppercase[rem] + letters
        if n == 0:
            return f"Speaker {letters}"
        n -= 1


class BrainState:
    def __init__(self, bus: EventBus, user_display_name: str = "You") -> None:
        self._bus = bus
        self.user_display_name = user_display_name
        self.utterances: deque[dict[str, Any]] = deque(maxlen=UTTERANCE_RING)
        self.lines: deque[BufferedLine] = deque(maxlen=UTTERANCE_RING)
        self.plays: deque[dict[str, Any]] = deque(maxlen=PLAY_RING)
        self.topic: dict[str, Any] | None = None
        # One entry per subject this session, oldest first (record_topic).
        self.topics: list[dict[str, Any]] = []
        self.gate_log: deque[dict[str, Any]] = deque(maxlen=GATE_RING)
        self.capture: dict[str, Any] = {"state": "stopped"}
        self._play_ids = itertools.count(1)
        self._request_ids = itertools.count(1)
        self._pseudonyms: dict[str, str] = {}
        self._next_pseudonym = itertools.count()

    def clear(self) -> None:
        """New capture session: forget the previous conversation. Id
        counters keep counting so ids never repeat within a process."""
        self.utterances.clear()
        self.lines.clear()
        self.plays.clear()
        self.gate_log.clear()
        self.topic = None
        self.topics = []
        self._pseudonyms.clear()
        self._next_pseudonym = itertools.count()

    def _anon_speaker(self, speaker_label: str, fallback_key: str, is_user: bool) -> str:
        if is_user:
            return ANON_USER_LABEL
        key = speaker_label or fallback_key
        pseudonym = self._pseudonyms.get(key)
        if pseudonym is None:
            pseudonym = _pseudonym(next(self._next_pseudonym))
            self._pseudonyms[key] = pseudonym
        return pseudonym

    def add_utterance(self, payload: dict[str, Any]) -> BufferedLine | None:
        line = BufferedLine.from_payload(payload, self.user_display_name)
        if line is None:
            return None
        self.utterances.append(dict(payload))
        speaker = self._anon_speaker(line.speaker_label, line.speaker, line.is_user)
        if speaker != line.speaker:
            line = BufferedLine(
                id=line.id,
                speaker=speaker,
                text=line.text,
                ts=line.ts,
                is_user=line.is_user,
                speaker_label=line.speaker_label,
            )
        self.lines.append(line)
        return line

    def rename_speaker(self, speaker_label: str, display_name: str) -> None:
        """A `speaker.renamed` event only corrects the UI's own transcript
        pane (built from `utterances`, untouched here) and, when the new
        name matches the local user's, reclassifies past lines as the
        user's own voice. It never puts the real name into `lines`."""
        if not speaker_label:
            return
        is_user = display_name == self.user_display_name
        for i, line in enumerate(self.lines):
            if line.speaker_label == speaker_label:
                self.lines[i] = BufferedLine(
                    id=line.id,
                    speaker=self._anon_speaker(speaker_label, line.speaker, is_user or line.is_user),
                    text=line.text,
                    ts=line.ts,
                    is_user=is_user or line.is_user,
                    speaker_label=line.speaker_label,
                )

    def merge_speaker(self, src_label: str, dst_label: str, dst_display: str = "") -> None:
        """`speaker.merged`: lines said by `src_label` were `dst_label`
        all along. The brain then sees one speaker, under dst's pseudonym
        (or src's, if dst has none yet), and the speaker map points that
        pseudonym at dst. The raw utterances (the UI's reconnect state)
        take dst's label and name."""
        if not src_label or not dst_label or src_label == dst_label:
            return
        for u in self.utterances:
            if u.get("speaker_label") == src_label:
                u["speaker_label"] = dst_label
                if dst_display:
                    u["display_name"] = dst_display
        src_pseudonym = self._pseudonyms.pop(src_label, None)
        if src_pseudonym is not None and dst_label not in self._pseudonyms:
            self._pseudonyms[dst_label] = src_pseudonym
        for i, line in enumerate(self.lines):
            if line.speaker_label == src_label:
                self.lines[i] = BufferedLine(
                    id=line.id,
                    speaker=self._anon_speaker(dst_label, line.speaker, line.is_user),
                    text=line.text,
                    ts=line.ts,
                    is_user=line.is_user,
                    speaker_label=dst_label,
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

    def recent_fact_bodies(self, n: int = 4, each: int = 220) -> list[str]:
        """What the deep lane already found out ("title: body"), newest
        last, so the fast lane can build on a lookup instead of asking
        "what is X" about something we just explained."""
        out: list[str] = []
        for p in reversed(self.plays):
            if p.get("kind") not in _FACT_KINDS:
                continue
            title = " ".join(str(p.get("title") or "").split())
            body = " ".join(str(p.get("body") or "").split())
            if not title or not body:
                continue
            out.append(f"{title}: {body}"[:each])
            if len(out) == n:
                break
        out.reverse()
        return out

    def next_play_id(self) -> str:
        return f"p{next(self._play_ids)}"

    def next_request_id(self) -> str:
        return f"r{next(self._request_ids)}"

    async def publish_play(self, play: Play) -> dict[str, Any]:
        # Titles and bodies can name "Speaker A"; ship the map with the card
        # so the UI can resolve it even before the next topic update.
        payload = {**play.to_payload(), "speakers": self.speaker_map()}
        self.plays.append(payload)
        await self._bus.publish(Topics.COLLAB_PLAY, payload)
        return payload

    def speaker_map(self) -> dict[str, str]:
        """Pseudonym -> speaker_label, so the UI (never the brain) can put
        real names back on "Speaker A" in quotes and gist points."""
        return {pseudonym: label for label, pseudonym in self._pseudonyms.items()}

    async def publish_gate(self, payload: dict[str, Any]) -> None:
        self.gate_log.append(payload)
        await self._bus.publish(Topics.BRAIN_GATE, payload)

    async def publish_topic(self, payload: dict[str, Any]) -> None:
        payload = {**payload, "speakers": self.speaker_map()}
        self.topic = payload
        self.record_topic(payload)
        await self._bus.publish(Topics.COLLAB_TOPIC, payload)

    def record_topic(self, payload: dict[str, Any]) -> None:
        """Every round republishes the topic; only a new subject (a beat
        break with new text) adds an entry. New text without a beat break
        is the opening draft being corrected, so it rewrites the last
        entry and keeps its start time. web/static/js/logic/topics.js
        applies the same rule to live events."""
        text = str(payload.get("topic") or "")
        if not text:
            return
        last = self.topics[-1] if self.topics else None
        if last is not None and last["topic"] == text:
            return
        if last is not None and not payload.get("beat_break"):
            last["topic"] = text
            return
        self.topics.append(
            {
                "topic": text,
                "ts": payload.get("ts"),
                "anchor_utterance_id": payload.get("anchor_utterance_id"),
                "beat_break": bool(payload.get("beat_break")),
            }
        )
        del self.topics[:-TOPIC_HISTORY]
