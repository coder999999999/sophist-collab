"""Fast lane: one small structured call per round.

Each round returns {topic, mode, mode_confidence, beat_break, catchup,
triggers ≤ 2, play | null} in ONE call. The lane publishes `collab.topic`
(and at most one `collab.play`) and hands verified triggers to the deep
lane.

Cadence (docs/sidekick-plan.md §3.1): a round fires when
  - ≥ min_new_words new words arrived since the last round, OR
  - a speaker turn closed (the speaker changed) with a few new words, OR
  - max_interval_seconds passed with any new text.
Silent rounds are skipped. Rounds never overlap: text arriving while a
round is in flight is coalesced into the next one.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from ..config import FastLaneConfig
from .modes import (
    KIND_HELP,
    MODE_FRAGMENTS,
    PlayCooldown,
    allowed_play_kinds,
)
from .plays import SAY_MAX, BufferedLine, FastRound, Play, clip, fast_round_schema, parse_fast_round
from .providers import SettingsError
from .state import ANON_USER_LABEL

if TYPE_CHECKING:
    from .deeplane import DeepLane
    from .goal import Goal, GoalStore
    from .ledger import BrainLedger
    from .providers import BrainSettings
    from .state import BrainState

logger = structlog.get_logger(__name__)

_TICK_SECONDS = 0.25
# A speaker change only closes a "turn" worth a round if it carried at
# least this many new words — backchannels ("yeah", "right") don't count.
_TURN_MIN_WORDS = 6
# ...and only if the last round started at least this long ago. Measured
# live: without it, quick back-and-forth fires a round on nearly every
# line (~1.5 s apart), which keeps the GPU busy for little new signal.
_TURN_MIN_GAP_SECONDS = 6.0
# Mode hysteresis: switching away from an established mode needs this
# much confidence, so the chip doesn't flicker round to round.
_MODE_SWITCH_CONFIDENCE = 0.6


FAST_SYSTEM = """You listen to a live conversation and help the user keep up. Reply with ONE JSON object.

