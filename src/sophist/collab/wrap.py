"""Session wrap: funny-but-true highlights shown after Stop.

Spec: docs/superpowers/specs/2026-09-29-session-wrap-highlights-design.md.

`WrapTally` keeps running counters while a session is live, so a long
hangout (more lines than the 300-line ring) and a mid-call page reload
both still get a correct card. Memory stays O(speakers) plus a few
bounded candidate lists; nothing is written to disk.

Every highlight carries a receipt: a count, or an exact quote from a real
utterance. Nothing here judges who was right.
"""

from __future__ import annotations

import asyncio
import re
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import structlog

from .ledger import BrainLedger
from .plays import BufferedLine
from .providers import BrainSettings, SettingsError

logger = structlog.get_logger(__name__)

# ── Thresholds (spec §4.1) ─────────────────────────────────────────────────

MIN_SESSION_S = 600
MIN_SPEAKERS = 2
MAX_ROWS = 5

MOST_WORDS_MIN = 500
LONGEST_TURN_MIN_WORDS = 150
MOST_QUESTIONS_MIN = 5
BEST_QUESTION_MIN_WORDS = 100
BEST_QUESTION_WINDOW_S = 600
TOPIC_STARTER_MIN = 2
ICEBREAKER_MIN_GAP_S = 20
SPARKED_LOOKUPS_MIN = 3
NUMBERS_MIN = 8
ACTUALLY_MIN = 8
LINE_PICKED_UP_MIN = 3

TURN_GAP_S = 4.0
RALLY_GAP_S = 8.0
RALLY_MIN_TURNS = 8
RALLY_MARKER_RATIO = 0.3
PEACEMAKER_WINDOW_S = 60.0
ECHO_WINDOW_S = 120.0
ECHO_MIN_WORDS = 8
ECHO_KEEP = 40
QUOTE_MAX = 140
TOPIC_MAX = 40

LOOKUP_SOURCES = frozenset({"notes", "web", "wikipedia"})

# Highlight kinds in priority order (spec §4.3).
PRIORITY = (
    "line_picked_up",
    "best_question",
    "most_words",
    "longest_turn",
    "topic_starter",
    "most_questions",
    "sparked_lookups",
    "icebreaker",
    "numbers",
    "actually",
    "last_word",
)
# Not shown as live prizes: "last word" is whoever just spoke, and the
# picked-up line needs the model after Stop.
LIVE_SKIP = frozenset({"last_word", "line_picked_up"})

# Mirrors web/static/js/logic/transcript.js. Yes/no stay out: as an answer
# they carry meaning.
_FILLER = frozenset({
    "mm", "mmm", "mhm", "mmhm", "mm-hmm", "mhmm", "uh-huh", "uh", "huh", "hm", "hmm",
    "yeah", "yep", "yup", "right", "ok", "okay", "sure", "cool", "nice", "wow",
    "oh", "ah", "so", "true", "exactly", "lol", "haha",
})
_NON_WORD = re.compile(r"[^\w\s'-]")
_ACTUALLY = re.compile(r"\bactually\b", re.IGNORECASE)
_NUMBER = re.compile(
    r"\b\d[\d,.]*%?|\b(?:hundred|thousand|million|billion|trillion|percent|dozen)s?\b",
    re.IGNORECASE,
)
_MARKER = re.compile(r"^\s*(?:no|nah|but|wait)\b|\bthat's not\b|\bthat is not\b|\bi disagree\b", re.IGNORECASE)
_GOOD_SPORT = (
    ("fair point", re.compile(r"\bfair point\b", re.IGNORECASE)),
    ("good point", re.compile(r"\bgood point\b", re.IGNORECASE)),
    ("you're right", re.compile(r"\byou'?re right\b|\byou are right\b", re.IGNORECASE)),
    ("that's true", re.compile(r"\bthat'?s true\b|\bok(?:ay)? true\b", re.IGNORECASE)),
)
_SENTENCE = re.compile(r"[^.!?]*[.!?]+|[^.!?]+$")
_STOP = frozenset(
    ["that", "this", "with", "have", "from", "they", "them", "what", "when", "where", "which", "would", "could", "should", "there", "their", "about", "just", "like", "really", "think", "know", "yeah", "well", "because", "going", "into", "your", "been", "were", "will", "than", "then", "also", "some", "more", "very", "much", "make", "made", "does", "doing", "thing", "things", "kind", "sort", "gonna", "wanna", "the", "and", "but", "for", "you", "are", "not", "was", "yes", "can", "its", "all", "any", "one", "out", "how", "who", "why", "too", "got", "get", "his", "her", "she", "him", "our", "did", "had", "has", "say", "see", "way", "now", "new", "off", "yet"]
)


