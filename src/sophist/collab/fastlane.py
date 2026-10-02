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
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from ..config import FastLaneConfig, JevGateConfig
from . import gate as gate_mod
from .modes import (
    DEFAULT_TONE,
    KIND_HELP,
    MODE_FRAGMENTS,
    TONE_FRAGMENTS,
    PlayCooldown,
    allowed_play_kinds,
)
from .gate import GateDecision
from .lexicon import RoomLexicon, heard_terms
from .plays import SAY_MAX, BufferedLine, FastRound, Play, Trigger, clip, fast_round_schema, parse_fast_round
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
# Same idea for tone: a room that has been dry stays dry until the model
# is sure it turned earnest, so plays don't lurch between registers.
_TONE_SWITCH_CONFIDENCE = 0.6
# Room names offered per round: only those that sound like something in
# the buffer, so the list stays short and every entry is relevant.
_ROOM_TERMS_MAX = 12


FAST_SYSTEM = """You listen to a live conversation and help the user keep up. Reply with ONE JSON object.

Voice for anything the user could say (play): you are a quick, warm friend leaning over to whisper, not a facilitator. Match the room: write every play in the TONE given below (it is either what you detected last round or what the user pinned); if people are joking and telling stories, be light and funny; if they are arguing, be sharp; save the serious register for when the room is serious. Plain spoken words, no corporate or HR phrasing. Never assign work, ask who owns something, or push for a decision unless someone in the call already raised it.
Use what you know. When someone names a show, game, product, company, place or public figure, assume you know it and bring that knowledge: a question should be the one an insider would ask, never "what is X" or "what's that about". Use ROOM NOTES and ALREADY LOOKED UP the same way. What must stay verbatim from the transcript is narrower: quotes, ids, and anything you attribute to a speaker.

topic: one short sentence naming what is being discussed right now, built only from words in the transcript or their known spelling from ROOM NAMES (shape: "Whether to <decision> <thing they named>" or "<speaker label>'s view on <thing they named>", with the label written in full exactly as in the transcript: "Speaker D's view on ...", never "D's view"). Be concrete: names, numbers, decisions. Never a mode name, never "the speakers are talking".
mode: the register. casual = hanging out: banter, stories, plans made loosely, nobody arguing a claim (the default for friends talking, even when they touch on work). debate = people disagree and argue claims, however loosely. interview_candidate = the user is answering interview questions. interview_interviewer = the user is asking them. meeting = someone is visibly running one: an agenda, going round the room, explicit action items or tickets; friends who drift into planning are still casual. support = a customer or account issue. unknown = too little to tell.
mode_confidence: 0 to 1.
tone: how the room is talking right now, from the NEW lines: straight = plain and earnest; playful = joking, teasing, riffing; dry = deadpan or sarcastic; sharp = pointed, arguing, blunt. Read it from how people speak, not from the subject (a joke about a deploy is playful).
tone_confidence: 0 to 1.
beat_break: true only if the NEW lines moved to a clearly different subject than CURRENT TOPIC.
gist: 2-3 points summing up the conversation so far, newest last, each under 14 words, starting with the speaker label exactly as written in the transcript: "Speaker A: thinks you must parent yourself". Say what they claim, ask or decide; no filler, nothing not in the transcript.
open_question: a question someone asked in the transcript that nobody has answered yet, under 14 words, starting with the speaker label exactly as written ("Speaker B: is the lighting real or generated?"); null if none.
catchup: 2-4 short quotes copied word for word from the transcript (5-15 words each, without the [id] or speaker) that recap the last minute.
triggers: 0-2 items from the NEW lines that deserve a lookup card; most rounds have none and [] is the normal answer. All three must hold: (1) it is one specific thing identified by name (a product, tool, company, organisation, person, place, event, standard or ticket) or a checkable factual claim (a number, date, record or statistic); (2) someone in the call might not know it or might want it checked; (3) the conversation is about it, not a joke or passing aside. Skip household names nobody needs explained (Google, Amazon, AWS, PayPal, Elon Musk, Mars, OnlyFans), descriptions instead of names ("green screen background changing", "the MLB guy"), and words that look misheard or make no sense in context. query = the thing's name plus what to find out, 1-6 words. quote = the exact words from the line (without the [id] or speaker). anchor_id = that line's id, like u12.
play: usually null. Only when one concrete thing would clearly help the user right now. For ask, point, counter and steelman, text is a line the user could say out loud as-is: first person, in their voice, natural spoken English, under 25 words, no preamble like "You could". Address the other speaker by name where it fits. For fact and remind, text is the fact or the earlier line, under 180 characters. why = the reason this helps now, under 10 words ("he named the risk, not a number"); "" for fact and remind. quote = the exact words it responds to. anchor_id = that line's id.
notes: your running room notes, one short paragraph under 280 characters: who these people are to each other, what keeps coming up, and what you know about the names they drop (e.g. "Hell's Kitchen = Ramsay's cooking competition; Speaker A watches with their sister"). Start from ROOM NOTES, add what is new, drop what stopped mattering. "" only if there is nothing to note yet.
Copy quotes word for word. Never invent quotes, ids, or numbers, and never put words in a speaker's mouth."""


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
    gate_notes: Sequence[str] = (),
    recent_facts: Sequence[str] = (),
    room_notes: str = "",
    tone: str = DEFAULT_TONE,
    tone_source: str = "auto",
    room_terms: Sequence[str] = (),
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
    if room_terms:
        parts.append(
            "ROOM NAMES (names this room uses, from its Discord server and the user's glossary; "
            "each sounds like a word in the transcript). Speech-to-text mishears names it doesn't "
            "know, e.g. \"cloud\" for \"Claude\". Where a transcript word sounds like one of these "
            "and the sentence is about that name, write the known spelling in topic, gist, notes, "
            "queries and plays; quotes stay word for word: " + ", ".join(room_terms)
        )
    if room_notes:
        parts.append(f"ROOM NOTES (yours, from earlier rounds; carry them forward in notes): {room_notes}")
    if recent_facts:
        parts.append(
            "ALREADY LOOKED UP (build on these; don't repeat them as facts or ask what they are):\n"
            + "\n".join(f"- {f}" for f in recent_facts)
        )
    if mode_source == "user":
        parts.append(f"MODE: {mode} (set by the user; answer mode={mode}). {MODE_FRAGMENTS.get(mode, '')}")
    else:
        parts.append(f"LAST MODE: {mode}. {MODE_FRAGMENTS.get(mode, '')}")
    fragment = TONE_FRAGMENTS.get(tone, TONE_FRAGMENTS[DEFAULT_TONE])
    if tone_source == "user":
        parts.append(f"TONE: {tone} (pinned by the user; answer tone={tone}). {fragment}")
    else:
        parts.append(f"LAST TONE: {tone}. {fragment}")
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
    parts.extend(gate_notes)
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
        gate_config: JevGateConfig | None = None,
        lexicon: RoomLexicon | None = None,
    ) -> None:
        self._cfg = config
        self._lexicon = lexicon or RoomLexicon()
        self._gate_cfg = gate_config or JevGateConfig()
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
        # Rolling room notes the model rewrites each round (plays.NOTES_MAX).
        self._notes = ""
        self._tone = DEFAULT_TONE
        self._reset_cadence()
        self._reset_gate()
        self.rounds_run = 0
        self.rounds_skipped_busy = 0
        # Rounds where the Jev gate found nothing to write (no text call).
        self.rounds_gated = 0

    # ── Lifecycle ──────────────────────────────────────────────────────────

    def _reset_cadence(self) -> None:
        self._new_words = 0
        self._turn_closed = False
        self._pending_since: float | None = None
        self._last_round_at: float | None = None
        self._last_speaker: str | None = None
        self._new_from_id: str | None = None

    def _reset_gate(self) -> None:
        self._fired_terms: set[str] = set()
        self._gate_trace: dict[str, Any] = {}
        self._last_topic_at: float | None = None
        self._first_topic_at: float | None = None
        self._last_text_at: float | None = None

    def set_sources(self, sources: Sequence[str]) -> None:
        """Settings → Lookups changed which sources exist; next round uses them."""
        self._sources = list(sources)

    def reset(self) -> None:
        self._reset_cadence()
        self._reset_gate()
        self._mode = "unknown"
        self._topic = None
        self._notes = ""
        self._tone = DEFAULT_TONE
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
        now = self._clock()
        if self._last_round_at is None:
            # First round of the session: wait for enough to go on.
            return (
                self._new_words >= self._cfg.warmup_words
                or now - self._pending_since >= self._cfg.warmup_seconds
            )
        if self._new_words >= self._cfg.min_new_words:
            return True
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

    def effective_tone(self, goal: Goal) -> tuple[str, str]:
        if goal.tone_override:
            return goal.tone_override, "user"
        return self._tone, "auto"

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
        tone, tone_source = self.effective_tone(goal)
        observer = not any(l.is_user for l in lines)
        plays_ok = self._cooldown.allow(mode, goal.chattiness)
        kinds = allowed_play_kinds(mode, observer=observer) if plays_ok else ()
        # Lookups are worth it in any register (a name is a name); only
        # plays wait for a mode. The deep lane's budget is the throttle.
        triggers_ok = bool(self._sources) and self._deep is not None
        sources = self._sources if triggers_ok else []
        recent_titles = self._state.recent_play_titles()
        now = self._last_round_at
        room_terms = heard_terms(self._lexicon.terms(), " ".join(l.text for l in lines))[:_ROOM_TERMS_MAX]

        decision: GateDecision | None = None
        need_topic = True
        # The first topic is a draft for a while: later rounds, with more
        # of the call heard, may rewrite it without a beat break.
        settling = self._first_topic_at is not None and now - self._first_topic_at < self._cfg.topic_settle_seconds
        gate_notes: list[str] = []
        if self._settings.gate_active():
            decision = await self._run_gate(
                lines,
                new_from_id,
                mode=mode,
                mode_source=mode_source,
                observer=observer,
                plays_ok=plays_ok,
                sources=sources,
            )
        if decision is not None:
            if mode_source == "auto" and decision.mode is not None:
                self._switch_mode(decision.mode, decision.mode_confidence)
                mode = self._mode
            gcfg = self._gate_cfg
            gap_ok = self._last_topic_at is None or now - self._last_topic_at >= self._cfg.min_topic_gap_seconds
            need_topic = (
                self._topic is None
                or settling
                or (decision.beat_break_score > gcfg.beat_break_threshold and gap_ok)
            )
            lookup = triggers_ok and bool(decision.lookups)
            refresh = self._last_text_at is None or now - self._last_text_at >= gcfg.refresh_seconds
            await self._publish_gate(
                decision,
                mode=mode,
                gap_ok=gap_ok,
                wrote={
                    "topic": need_topic,
                    "lookup": lookup,
                    "play": bool(decision.play_kind),
                    "refresh": refresh,
                },
            )
            if not (need_topic or lookup or decision.play_kind or refresh):
                self.rounds_gated += 1
                await self._republish_mode(mode, decision.mode_confidence, mode_source)
                return FastRound(
                    topic="",
                    mode=mode,
                    mode_confidence=decision.mode_confidence,
                    beat_break=False,
                    catchup=[],
                    triggers=[],
                    play=None,
                )
            kinds = (decision.play_kind,) if decision.play_kind else ()
            triggers_ok = lookup
            if lookup:
                sources = [decision.source] if decision.source else sources
                picks = ", ".join(
                    f"{g.line_id} ({'; '.join(g.terms) or 'factual claim'})" for g in decision.lookups
                )
                gate_notes.append(f"LOOK UP ONLY from these lines: {picks}.")
            else:
                sources = []
            if decision.play_kind:
                gate_notes.append(f"PLAY: one {decision.play_kind} play responding to line {decision.play_line_id}.")
            if not need_topic:
                gate_notes.append("TOPIC: unchanged; repeat CURRENT TOPIC and set beat_break false.")
            elif settling:
                gate_notes.append(
                    "TOPIC: CURRENT TOPIC is a first draft from the opening seconds; "
                    "write it again from all the lines so far and set beat_break false."
                )
            elif self._topic is not None:
                # Written from the whole buffer, the topic names the old
                # subject that still fills it, and the change shows up 10-30
                # lines late. Told where the new subject starts, it is named
                # within 0-2 lines at most changes (topic_quality.py: 62-71%
                # of lines with a correct topic vs 59-63%).
                gate_notes.append(
                    "TOPIC: the speakers just moved to a different subject in the lines from <NEW onward; "
                    "name that new subject as a whole, not CURRENT TOPIC and not a single remark."
                )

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
            gate_notes=gate_notes,
            recent_facts=self._state.recent_fact_bodies(),
            room_notes=self._notes,
            tone=tone,
            tone_source=tone_source,
            room_terms=room_terms,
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
        self._last_text_at = now

        parsed = parse_fast_round(
            result.data,
            lines,
            enabled_sources=sources,
            allowed_kinds=kinds,
            shown_titles=recent_titles,
        )
        if parsed.rejected:
            logger.info("brain.fast.rejected", items=parsed.rejected)
        if parsed.notes:
            # The model rewrites the whole paragraph each round; an empty
            # reply keeps the last one rather than wiping it.
            self._notes = parsed.notes

        # Mode: the user's override wins; otherwise switch with hysteresis.
        if mode_source == "user":
            parsed.mode, parsed.mode_confidence = mode, 1.0
        elif decision is not None:
            # The gate owns the mode (already switched above).
            parsed.mode = mode
            if decision.mode is not None:
                parsed.mode_confidence = decision.mode_confidence
        else:
            self._switch_mode(parsed.mode, parsed.mode_confidence)
            parsed.mode = self._mode
        # Tone: the user's pin wins; otherwise switch with hysteresis.
        if tone_source == "user":
            parsed.tone, parsed.tone_confidence = tone, 1.0
        else:
            self._switch_tone(parsed.tone, parsed.tone_confidence)
            parsed.tone = self._tone
        if decision is not None:
            # The gate owns topic changes and lookups; the text model only
            # writes what the gate asked for.
            if not need_topic:
                parsed.topic = self._topic or ""
            # Redrafting the opening topic is a correction, not a new beat.
            parsed.beat_break = need_topic and not settling
            picked = {g.line_id for g in decision.lookups}
            parsed.triggers = [t for t in parsed.triggers if t.anchor_id in picked]
        elif settling:
            parsed.beat_break = False
        elif self._topic is not None and parsed.topic and parsed.topic != self._topic:
            # The topic line moves only on a beat break, and at most once per
            # min_topic_gap_seconds; otherwise every round rewords it.
            gap_ok = self._last_topic_at is None or now - self._last_topic_at >= self._cfg.min_topic_gap_seconds
            if not (parsed.beat_break and gap_ok):
                parsed.topic = self._topic
        if self._topic is None or (parsed.topic or self._topic) == self._topic:
            parsed.beat_break = False
        parsed.triggers = self._screen_triggers(parsed, lines, new_from_id)
        if decision is not None:
            # Asked and answered: don't put these names to Jev again, even
            # if the text model wrote no trigger for them.
            self._fired_terms.update(t.lower() for g in decision.lookups for t in g.terms)

        latest = lines[-1]
        # The UI maps "Speaker D" to a real name; a bare "D's" it can't.
        labels = {l.speaker for l in lines}
        parsed.topic = restore_speaker_labels(parsed.topic, labels)
        parsed.gist = [restore_speaker_labels(g, labels) for g in parsed.gist]
        if parsed.open_question:
            parsed.open_question = restore_speaker_labels(parsed.open_question, labels)
        if parsed.topic and not topic_grounded(parsed.topic, lines, room_terms):
            # Small local models echo examples or invent a subject. A topic
            # that shares no content word with the transcript is fabricated.
            logger.info("brain.fast.topic_ungrounded", topic=parsed.topic[:80])
            parsed.topic = ""
        # A point must say something that was said (its label aside).
        parsed.gist = [g for g in parsed.gist if topic_grounded(g.split(": ", 1)[-1], lines, room_terms)]
        if parsed.open_question and not topic_grounded(
            parsed.open_question.split(": ", 1)[-1], lines, room_terms
        ):
            parsed.open_question = None
        if (
            parsed.topic
            and self._topic
            and parsed.topic != self._topic
            and not settling
            and same_subject(parsed.topic, self._topic)
        ):
            # A reworded line for the same subject ("NIL money" -> "NIL
            # earnings") is not a topic change: keep the line, no divider,
            # and don't spend the topic gap on it. A draft may be reworded.
            logger.info("brain.fast.topic_same_subject", old=self._topic[:80], new=parsed.topic[:80])
            parsed.topic = self._topic
            parsed.beat_break = False
        if parsed.topic:
            if parsed.topic != self._topic:
                self._last_topic_at = now
            if self._first_topic_at is None:
                self._first_topic_at = now
            self._topic = parsed.topic
            await self._state.publish_topic(
                {
                    "topic": parsed.topic,
                    "mode": parsed.mode,
                    "mode_confidence": parsed.mode_confidence,
                    "mode_source": mode_source,
                    "tone": parsed.tone,
                    "tone_confidence": parsed.tone_confidence,
                    "tone_source": tone_source,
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

    # ── Gate (WP11) ────────────────────────────────────────────────────────

    def _screen_triggers(
        self, parsed: FastRound, lines: Sequence[BufferedLine], new_from_id: str | None
    ) -> list[Trigger]:
        """Code checks the prompt only asks for. A trigger must quote a NEW
        line (measured: the model anchored 55 of 66 on old lines, re-asking
        the same thing every round), a lookup must quote a name, and it must
        name something not already said earlier in the buffer or looked up
        this session."""
        ids = [l.id for l in lines]
        start = ids.index(new_from_id) if new_from_id in ids else len(ids) - 1
        new_ids = set(ids[start:])
        said_before = " ".join(l.text for l in lines[:start]).lower()
        kept: list[Trigger] = []
        for t in parsed.triggers:
            if t.anchor_id not in new_ids:
                parsed.rejected.append(f"trigger:old_line:{t.anchor_id}")
                continue
            if t.kind == "lookup" and not gate_mod.candidate_terms(t.quote):
                # A lookup must quote a name; quotes without one were vague
                # ("green screen", "the M dash reduction thing").
                parsed.rejected.append(f"trigger:no_name:{t.query[:40]}")
                continue
            terms = [x.lower() for x in gate_mod.candidate_terms(f"{t.quote} {t.query}")]
            if terms and all(x in self._fired_terms or x in said_before for x in terms):
                parsed.rejected.append(f"trigger:seen:{t.query[:40]}")
                continue
            self._fired_terms.update(terms)
            kept.append(t)
        return kept

    def _switch_mode(self, mode: str, confidence: float) -> None:
        """Hysteresis: leave an established mode only when confident."""
        if mode != self._mode and (self._mode == "unknown" or confidence >= _MODE_SWITCH_CONFIDENCE):
            self._mode = mode

    def _switch_tone(self, tone: str, confidence: float) -> None:
        """Same hysteresis for tone; there is no "unknown" tone, so the
        first switch away from the default also needs confidence."""
        if tone != self._tone and confidence >= _TONE_SWITCH_CONFIDENCE:
            self._tone = tone

    async def _run_gate(
        self,
        lines: Sequence[BufferedLine],
        new_from_id: str | None,
        *,
        mode: str,
        mode_source: str,
        observer: bool,
        plays_ok: bool,
        sources: Sequence[str],
    ) -> GateDecision | None:
        """One Jev request. None (= run the round ungated) on any failure."""
        jev = self._settings.jev
        if jev is None:
            return None
        req = gate_mod.build_request(
            lines=lines,
            new_from_id=new_from_id,
            current_topic=self._topic,
            ask_mode=mode_source != "user",
            lookup_sources=sources,
            fired_terms=self._fired_terms,
            play_kinds=gate_mod.askable_play_kinds(observer=observer) if plays_ok else (),
        )
        result = await jev.ask(req.state, req.questions)
        await self._ledger.record(lane="gate", action="gate", result=result.as_completion())
        u = result.usage
        self._gate_trace = {
            "ts": datetime.now(UTC).isoformat(),
            "ok": result.answers is not None,
            "error": u.error,
            "total_ms": round(u.total_ms),
            "cost_usd": u.cost_usd,
            "model": u.model,
        }
        if result.answers is None:
            logger.info("brain.gate.fallback_full_round", error=u.error)
            await self._state.publish_gate(
                {**self._gate_trace, "new_lines": req.state["new_lines"], "questions": len(req.questions), "outcome": "fallback"}
            )
            return None
        # Allowed play kinds follow the mode the gate itself lands on.
        gate_mode = mode
        answer = result.answers.get("mode") or {}
        if mode_source != "user" and answer.get("choice") in MODE_FRAGMENTS:
            confidence = float(answer.get("confidence") or 0.0)
            if self._mode == "unknown" or confidence >= _MODE_SWITCH_CONFIDENCE:
                gate_mode = str(answer["choice"])
        allowed = allowed_play_kinds(gate_mode, observer=observer) if plays_ok else ()
        self._gate_trace.update(gate_mod.explain(req, result.answers, self._gate_cfg, allowed_kinds=allowed))
        return gate_mod.decide(req, result.answers, self._gate_cfg, lookup_sources=sources, allowed_kinds=allowed)

    async def _publish_gate(self, decision: GateDecision, *, mode: str, gap_ok: bool, wrote: dict[str, bool]) -> None:
        """The dev console's `brain.gate` row: the scores (from _run_gate)
        plus what this round did with them."""
        trace = self._gate_trace
        trace["beat_break"] = {**trace.get("beat_break", {}), "gap_ok": gap_ok, "first_topic": self._topic is None}
        written = [k for k, on in wrote.items() if on]
        await self._state.publish_gate(
            {
                **trace,
                "mode_applied": mode,
                "picked": {
                    "lookups": [g.line_id for g in decision.lookups],
                    "source": decision.source,
                    "play": (
                        {"kind": decision.play_kind, "line_id": decision.play_line_id} if decision.play_kind else None
                    ),
                },
                "wrote": written,
                "outcome": "text" if written else "skipped",
            }
        )

    async def _republish_mode(self, mode: str, confidence: float, mode_source: str) -> None:
        """A gated round writes no text, but a new mode must reach the UI."""
        last = self._state.topic
        if not last or last.get("mode") == mode:
            return
        payload = {k: v for k, v in last.items() if k != "speakers"}
        payload.update(
            mode=mode,
            mode_confidence=confidence,
            mode_source=mode_source,
            beat_break=False,
            ts=datetime.now(UTC).isoformat(),
        )
        await self._state.publish_topic(payload)


_TOPIC_STOPWORDS = frozenset(
    "about after again being between could discussing discussion does doing from have into just like "
    "more most other over should some talking that their them then there these they this those "
    "speaker through view what when where whether which while with would your".split()
)


def restore_speaker_labels(text: str, labels: Iterable[str]) -> str:
    """Put back a pseudonym the model shortened: "D's view" -> "Speaker D's
    view" when "Speaker D" is in the buffer. Only possessives and a leading
    "D:" are touched, so "Plan B" or "the C compiler" stay."""
    letters = {lab[len("Speaker ") :] for lab in labels if lab.startswith("Speaker ")}
    if not text or not letters:
        return text

    def fix(m: re.Match[str]) -> str:
        return f"Speaker {m.group(1)}{m.group(2)}" if m.group(1) in letters else m.group(0)

    text = re.sub(r"^([A-Z]{1,2})(:)", fix, text)
    return re.sub(r"(?<!Speaker )\b([A-Z]{1,2})('s\b|’s\b)", fix, text)


def topic_grounded(topic: str, lines: Sequence[Any], room_terms: Sequence[str] = ()) -> bool:
    """True when the topic shares at least one content word with the lines.

    Content words are 4+ letter tokens that are not stopwords; a light
    suffix strip lets "migrating" match "migration". Topics with no content
    words at all are allowed through (nothing to check). `room_terms` are
    lexicon names that sound like a word in the lines, so the known
    spelling ("Claude" for a heard "cloud") counts as said.
    """

    wanted = _content_stems(topic)
    if not wanted:
        return True
    have: set[str] = set()
    for line in lines:
        have |= _content_stems(str(getattr(line, "text", "")))
        have |= _content_stems(str(getattr(line, "speaker", "")))
    for term in room_terms:
        have |= _content_stems(term)
    return bool(wanted & have)


def same_subject(a: str, b: str) -> bool:
    """True when two topic lines name the same subject: at least a third of
    the content words of the shorter one appear in the other ("M dashes in
    text corpora" / "M dashes usage in literature"). On a 33-minute real
    call no true topic change shared a single content word with the old
    line, while most reworded rewrites shared one or more."""
    sa, sb = _content_stems(a), _content_stems(b)
    if not sa or not sb:
        return a.strip().lower() == b.strip().lower()
    return len(sa & sb) * 3 >= min(len(sa), len(sb))


def _content_stems(text: str) -> set[str]:
    """4+ letter non-stopword tokens, cut to 5 letters so "migrating"
    matches "migration"."""
    out: set[str] = set()
    for tok in re.findall(r"[a-z0-9]+", text.lower()):
        if len(tok) < 4 or tok in _TOPIC_STOPWORDS:
            continue
        out.add(tok[:5])
    return out
