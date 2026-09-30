"""Conversation modes (registers), what each one surfaces, and cooldowns.

The fast lane classifies the register every round; the user can pin one
(`goal.mode_override`). Mode changes what counts as a useful play and how
often one may appear — it never changes the UI. See
docs/sidekick-plan.md §2.2 and §3.4.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Literal, get_args

Mode = Literal[
    "unknown",
    "casual",
    "debate",
    "interview_candidate",
    "interview_interviewer",
    "meeting",
    "support",
]
MODES: tuple[str, ...] = get_args(Mode)

PlayKind = Literal[
    "fact", "check", "ask", "point", "counter", "steelman", "scaffold", "remind", "explain", "catchup", "answer"
]
PLAY_KINDS: tuple[str, ...] = get_args(PlayKind)

# Kinds the fast lane may emit (the rest come from the deep lane).
FAST_PLAY_KINDS: tuple[str, ...] = ("fact", "ask", "point", "counter", "steelman", "scaffold", "remind")

# Plays built on the user's own words: point (what they already said),
# steelman (their own claim), scaffold (a question put to them). Observer
# gating drops these when no line in the buffer is the user's. `ask` and
# `counter` stay: they need only what others said, and a listener uses
# them to decide whether to jump in.
PARTICIPANT_KINDS: frozenset[str] = frozenset({"point", "steelman", "scaffold"})

Chattiness = Literal["quiet", "normal", "chatty"]
CHATTINESS: tuple[str, ...] = get_args(Chattiness)

MODE_PLAY_KINDS: dict[str, tuple[str, ...]] = {
    "unknown": (),
    "casual": ("fact", "remind", "ask", "point"),
    "debate": ("fact", "counter", "steelman", "point", "ask"),
    "interview_candidate": ("scaffold", "ask", "fact"),
    "interview_interviewer": ("ask", "remind", "point"),
    "meeting": ("fact", "remind", "ask", "point"),
    "support": ("fact", "remind", "ask"),
}

# One-line emphasis per mode, pasted into the fast-lane prompt.
MODE_FRAGMENTS: dict[str, str] = {
    "unknown": "Not classified yet. Decide the register now from what the speakers are doing (ignore mic checks and one-word lines) and name the topic.",
    "casual": "Hanging out: banter, stories, loose plans, nobody arguing a claim. Be sparing, and when you do speak be fun: a follow-up that keeps a story going, a callback to something said earlier, a light take on what was just said, a fact about a name someone dropped. Nothing that sounds like work.",
    "debate": "Debate: people disagree and argue claims, even loosely or between strangers. Useful: evidence for or against a specific claim, a line that presses a weak spot in another speaker's claim (counter), a sharper way to say the user's own point (steelman).",
    "interview_candidate": "The user is being interviewed. Useful: 2-3 openers for answering the question just asked (scaffold), a question the user could ask them, a fact about the company or product mentioned.",
    "interview_interviewer": "The user is interviewing someone. Useful: a follow-up question, an inconsistency with an earlier answer (remind), an area not yet covered.",
    "meeting": "Meeting someone is running. Useful: context on a name, ticket or term (fact), something decided earlier that bears on this (remind), a question that moves the discussion along. Not: assigning owners or asking who will do what.",
    "support": "Support conversation. Useful: account facts from notes, the next step, a question that unblocks the issue.",
}

# Tone: how the room is talking, detected every round like mode and
# pinnable by the user (`goal.tone_override`). Mode says what kind of
# conversation it is; tone says what register a line should be written in.
# Four only, so detection stays reliable.
Tone = Literal["straight", "playful", "dry", "sharp"]
TONES: tuple[str, ...] = get_args(Tone)
DEFAULT_TONE = "straight"

# Two lines each, pasted into the play prompt: what the register is and
# one example line in it, so the model matches the sound and not a label.
TONE_FRAGMENTS: dict[str, str] = {
    "straight": "Tone: straight. Plain and helpful, no jokes, no edge. Example: \"Did the retry fix cover the webhook case too?\"",
    "playful": "Tone: playful. Light, teasing, riffing along; it should make someone grin. Example: \"So the plan is vibes and a feature flag?\"",
    "dry": "Tone: dry. Deadpan, understated, a little sarcastic; never explain the joke. Example: \"Great, another Friday deploy. What could go wrong.\"",
    "sharp": "Tone: sharp. Pointed and direct, no cushioning, still fair. Example: \"You said it was tested. Tested where, and by whom?\"",
}

TONE_HELP = (
    "straight = plain and earnest; playful = joking, teasing, riffing; "
    "dry = deadpan or sarcastic; sharp = pointed, arguing, blunt"
)

KIND_HELP = (
    "fact = a relevant fact the user may not know; "
    "ask = a question the user could say out loud to another speaker, word for word: the follow-up someone who already knows the show, product or person would ask, never 'what is X'; "
    "point = a line the user could say out loud, grounded in what the user already said; "
    "counter = a line the user could say out loud that presses a weak spot in another speaker's claim; "
    "steelman = a line the user could say out loud that puts their own point more strongly; "
    "scaffold = 2-3 openers the user could say to answer the question just asked; "
    "remind = something said earlier that matters now"
)

# Minimum seconds between fast-lane plays per mode (plan §3.4). None = no plays.
MODE_COOLDOWN_SECONDS: dict[str, float | None] = {
    "unknown": None,
    "casual": 120.0,
    "debate": 30.0,
    "interview_candidate": 60.0,
    "interview_interviewer": 60.0,
    "meeting": 60.0,
    "support": 60.0,
}

CHATTINESS_FACTOR: dict[str, float] = {"quiet": 2.0, "normal": 1.0, "chatty": 0.5}
# Auto lookups / fact-checks per minute scale the other way: chatty checks
# more, quiet checks less.
CHATTINESS_BUDGET_FACTOR: dict[str, float] = {"quiet": 0.5, "normal": 1.0, "chatty": 2.0}


def cooldown_seconds(mode: str, chattiness: str) -> float | None:
    base = MODE_COOLDOWN_SECONDS.get(mode)
    if base is None:
        return None
    return base * CHATTINESS_FACTOR.get(chattiness, 1.0)


def budget_factor(chattiness: str) -> float:
    return CHATTINESS_BUDGET_FACTOR.get(chattiness, 1.0)


def allowed_play_kinds(mode: str, *, observer: bool) -> tuple[str, ...]:
    kinds = MODE_PLAY_KINDS.get(mode, ())
    if observer:
        kinds = tuple(k for k in kinds if k not in PARTICIPANT_KINDS)
    return kinds


class PlayCooldown:
    """Per-mode, chattiness-scaled gap between auto plays. Tap work never
    goes through this."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._last: float | None = None

    def allow(self, mode: str, chattiness: str) -> bool:
        gap = cooldown_seconds(mode, chattiness)
        if gap is None:
            return False
        return self._last is None or self._clock() - self._last >= gap

    def record(self) -> None:
        self._last = self._clock()

    def reset(self) -> None:
        self._last = None