def is_backchannel(text: str) -> bool:
    words = _NON_WORD.sub(" ", text.lower()).split()
    return 0 < len(words) <= 3 and all(w in _FILLER for w in words)


def _ts(value: str) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _clip(text: str, limit: int = QUOTE_MAX) -> str:
    """Exact prefix of the line, cut at a word boundary. The ellipsis marks
    the cut; the words before it are verbatim."""
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:-")
    return cut + "…"


def _question_sentence(text: str) -> str:
    """The last sentence that ends in '?', verbatim."""
    for match in reversed(_SENTENCE.findall(text)):
        sentence = str(match).strip()
        if sentence.endswith("?"):
            return sentence
    return text.strip()


def _content_words(text: str) -> set[str]:
    return {w for w in _NON_WORD.sub(" ", text.lower()).split() if len(w) >= 3 and w not in _STOP}


# ── Tally state ─────────────────────────────────────────────────────────────


@dataclass(slots=True)
class _Person:
    key: str
    speaker_label: str
    display_name: str
    is_user: bool
    order: int
    words: int = 0
    questions: int = 0
    numbers: int = 0
    actually: int = 0
    topics_started: int = 0
    lookups: int = 0


@dataclass(slots=True)
class _Moment:
    """A quote-bearing record: best question, longest turn, icebreaker…"""

    key: str
    value: float
    seconds: float | None = None
    quote: str | None = None
    utterance_id: str | None = None
    ts: str | None = None


@dataclass(slots=True)
class _Turn:
    key: str
    start: float | None
    end: float | None
    words: int
    first_id: str
    first_ts: str
    first_text: str
    marker: bool


@dataclass(slots=True)
class _OpenQuestion:
    key: str
    utterance_id: str
    quote: str
    ts: str
    at: float | None
    answer_words: int = 0
    last_answer_at: float | None = None


@dataclass(slots=True)
class _Candidate:
    key: str
    utterance_id: str
    quote: str
    ts: str
    at: float
    words: set[str]
    echoes: int = 0


@dataclass(slots=True)
class _Rally:
    a: str
    b: str
    start_seq: int
    end_seq: int
    turns: int
    marker_turns: int
    debate: bool
    topics: list[str] = field(default_factory=list)
    good_sport: dict[tuple[str, str], int] = field(default_factory=dict)
    ended_by: str | None = None
    end_at: float | None = None
    peacemaker: str | None = None

    def fires(self) -> bool:
        if self.turns < RALLY_MIN_TURNS:
            return False
        return self.debate or self.marker_turns / self.turns >= RALLY_MARKER_RATIO