topic: one short sentence naming what is being discussed right now, built only from words in the transcript (shape: "Whether to <decision> <thing they named>" or "<Person>'s view on <thing they named>"). Be concrete: names, numbers, decisions. Never a mode name, never "the speakers are talking".
mode: the register. casual = banter or stories with no claim being argued. debate = people disagree and argue claims, however loosely. interview_candidate = the user is answering interview questions. interview_interviewer = the user is asking them. meeting = agenda, decisions, tickets, action items. support = a customer or account issue. unknown = too little to tell.
mode_confidence: 0 to 1.
beat_break: true only if the NEW lines moved to a clearly different subject than CURRENT TOPIC.
gist: 2-3 points summing up the conversation so far, newest last, each under 14 words, starting with the speaker label exactly as written in the transcript: "Speaker A: thinks you must parent yourself". Say what they claim, ask or decide; no filler, nothing not in the transcript.
open_question: a question someone asked in the transcript that nobody has answered yet, under 14 words, starting with the speaker label exactly as written ("Speaker B: is the lighting real or generated?"); null if none.
catchup: 2-4 short quotes copied word for word from the transcript (5-15 words each, without the [id] or speaker) that recap the last minute.
triggers: 0-2 items from the NEW lines worth looking up: a specific named tool, product, company, person, project, acronym or ticket, or a checkable factual claim. Never generic phrases; [] if none. query = 1-6 search words. quote = the exact words from the line (without the [id] or speaker). anchor_id = that line's id, like u12.
play: usually null. Only when one concrete thing would clearly help the user right now. For ask, point, counter and steelman, text is a line the user could say out loud as-is: first person, in their voice, natural spoken English, under 25 words, no preamble like "You could". Address the other speaker by name where it fits. For fact and remind, text is the fact or the earlier line, under 180 characters. why = the reason this helps now, under 10 words ("he named the risk, not a number"); "" for fact and remind. quote = the exact words it responds to. anchor_id = that line's id.
Copy quotes word for word. Never invent quotes, ids, facts or numbers."""


def build_fast_user_prompt(
    *,
    lines: Sequence[BufferedLine],
    new_from_id: str | None,
    goal: Goal,
    user_name: str,
    current_topic: str | None,
    mode: str,
    mode_source: str,
    sources: Sequence[str],
    allowed_kinds: Sequence[str],
    triggers_allowed: bool,
    recent_play_titles: Sequence[str],
) -> str:
    observer = not any(l.is_user for l in lines)
    parts: list[str] = []
    if observer:
        parts.append(
            f"USER: {user_name}. The user has not spoken yet; they are listening and may jump in. "
            "A question they could ask or a weak spot in someone's claim helps them decide when."
        )
    else:
        parts.append(f"USER: {user_name} (their lines are marked [user]).")
    if goal.text:
        parts.append(f"GOAL: {goal.text}")
    parts.append(f"CURRENT TOPIC: {current_topic or '(none yet)'}")
    if mode_source == "user":
        parts.append(f"MODE: {mode} (set by the user; answer mode={mode}). {MODE_FRAGMENTS.get(mode, '')}")
    else:
        parts.append(f"LAST MODE: {mode}. {MODE_FRAGMENTS.get(mode, '')}")
    if triggers_allowed and sources:
        parts.append(f"TRIGGER SOURCES: {', '.join(sources)} (notes = the user's own notes).")
    else:
        parts.append("TRIGGERS: not this round; triggers must be [].")
    if allowed_kinds:
        parts.append(f"PLAY KINDS ALLOWED: {', '.join(allowed_kinds)}. ({KIND_HELP})")
    else:
        parts.append("PLAY: not this round; play must be null.")
    titles = [t for t in recent_play_titles if t]
    if titles:
        parts.append(
            "CARDS ALREADY SHOWN (our notes to the user, not something anyone said; never quote or repeat them): "
            + " | ".join(titles)
        )
    transcript = []
    for l in lines:
        mark = " [user]" if l.is_user else ""
        new = " <NEW" if new_from_id is not None and l.id == new_from_id else ""
        transcript.append(f"[{l.id}] {l.speaker}{mark}: {l.text}{new}")
    parts.append("TRANSCRIPT (oldest first; lines from <NEW onward are new):\n" + "\n".join(transcript))
    return "\n".join(parts)


class FastLane:
    def __init__(
        self,
        *,
        config: FastLaneConfig,
        settings: BrainSettings,
        ledger: BrainLedger,
        state: BrainState,
        goal_store: GoalStore,
        deep: DeepLane | None,
        sources: Sequence[str],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = config
        self._settings = settings
        self._ledger = ledger
        self._state = state
        self._goal_store = goal_store
        self._deep = deep
        self._sources = list(sources)
        self._clock = clock
        self._cooldown = PlayCooldown(clock)
        self._task: asyncio.Task[None] | None = None
        self._round_lock = asyncio.Lock()
        self._mode = "unknown"
        self._topic: str | None = None
        self._reset_cadence()
        self.rounds_run = 0
        self.rounds_skipped_busy = 0

    # ── Lifecycle ──────────────────────────────────────────────────────────

    def _reset_cadence(self) -> None:
        self._new_words = 0
        self._turn_closed = False
        self._pending_since: float | None = None
        self._last_round_at: float | None = None
        self._last_speaker: str | None = None
        self._new_from_id: str | None = None

    def reset(self) -> None:
        self._reset_cadence()
        self._mode = "unknown"
        self._topic = None
        self._cooldown.reset()

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def busy(self) -> bool:
        return self._round_lock.locked()

    # ── Cadence ────────────────────────────────────────────────────────────

    def note_utterance(self, line: BufferedLine) -> None:
        """Account for a new transcript line (already in BrainState)."""
        now = self._clock()
        words = len(line.text.split())
        if self._pending_since is None:
            self._pending_since = now
            self._new_from_id = line.id
        self._new_words += words
        if self._last_speaker is not None and line.speaker != self._last_speaker:
            self._turn_closed = True
        self._last_speaker = line.speaker

    def should_run(self) -> bool:
        if self._pending_since is None or self._new_words == 0:
            return False
        if self._new_words >= self._cfg.min_new_words:
            return True
        now = self._clock()
        if (
            self._turn_closed
            and self._new_words >= _TURN_MIN_WORDS
            and (self._last_round_at is None or now - self._last_round_at >= _TURN_MIN_GAP_SECONDS)
        ):
            return True
        ref = self._last_round_at if self._last_round_at is not None else self._pending_since
        return now - ref >= self._cfg.max_interval_seconds

    async def maybe_run(self) -> FastRound | None:
        if self.busy or not self.should_run():
            return None
        return await self.run_round()

    async def _loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(_TICK_SECONDS)
                try:
                    await self.maybe_run()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("brain.fast.round_crashed")
        except asyncio.CancelledError:
            raise

    # ── One round ──────────────────────────────────────────────────────────

    def effective_mode(self, goal: Goal) -> tuple[str, str]:
        if goal.mode_override:
            return goal.mode_override, "user"
        return self._mode, "auto"

    async def run_round(self) -> FastRound | None:
        """Run one round now. Returns None when skipped (silent, busy, or
        the call failed)."""
        if self._round_lock.locked():
            self.rounds_skipped_busy += 1
            return None
        async with self._round_lock:
            return await self._run_round_locked()

    async def _run_round_locked(self) -> FastRound | None:
        lines = self._state.recent_lines(self._cfg.buffer_lines)
        if not lines or self._pending_since is None:
            return None
        new_from_id = self._new_from_id
        # Consume the pending text now; anything arriving during the call
        # counts toward the next round.
        self._new_words = 0
        self._turn_closed = False
        self._pending_since = None
        self._new_from_id = None
        self._last_round_at = self._clock()

        goal = self._goal_store.current
        mode, mode_source = self.effective_mode(goal)
        observer = not any(l.is_user for l in lines)
        plays_ok = self._cooldown.allow(mode, goal.chattiness)
        kinds = allowed_play_kinds(mode, observer=observer) if plays_ok else ()
        # Lookups are worth it in any register (a name is a name); only
        # plays wait for a mode. The deep lane's budget is the throttle.
        triggers_ok = bool(self._sources) and self._deep is not None
        sources = self._sources if triggers_ok else []
        recent_titles = self._state.recent_play_titles()

        user = build_fast_user_prompt(
            lines=lines,
            new_from_id=new_from_id,
            goal=goal,
            user_name=ANON_USER_LABEL,
            current_topic=self._topic,
            mode=mode,
            mode_source=mode_source,
            sources=sources,
            allowed_kinds=kinds,
            triggers_allowed=triggers_ok,
            recent_play_titles=recent_titles,
        )
        try:
            provider, sel = self._settings.resolve("fast")
        except SettingsError as e:
            logger.error("brain.fast.lane_unavailable", error=str(e))
            return None
        lane_cfg = self._settings.lane_config("fast")
        result = await provider.complete_json(
            model=sel.model,
            system=FAST_SYSTEM,
            user=user,
            schema=fast_round_schema(self._sources),
            schema_name="fast_round",
            max_tokens=lane_cfg.max_tokens,
            temperature=lane_cfg.temperature,
        )
        await self._ledger.record(lane="fast", action="round", result=result, system=FAST_SYSTEM, user=user)
        self.rounds_run += 1
        if result.data is None:
            return None

        parsed = parse_fast_round(
            result.data,
            lines,
            enabled_sources=sources,
            allowed_kinds=kinds,
            shown_titles=recent_titles,
        )
        if parsed.rejected:
            logger.info("brain.fast.rejected", items=parsed.rejected)

        # Mode: the user's override wins; otherwise switch with hysteresis.
        if mode_source == "user":
            parsed.mode, parsed.mode_confidence = mode, 1.0
        elif parsed.mode != self._mode:
            if self._mode == "unknown" or parsed.mode_confidence >= _MODE_SWITCH_CONFIDENCE:
                self._mode = parsed.mode
            else:
                parsed.mode = self._mode
        if self._topic is None:
            parsed.beat_break = False

        latest = lines[-1]
        if parsed.topic and not topic_grounded(parsed.topic, lines):
            # Small local models echo examples or invent a subject. A topic
            # that shares no content word with the transcript is fabricated.
            logger.info("brain.fast.topic_ungrounded", topic=parsed.topic[:80])
            parsed.topic = ""
        # A point must say something that was said (its label aside).
        parsed.gist = [g for g in parsed.gist if topic_grounded(g.split(": ", 1)[-1], lines)]
        if parsed.open_question and not topic_grounded(parsed.open_question.split(": ", 1)[-1], lines):
            parsed.open_question = None
        if parsed.topic:
            self._topic = parsed.topic
            await self._state.publish_topic(
                {
                    "topic": parsed.topic,
                    "mode": parsed.mode,
                    "mode_confidence": parsed.mode_confidence,
                    "mode_source": mode_source,
                    "beat_break": parsed.beat_break,
                    "catchup": parsed.catchup,
                    "gist": parsed.gist,
                    "open_question": parsed.open_question,
                    "anchor_utterance_id": (new_from_id or latest.id) if parsed.beat_break else latest.id,
                    "latency_ms": round(result.usage.total_ms),
                    "ts": datetime.now(UTC).isoformat(),
                }
            )

        if parsed.play is not None:
            c = parsed.play
            self._cooldown.record()
            await self._state.publish_play(
                Play(
                    id=self._state.next_play_id(),
                    kind=c.kind,
                    title=clip(c.text, SAY_MAX),
                    body=c.why if c.why else (c.text if len(c.text) > SAY_MAX else ""),
                    quote=c.quote,
                    anchor_utterance_id=c.anchor_id,
                    source="model",
                    origin="auto",
                    lane="fast",
                    provider=result.usage.provider,
                    model=result.usage.model,
                    latency_ms=round(result.usage.total_ms),
                    cost_usd=round(result.usage.cost_usd, 6),
                )
            )

        if self._deep is not None:
            for trigger in parsed.triggers:
                self._deep.submit_trigger(trigger)
        return parsed


_TOPIC_STOPWORDS = frozenset(
    "about after again being between could discussing discussion does doing from have into just like "
    "more most other over should some talking that their them then there these they this those "
    "through what when where whether which while with would your".split()
)


def topic_grounded(topic: str, lines: Sequence[Any]) -> bool:
    """True when the topic shares at least one content word with the lines.

    Content words are 4+ letter tokens that are not stopwords; a light
    suffix strip lets "migrating" match "migration". Topics with no content
    words at all are allowed through (nothing to check).
    """

    def stems(text: str) -> set[str]:
        out: set[str] = set()
        for tok in re.findall(r"[a-z0-9]+", text.lower()):
            if len(tok) < 4 or tok in _TOPIC_STOPWORDS:
                continue
            out.add(tok[:5])
        return out

    wanted = stems(topic)
    if not wanted:
        return True
    have: set[str] = set()
    for line in lines:
        have |= stems(str(getattr(line, "text", "")))
        have |= stems(str(getattr(line, "speaker", "")))
    return bool(wanted & have)
