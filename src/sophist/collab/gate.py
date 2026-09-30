"""Jev decision gate for the fast lane (WP11).

The gate decides, the text model writes. One Jev request per round
answers: which mode, did the subject change, is anything in the new lines
worth looking up, and would one play kind clearly help. The fast lane
then skips its text call when nothing needs writing, and narrows it to
the one thing that does.

Question design comes from the 2026-09-29 spike (scripts/jev_spike/):
Jev reads literally and is weak at "was this said before?", so code does
the exact parts (candidate terms, dedup, who is talking, line length) and
Jev gets one narrow yes/no per candidate.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..config import JevGateConfig
from .modes import MODES, PARTICIPANT_KINDS
from .plays import BufferedLine

MODE_CRITERIA: dict[str, str] = {
    "casual": "Banter or stories; nobody is arguing for a claim.",
    "debate": "People disagree and argue claims, however loosely.",
    "interview_candidate": "The user is answering interview questions.",
    "interview_interviewer": "The user is asking interview questions.",
    "meeting": "Agenda, decisions, tickets, action items.",
    "support": "A customer or account issue is being worked.",
    "unknown": "Too little has been said to tell.",
}
assert set(MODE_CRITERIA) == set(MODES)

SOURCE_CRITERIA: dict[str, str] = {
    "wikipedia": "A well-known person, place, organisation, event, concept or historical fact.",
    "web": "A product, tool, company, release, ticket, recent news or anything too niche for an encyclopedia.",
    "notes": "Something from the user's own notes or projects.",
}

# One literal, observable condition per play kind: (question, yes, no).
# `fact` plays come from lookups, so the gate never asks for them.
PLAY_CONDITIONS: dict[str, tuple[str, str, str]] = {
    "ask": (
        "Does `line` make a confident or sweeping claim (words like only, never, always, at all, identical, "
        "guaranteed) that nobody in `earlier_lines` has questioned?",
        "A sweeping or absolute claim that has not been tested in the conversation.",
        "A hedged statement, a question, agreement, a plan, or a claim someone already questioned.",
    ),
    "remind": (
        "Does `line` contradict something a speaker said in `earlier_lines`?",
        "The line conflicts with an earlier statement.",
        "The line is consistent with everything said earlier.",
    ),
    "point": (
        "Does `line` dismiss, ignore or contradict a point or question that the speaker marked is_user "
        "raised in `earlier_lines`?",
        "The user's earlier point or question is brushed aside or contradicted.",
        "The user's points were answered or are not involved.",
    ),
    "counter": (
        "Does `line` make a claim with no reason given, or give a reason that does not support the claim?",
        "An unsupported claim or a reason that does not follow.",
        "A claim with a fitting reason, a question, or no claim.",
    ),
    "steelman": (
        "Does `line` argue against a point that the speaker marked is_user made in `earlier_lines`?",
        "The line pushes back on the user's own point.",
        "The line does not argue against the user.",
    ),
    "scaffold": (
        "Does `line` ask the speaker marked is_user a direct question?",
        "The line is a question addressed to the user.",
        "The line is not a question to the user.",
    ),
}
GATED_PLAY_KINDS: frozenset[str] = frozenset(PLAY_CONDITIONS)

# Lines shorter than this never get a play (backchannels, filler).
MIN_PLAY_WORDS = 6
# Earlier context sent with each request: Jev degrades with irrelevant state.
EARLIER_LINES = 12

_TERM = re.compile(r"\b(?:[A-Z]{2,}-\d+|[A-Z][\w]*(?:[ -](?:[A-Z0-9][\w]*))*)")
_NOT_TERMS = frozenset(
    ["i", "i'm", "i'll", "i'd", "i've", "okay", "ok", "so", "the", "a", "an", "and", "but", "or", "if", "then", "what", "which", "who", "when", "where", "why", "how", "yes", "no", "right", "sure", "fine", "good", "great", "exactly", "agreed", "fair", "not", "we", "we're", "we'd", "we've", "you", "you're", "it", "it's", "that", "that's", "this", "there", "they", "he", "she", "my", "our", "your", "one", "also", "let's", "lets", "do", "does", "did", "is", "are", "was", "can", "could", "would", "should", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december", "q1", "q2", "q3", "q4", "hey", "hi", "thanks", "thank", "well"]
)


def candidate_terms(text: str) -> list[str]:
    """Capitalised names, acronyms and ticket ids in `text`, minus filler."""
    out: list[str] = []
    for m in _TERM.finditer(text):
        words = [w for w in m.group(0).split() if w.lower().strip("'") not in _NOT_TERMS]
        term = " ".join(words).strip(" -")
        if len(term) >= 2 and term.lower() not in _NOT_TERMS and term not in out:
            out.append(term)
    return out


@dataclass
class GateLookup:
    line_id: str
    terms: list[str]
    claim: bool
    score: float


@dataclass
class GateDecision:
    mode: str | None
    mode_confidence: float
    beat_break_score: float
    lookups: list[GateLookup] = field(default_factory=list)
    source: str | None = None
    play_kind: str | None = None
    play_line_id: str | None = None
    play_score: float = 0.0


@dataclass
class GateRequest:
    state: dict[str, Any]
    questions: dict[str, dict[str, Any]]
    # question id -> (line id, term) for term questions
    terms: dict[str, tuple[str, str]]
    new_ids: list[str]


def build_request(
    *,
    lines: Sequence[BufferedLine],
    new_from_id: str | None,
    current_topic: str | None,
    ask_mode: bool,
    lookup_sources: Sequence[str],
    fired_terms: Iterable[str],
    play_kinds: Iterable[str],
) -> GateRequest:
    ids = [l.id for l in lines]
    start = ids.index(new_from_id) if new_from_id in ids else len(ids) - 1
    new = list(lines[start:])
    earlier = list(lines[max(0, start - EARLIER_LINES) : start])
    new_ids = [l.id for l in new]
    state: dict[str, Any] = {
        "current_topic": current_topic or "(none yet)",
        "earlier_lines": [_line(l) for l in earlier],
        "new_lines": [_line(l) for l in new],
    }
    q: dict[str, dict[str, Any]] = {
        "beat_break": {
            "type": "noul",
            "instructions": "Do `new_lines` move to a clearly different subject than `current_topic`?",
            "criteria": {
                "true": "The new lines are about a different subject than current_topic.",
                "false": "The new lines continue current_topic.",
            },
        }
    }
    if ask_mode:
        q["mode"] = {
            "type": "choice",
            "instructions": "Which register best describes the conversation across `earlier_lines` and `new_lines`?",
            "criteria": MODE_CRITERIA,
        }

    terms: dict[str, tuple[str, str]] = {}
    sources = [s for s in lookup_sources if s in SOURCE_CRITERIA]
    if sources:
        said_before = " ".join(l.text for l in lines[:start]).lower()
        skip = {t.lower() for t in fired_terms} | {l.speaker.lower() for l in lines}
        for l in new:
            line = {"id": l.id, "speaker": l.speaker, "text": l.text}
            for term in candidate_terms(l.text):
                if term.lower() in said_before or term.lower() in skip:
                    continue
                qid = f"term_{len(terms)}"
                terms[qid] = (l.id, term)
                q[qid] = {
                    "type": "noul",
                    "instructions": {
                        "line": line,
                        "term": term,
                        "question": (
                            "As used in `line`, is `term` a public product, technology, company, organisation, "
                            "public figure, place or standard that has its own page on the web or Wikipedia?"
                        ),
                    },
                    "criteria": {
                        "true": "A public, documented thing someone could look up, e.g. Postgres, Kubernetes, Datadog.",
                        "false": (
                            "A colleague or private person, the team's own project or codename, an internal "
                            "ticket id, a date or weekday, an ordinary word, or a household name nearly everyone "
                            "already knows (Google, Amazon, PayPal, Elon Musk, Mars)."
                        ),
                    },
                }
            q[f"claim_{l.id}"] = {
                "type": "noul",
                "instructions": {
                    "line": line,
                    "question": (
                        "Does `line` state a factual claim about the world, such as a release date, history, "
                        "statistic or version fact, that could be checked on the web?"
                    ),
                },
                "criteria": {
                    "true": "A claim about the outside world that a public source could confirm or refute.",
                    "false": "Opinions, plans, questions, or facts about the team's own systems, numbers or schedule.",
                },
            }
        if len(sources) > 1:
            q["lookup_source"] = {
                "type": "choice",
                "instructions": "Where would the most specific name or factual claim in `new_lines` best be looked up?",
                "criteria": {s: SOURCE_CRITERIA[s] for s in sources},
            }

    kinds = [k for k in play_kinds if k in PLAY_CONDITIONS]
    # Code gates first: no play while the user is the one talking, none on
    # backchannels.
    if kinds and new and not new[-1].is_user:
        for l in new:
            if l.is_user or len(l.text.split()) < MIN_PLAY_WORDS:
                continue
            line = {"id": l.id, "speaker": l.speaker, "text": l.text}
            for kind in kinds:
                question, yes, no = PLAY_CONDITIONS[kind]
                q[f"play_{kind}_{l.id}"] = {
                    "type": "noul",
                    "instructions": {"line": line, "question": question},
                    "criteria": {"true": yes, "false": no},
                }
    return GateRequest(state=state, questions=q, terms=terms, new_ids=new_ids)


def decide(
    req: GateRequest,
    answers: dict[str, dict[str, Any]],
    cfg: JevGateConfig,
    *,
    lookup_sources: Sequence[str],
    allowed_kinds: Iterable[str],
) -> GateDecision:
    """Turn Jev's answers into decisions. `allowed_kinds` is applied here
    (after the gate's own mode is known), not in the request."""

    def noul(qid: str) -> float:
        try:
            return float(answers[qid]["noul"])
        except (KeyError, TypeError, ValueError):
            return 0.0

    mode: str | None = None
    confidence = 0.0
    m = answers.get("mode")
    if isinstance(m, dict) and m.get("choice") in MODES:
        mode = str(m["choice"])
        confidence = float(m.get("confidence") or 0.0)

    by_line: dict[str, GateLookup] = {}
    for qid, (line_id, term) in req.terms.items():
        s = noul(qid)
        if s > cfg.lookup_threshold:
            g = by_line.setdefault(line_id, GateLookup(line_id, [], False, 0.0))
            g.terms.append(term)
            g.score = max(g.score, s)
    for line_id in req.new_ids:
        s = noul(f"claim_{line_id}")
        if s > cfg.lookup_threshold:
            g = by_line.setdefault(line_id, GateLookup(line_id, [], False, 0.0))
            g.claim = True
            g.score = max(g.score, s)
    lookups = sorted(by_line.values(), key=lambda g: -g.score)[:2]

    source: str | None = None
    sources = [s for s in lookup_sources if s in SOURCE_CRITERIA]
    if lookups and sources:
        choice = (answers.get("lookup_source") or {}).get("choice")
        source = choice if choice in sources else sources[0]

    allowed = set(allowed_kinds)
    best: tuple[float, str, str] | None = None
    for qid in answers:
        if not qid.startswith("play_"):
            continue
        _, kind, line_id = qid.split("_", 2)
        if kind not in allowed:
            continue
        s = noul(qid)
        if s > cfg.play_threshold and (best is None or s > best[0]):
            best = (s, kind, line_id)

    return GateDecision(
        mode=mode,
        mode_confidence=confidence,
        beat_break_score=noul("beat_break"),
        lookups=lookups,
        source=source,
        play_kind=best[1] if best else None,
        play_line_id=best[2] if best else None,
        play_score=best[0] if best else 0.0,
    )


def askable_play_kinds(*, observer: bool) -> list[str]:
    """Every kind the gate may ask about this round; the gate's mode picks
    which of them are allowed afterwards."""
    return [k for k in PLAY_CONDITIONS if not (observer and k in PARTICIPANT_KINDS)]


def _line(l: BufferedLine) -> dict[str, Any]:
    return {"id": l.id, "speaker": l.speaker, "is_user": l.is_user, "text": l.text}


def explain(
    req: GateRequest,
    answers: dict[str, dict[str, Any]],
    cfg: JevGateConfig,
    *,
    allowed_kinds: Iterable[str],
) -> dict[str, Any]:
    """Every score behind one decision, for the dev console's Gate tab
    (the `brain.gate` payload minus the round's outcome)."""

    def noul(qid: str) -> float:
        try:
            return round(float(answers[qid]["noul"]), 3)
        except (KeyError, TypeError, ValueError):
            return 0.0

    m = answers.get("mode")
    mode = None
    if isinstance(m, dict) and "choice" in m:
        mode = {"choice": m.get("choice"), "confidence": round(float(m.get("confidence") or 0.0), 3)}
    allowed = set(allowed_kinds)
    plays: list[dict[str, Any]] = []
    for qid in req.questions:
        if qid.startswith("play_"):
            _, kind, line_id = qid.split("_", 2)
            s = noul(qid)
            ok = kind in allowed
            plays.append(
                {"kind": kind, "line_id": line_id, "score": s, "allowed": ok, "passed": ok and s > cfg.play_threshold}
            )
    plays.sort(key=lambda p: -p["score"])
    src = answers.get("lookup_source")
    return {
        "new_lines": list(req.state["new_lines"]),
        "questions": len(req.questions),
        "mode": mode,
        "beat_break": {"score": noul("beat_break"), "threshold": cfg.beat_break_threshold},
        "terms": [
            {"line_id": line_id, "term": term, "score": noul(qid), "passed": noul(qid) > cfg.lookup_threshold}
            for qid, (line_id, term) in req.terms.items()
        ],
        "claims": [
            {"line_id": i, "score": noul(f"claim_{i}"), "passed": noul(f"claim_{i}") > cfg.lookup_threshold}
            for i in req.new_ids
            if f"claim_{i}" in req.questions
        ],
        "lookup_threshold": cfg.lookup_threshold,
        "source": src.get("choice") if isinstance(src, dict) else None,
        "plays": plays,
        "play_threshold": cfg.play_threshold,
    }