class WrapTally:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._people: dict[str, _Person] = {}
        self._label_to_key: dict[str, str] = {}
        self._seq = 0
        self._seq_by_id: OrderedDict[str, tuple[int, str]] = OrderedDict()
        self._first_ts: str | None = None
        self._first_at: float | None = None
        self._last_at: float | None = None
        self._last_ts: str | None = None
        self._last_any_at: float | None = None
        self._last_word: _Moment | None = None
        self._turn: _Turn | None = None
        self._prev_turn: _Turn | None = None
        self._longest_turn: _Moment | None = None
        self._open_q: _OpenQuestion | None = None
        self._best_q: _Moment | None = None
        self._icebreaker: _Moment | None = None
        self._open_candidates: deque[_Candidate] = deque()
        self._candidates: list[_Candidate] = []
        self._rally: _Rally | None = None
        self._best_rally: _Rally | None = None
        self._topic = ""
        self._mode = ""
        self._topics = 0
        self._play_ids: set[str] = set()
        self._lookups: list[tuple[int, str, str]] = []  # (seq, key, source)

    # ── Feeding ────────────────────────────────────────────────────────────

    def add_line(self, line: BufferedLine, display_name: str) -> None:
        text = line.text.strip()
        if not text:
            return
        key = "__user__" if line.is_user else (line.speaker_label or display_name or line.speaker)
        person = self._person(key, line, display_name)
        at = _ts(line.ts)
        self._seq += 1
        self._seq_by_id[line.id] = (self._seq, key)
        if len(self._seq_by_id) > 4000:
            self._seq_by_id.popitem(last=False)
        if self._first_ts is None:
            self._first_ts, self._first_at = line.ts, at
        if at is not None:
            if self._last_any_at is not None:
                gap = at - self._last_any_at
                if gap >= ICEBREAKER_MIN_GAP_S and (self._icebreaker is None or gap > self._icebreaker.value):
                    self._icebreaker = _Moment(key, gap, gap, _clip(text), line.id, line.ts)
            self._last_any_at = at
            self._last_at, self._last_ts = at, line.ts

        self._count_good_sport(key, text)
        if is_backchannel(text):
            return

        words = len(text.split())
        person.words += words
        person.numbers += len(_NUMBER.findall(text))
        person.actually += len(_ACTUALLY.findall(text))
        is_question = text.rstrip().endswith("?")
        if is_question:
            person.questions += 1
        self._last_word = _Moment(key, 0, quote=_clip(text), utterance_id=line.id, ts=line.ts)

        self._track_question(key, line, text, words, at, is_question)
        self._track_echo(key, line, text, words, at)
        self._track_turn(key, line, text, words, at)

    def add_topic(self, payload: dict[str, Any]) -> None:
        topic = str(payload.get("topic") or "").strip()
        self._mode = str(payload.get("mode") or self._mode)
        if self._rally is not None and self._mode == "debate":
            self._rally.debate = True
        if topic and not self._topics:
            self._topics = 1
        if payload.get("beat_break"):
            self._topics += 1
            anchor = self._seq_by_id.get(str(payload.get("anchor_utterance_id") or ""))
            if anchor is not None:
                self._people[anchor[1]].topics_started += 1
            best = self._best_rally
            now = _ts(str(payload.get("ts") or "")) or self._last_at
            if (
                best is not None and best.ended_by is not None and best.end_at is not None
                and now is not None and 0 <= now - best.end_at <= PEACEMAKER_WINDOW_S
            ):
                best.peacemaker = best.ended_by
        if topic:
            self._topic = topic

    def add_play(self, payload: dict[str, Any]) -> None:
        pid = str(payload.get("id") or "")
        if not pid or pid in self._play_ids:
            return
        self._play_ids.add(pid)
        source = str(payload.get("source") or "")
        if source not in LOOKUP_SOURCES:
            return
        anchor = self._seq_by_id.get(str(payload.get("anchor_utterance_id") or ""))
        if anchor is None:
            return
        seq, key = anchor
        self._people[key].lookups += 1
        self._lookups.append((seq, key, source))

    def rename(self, speaker_label: str, display_name: str) -> None:
        key = self._label_to_key.get(speaker_label)
        if key is not None and display_name:
            self._people[key].display_name = display_name

    # ── Internals ──────────────────────────────────────────────────────────

    def _person(self, key: str, line: BufferedLine, display_name: str) -> _Person:
        person = self._people.get(key)
        if person is None:
            person = _Person(
                key=key,
                speaker_label=line.speaker_label,
                display_name=display_name or line.speaker,
                is_user=line.is_user,
                order=len(self._people),
            )
            self._people[key] = person
        elif display_name:
            person.display_name = display_name
        if line.speaker_label:
            self._label_to_key[line.speaker_label] = key
        return person

    def _count_good_sport(self, key: str, text: str) -> None:
        rally = self._rally
        if rally is None or key not in (rally.a, rally.b):
            return
        for phrase, rx in _GOOD_SPORT:
            n = len(rx.findall(text))
            if n:
                rally.good_sport[(key, phrase)] = rally.good_sport.get((key, phrase), 0) + n

    def _track_question(
        self, key: str, line: BufferedLine, text: str, words: int, at: float | None, is_question: bool
    ) -> None:
        q = self._open_q
        if q is not None:
            expired = at is not None and q.at is not None and at - q.at > BEST_QUESTION_WINDOW_S
            if key == q.key or expired or is_question:
                self._close_question()
            else:
                q.answer_words += words
                q.last_answer_at = at
        if is_question:
            self._open_q = _OpenQuestion(key, line.id, _clip(_question_sentence(text)), line.ts, at)

    def _close_question(self) -> None:
        q = self._open_q
        self._open_q = None
        if q is None or q.answer_words < BEST_QUESTION_MIN_WORDS:
            return
        if self._best_q is None or q.answer_words > self._best_q.value:
            seconds = (
                q.last_answer_at - q.at if q.last_answer_at is not None and q.at is not None else None
            )
            self._best_q = _Moment(q.key, q.answer_words, seconds, q.quote, q.utterance_id, q.ts)

    def _track_echo(self, key: str, line: BufferedLine, text: str, words: int, at: float | None) -> None:
        if at is None:
            return
        while self._open_candidates and at - self._open_candidates[0].at > ECHO_WINDOW_S:
            self._keep_candidate(self._open_candidates.popleft())
        mine = _content_words(text)
        for cand in self._open_candidates:
            if cand.key != key and len(cand.words & mine) >= 2:
                cand.echoes += 1
        if words >= ECHO_MIN_WORDS and mine:
            self._open_candidates.append(_Candidate(key, line.id, _clip(text), line.ts, at, mine))

    def _keep_candidate(self, cand: _Candidate) -> None:
        if cand.echoes <= 0:
            return
        self._candidates.append(cand)
        if len(self._candidates) > ECHO_KEEP * 2:
            self._candidates.sort(key=lambda c: -c.echoes)
            del self._candidates[ECHO_KEEP:]

    def _track_turn(self, key: str, line: BufferedLine, text: str, words: int, at: float | None) -> None:
        marker = bool(_MARKER.search(text))
        turn = self._turn
        continues = (
            turn is not None and turn.key == key
            and (at is None or turn.end is None or at - turn.end < TURN_GAP_S)
        )
        if continues and turn is not None:
            turn.words += words
            turn.end = at if at is not None else turn.end
            turn.marker = turn.marker or marker
            if self._rally is not None:
                self._rally.end_seq = self._seq
            return
        if turn is not None:
            self._end_turn(turn)
        new = _Turn(key, at, at, words, line.id, line.ts, text, marker)
        self._on_turn_start(new)
        self._prev_turn = turn
        self._turn = new

    def _end_turn(self, turn: _Turn) -> None:
        if turn.words < LONGEST_TURN_MIN_WORDS:
            return
        if self._longest_turn is None or turn.words > self._longest_turn.value:
            seconds = turn.end - turn.start if turn.end is not None and turn.start is not None else None
            self._longest_turn = _Moment(turn.key, turn.words, seconds, None, turn.first_id, turn.first_ts)

    def _on_turn_start(self, new: _Turn) -> None:
        prev = self._turn
        gap = (
            new.start - prev.end
            if prev is not None and new.start is not None and prev.end is not None
            else None
        )
        quick = gap is not None and gap < RALLY_GAP_S
        rally = self._rally
        if rally is not None and quick and prev is not None and {prev.key, new.key} == {rally.a, rally.b}:
            rally.turns += 1
            rally.marker_turns += int(new.marker)
            rally.end_seq = self._seq
            rally.debate = rally.debate or self._mode == "debate"
            rally.topics.append(self._topic)
            return
        if rally is not None:
            rally.ended_by = new.key if new.key not in (rally.a, rally.b) else None
            rally.end_at = new.start
            self._end_rally(rally)
        self._rally = None
        if prev is not None and quick and prev.key != new.key:
            self._rally = _Rally(
                a=prev.key,
                b=new.key,
                start_seq=self._seq - 1,
                end_seq=self._seq,
                turns=2,
                marker_turns=int(prev.marker) + int(new.marker),
                debate=self._mode == "debate",
                topics=[self._topic, self._topic],
            )

    def _end_rally(self, rally: _Rally) -> None:
        if not rally.fires():
            return
        if self._best_rally is None or rally.turns > self._best_rally.turns:
            self._best_rally = rally

    # ── Results ────────────────────────────────────────────────────────────

    def finalize(self) -> dict[str, Any] | None:
        """The `collab.wrap` payload (without the model pick), or None when
        the session was too short or one-sided for a card."""
        if self._turn is not None:
            self._end_turn(self._turn)
        self._close_question()
        if self._rally is not None:
            self._end_rally(self._rally)
        for cand in list(self._open_candidates):
            self._keep_candidate(cand)
        self._open_candidates.clear()

        talkers = [p for p in self._people.values() if p.words > 0]
        duration = (
            self._last_at - self._first_at
            if self._last_at is not None and self._first_at is not None
            else 0.0
        )
        if duration < MIN_SESSION_S or len(talkers) < MIN_SPEAKERS:
            return None

        winners = self._winners()
        highlights = [self._highlight(kind, m) for kind, m in select(winners, self._order())]
        return {
            "session_started": self._first_ts,
            "session_ended": self._last_ts,
            "duration_s": round(duration),
            "topics": self._topics,
            "highlights": highlights,
            "disagreement": self._disagreement(),
            "complete": True,
        }

    def pick_candidates(self, n: int = 10) -> list[dict[str, Any]]:
        """Top echo candidates for `line_picked_up`, best first. Call after
        finalize()."""
        ranked = sorted(self._candidates, key=lambda c: (-c.echoes, self._seq_of(c.utterance_id)))
        return [
            {"key": c.key, "utterance_id": c.utterance_id, "quote": c.quote, "ts": c.ts, "echoes": c.echoes}
            for c in ranked[:n]
            if c.echoes >= LINE_PICKED_UP_MIN
        ]

    def line_picked_up(self, candidate: dict[str, Any]) -> dict[str, Any]:
        m = _Moment(
            candidate["key"], candidate["echoes"], None, candidate["quote"], candidate["utterance_id"], candidate["ts"]
        )
        return self._highlight("line_picked_up", m)

    def reselect(self, payload: dict[str, Any], picked: dict[str, Any] | None) -> dict[str, Any]:
        """Payload with `line_picked_up` merged in and rows re-chosen."""
        winners = self._winners()
        if picked is not None:
            winners["line_picked_up"] = _Moment(
                picked["key"], picked["echoes"], None, picked["quote"], picked["utterance_id"], picked["ts"]
            )
        rows = [self._highlight(kind, m) for kind, m in select(winners, self._order())]
        return {**payload, "highlights": rows, "complete": True}

    def _seq_of(self, uid: str) -> int:
        entry = self._seq_by_id.get(uid)
        return entry[0] if entry else 0

    def _order(self) -> dict[str, int]:
        return {k: p.order for k, p in self._people.items()}

    def _top(self, attr: str, minimum: int, keep: str | None = None) -> _Moment | None:
        """Highest count at or above `minimum`. Ties go to `keep` (the live
        holder: you have to beat a prize to take it), else the earlier
        speaker."""
        best: _Person | None = None
        for p in self._people.values():
            v = getattr(p, attr)
            if v >= minimum and (best is None or v > getattr(best, attr)):
                best = p
        held = self._people.get(keep) if keep else None
        if best is not None and held is not None and getattr(held, attr) == getattr(best, attr):
            best = held
        return _Moment(best.key, getattr(best, attr)) if best is not None else None

    def _winners(self, keep: dict[str, str] | None = None) -> dict[str, _Moment]:
        k = keep or {}
        found: dict[str, _Moment | None] = {
            "best_question": self._best_q,
            "most_words": self._top("words", MOST_WORDS_MIN, k.get("most_words")),
            "longest_turn": self._longest_turn,
            "topic_starter": self._top("topics_started", TOPIC_STARTER_MIN, k.get("topic_starter")),
            "most_questions": self._top("questions", MOST_QUESTIONS_MIN, k.get("most_questions")),
            "sparked_lookups": self._top("lookups", SPARKED_LOOKUPS_MIN, k.get("sparked_lookups")),
            "icebreaker": self._icebreaker,
            "numbers": self._top("numbers", NUMBERS_MIN, k.get("numbers")),
            "actually": self._top("actually", ACTUALLY_MIN, k.get("actually")),
            "last_word": self._last_word,
        }
        return {k: m for k, m in found.items() if m is not None}

    def live(self, holders: dict[str, str] | None = None) -> list[dict[str, Any]]:
        """Current prize holders while the call runs (no one-per-person rule,
        no last word, no model pick). Read-only: safe to call after every
        line. `key` matches the UI's beat speaker key; `holders` (kind →
        key) keeps a prize with its holder on a tie."""
        winners = self._winners(holders)
        return [
            {**self._highlight(kind, winners[kind]), "key": winners[kind].key}
            for kind in PRIORITY
            if kind in winners and kind not in LIVE_SKIP
        ]

    def _who(self, key: str) -> dict[str, Any]:
        p = self._people[key]
        return {"speaker_label": p.speaker_label, "display_name": p.display_name, "is_user": p.is_user}

    def _highlight(self, kind: str, m: _Moment) -> dict[str, Any]:
        return {
            "kind": kind,
            **self._who(m.key),
            "value": round(m.value),
            "seconds": round(m.seconds) if m.seconds is not None else None,
            "quote": m.quote,
            "utterance_id": m.utterance_id,
            "ts": m.ts,
        }

    def _disagreement(self) -> dict[str, Any] | None:
        r = self._best_rally
        if r is None:
            return None
        topics = [t for t in r.topics if t]
        topic = topics[len(topics) // 2] if topics else ""
        if len(topic) > TOPIC_MAX:
            topic = topic[:TOPIC_MAX].rsplit(" ", 1)[0] + "…"
        good_sport = None
        if r.good_sport:
            (key, phrase), count = max(r.good_sport.items(), key=lambda kv: kv[1])
            good_sport = {**self._who(key), "phrase": phrase, "count": count}
        receipts = None
        for seq, key, source in self._lookups:
            if r.start_seq <= seq <= r.end_seq and key in (r.a, r.b):
                receipts = {**self._who(key), "source": source}
                break
        return {
            "a": self._who(r.a),
            "b": self._who(r.b),
            "turns": r.turns,
            "topic": topic,
            "good_sport": good_sport,
            "receipts": receipts,
            "peacemaker": self._who(r.peacemaker) if r.peacemaker else None,
        }


def select(winners: dict[str, _Moment], order: dict[str, int]) -> list[tuple[str, _Moment]]:
    """Walk PRIORITY; take a highlight only if its winner has none yet; stop
    at MAX_ROWS (spec §4.3)."""
    taken: set[str] = set()
    rows: list[tuple[str, _Moment]] = []
    for kind in PRIORITY:
        m = winners.get(kind)
        if m is None or m.key in taken:
            continue
        taken.add(m.key)
        rows.append((kind, m))
        if len(rows) >= MAX_ROWS:
            break
    return rows


# ── Model pick: "the line everyone picked up" (spec §4.2) ─────────────────

PICK_TIMEOUT_S = 15.0

_PICK_SYSTEM = (
    "You get numbered lines from a casual conversation between friends. Each "
    "line was echoed by other people afterwards. Pick the one line the rest of "
    "the conversation picked up and built on most: the memorable, quotable one, "
    "not the one that is merely long. Reply with JSON: {\"index\": <number>}."
)
_PICK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"index": {"type": "integer"}},
    "required": ["index"],
}


class WrapPicker:
    """One deep-lane call after Stop. It sees only the numbered quotes (no
    speaker labels, no names) and returns an index, so it can't invent a
    quote. Any failure falls back to the top echo candidate, which is
    itself a counted receipt."""

    def __init__(self, settings: BrainSettings, ledger: BrainLedger) -> None:
        self._settings = settings
        self._ledger = ledger

    async def pick(self, candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not candidates:
            return None
        fallback = candidates[0]
        if len(candidates) == 1:
            return fallback
        try:
            # Refuses a cloud provider without transcript consent; then
            # nothing is sent.
            provider, sel = self._settings.resolve("deep")
        except SettingsError:
            return fallback
        lane = self._settings.lane_config("deep")
        user = "\n".join(f"{i}. {c['quote']}" for i, c in enumerate(candidates))
        try:
            result = await asyncio.wait_for(
                provider.complete_json(
                    model=sel.model,
                    system=_PICK_SYSTEM,
                    user=user,
                    schema=_PICK_SCHEMA,
                    schema_name="wrap_pick",
                    max_tokens=32,
                    temperature=lane.temperature,
                ),
                timeout=PICK_TIMEOUT_S,
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # timeout, provider down: the card still gets the echo winner
            logger.warning("collab.wrap.pick_failed", error=str(e) or type(e).__name__)
            return fallback
        await self._ledger.record(lane="deep", action="wrap", result=result, system=_PICK_SYSTEM, user=user)
        index = (result.data or {}).get("index")
        if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(candidates):
            return candidates[index]
        return fallback
