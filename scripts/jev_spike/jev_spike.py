"""Spike: can TypeSafe's Jev gate the fast lane?

Two steps, so the paid baseline replay runs once and Jev can be re-asked
with different wording as often as needed:

  record  Replay a conversation through the real fast lane (bench
          ComboReplay, speed 0 = fixed round boundaries). For every round,
          save what the fast lane saw (lines, NEW marker, topic, mode,
          allowed play kinds) and what it answered (raw JSON + parsed
          FastRound + usage). Triggers are captured, not executed: the
          deep lane is stubbed, so no lookups and no deep-lane spend.

  jev     For every recorded round, ask Jev the fast lane's *decisions*
          (mode, beat_break, lookup?, which line, which source, play?,
          which kind) in one /v1/systemone call. Compare with the
          baseline and write report.md + jev.json next to rounds.json.

  uv run python scripts/jev_spike/jev_spike.py record --fixture
  uv run python scripts/jev_spike/jev_spike.py record --session sessions\\2026-09-28T17-57-39
  $env:TYPESAFE_API_KEY = "<key>"
  uv run python scripts/jev_spike/jev_spike.py jev bench\\jev-spike\\<run>

Both steps send transcript text to cloud APIs (the configured fast lane,
then api.typesafe.ai); both require --yes-send-transcript or
brain.cloud_transcript_consent: true.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import time
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from sophist.bench.replay import Combo, ComboReplay, LaneSpec, load_input
from sophist.collab import fastlane as fastlane_mod
from sophist.collab.plays import Trigger
from sophist.collab.providers import build_providers
from sophist.collab.providers.base import CompletionResult
from sophist.collab.retrieval import LookupSource, Passage
from sophist.config import load_config

JEV_URL = "https://api.typesafe.ai/v1/systemone"
JEV_MODEL = "jev-1.13.0"  # pinned: thresholds below are tuned against this version
JEV_USD_PER_MTOK = 0.042  # input only; output is free (docs.typesafe.ai/models)
YES = 0.5
LOOKUP_YES = 0.5  # v2: P(names) × P(not seen)
PLAY_YES = 0.6  # play v2: best per-kind noul

# Play v2: one literal, observable condition per kind, asked of each new line
# from someone other than the user. `fact` is left to lookups.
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
_MIN_PLAY_WORDS = 6

MODE_CRITERIA = {
    "casual": "Banter or stories; nobody is arguing for a claim.",
    "debate": "People disagree and argue claims, however loosely.",
    "interview_candidate": "The user is answering interview questions.",
    "interview_interviewer": "The user is asking interview questions.",
    "meeting": "Agenda, decisions, tickets, action items.",
    "support": "A customer or account issue is being worked.",
    "unknown": "Too little has been said to tell.",
}
SOURCE_CRITERIA = {
    "wikipedia": "A well-known person, place, organisation, event, concept or historical fact.",
    "web": "A product, tool, company, release, ticket, recent news or anything too niche for an encyclopedia.",
    "notes": "Something from the user's own notes or projects.",
}
KIND_CRITERIA = {
    "fact": "A relevant fact the user may not know.",
    "ask": "A question the user could ask another speaker.",
    "point": "Something the user could mention, grounded in what the user already said.",
    "counter": "A weak spot in another speaker's claim.",
    "steelman": "A stronger version of the user's own point.",
    "scaffold": "A 2-3 part outline for answering the question just asked.",
    "remind": "Something said earlier that matters now.",
}


# ── record ────────────────────────────────────────────────────────────────


class _NullSource(LookupSource):
    """Lets the fast lane offer triggers without anything being looked up."""

    def __init__(self, name: str) -> None:
        self.name = name

    async def query(self, text: str, k: int = 3) -> list[Passage]:
        return []


class _TriggerSink:
    def __init__(self) -> None:
        self.triggers: list[Trigger] = []

    def submit_trigger(self, trigger: Trigger) -> bool:
        self.triggers.append(trigger)
        return True


class _TapProvider:
    """Wraps the fast-lane provider and keeps every result."""

    def __init__(self, inner: Any, sink: list[CompletionResult]) -> None:
        self._inner = inner
        self._sink = sink
        self.id = inner.id
        self.label = getattr(inner, "label", inner.id)

    async def complete_json(self, **kw: Any) -> CompletionResult:
        result: CompletionResult = await self._inner.complete_json(**kw)
        self._sink.append(result)
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


async def record(args: argparse.Namespace) -> Path:
    cfg = load_config(args.config)
    consent = cfg.brain.cloud_transcript_consent or args.yes_send_transcript
    fast = LaneSpec(cfg.brain.fast.provider, cfg.brain.fast.model) if not args.fast else _lane(args.fast)
    if fast.cloud and not consent:
        sys.exit("Refusing to send transcript text to a cloud fast lane without --yes-send-transcript.")
    inp = load_input(
        args.session,
        fixture=args.fixture,
        sessions_dir=Path(cfg.recording.dir),
        user_name=cfg.capture.mic_display_name,
    )
    sources = [s.strip() for s in args.sources.split(",") if s.strip()]

    prompts: list[dict[str, Any]] = []
    results: list[CompletionResult] = []
    rounds_out: list[Any] = []
    original_prompt = fastlane_mod.build_fast_user_prompt

    def capture_prompt(**kw: Any) -> str:
        prompts.append(kw)
        return original_prompt(**kw)

    client = httpx.AsyncClient()
    providers = build_providers(cfg.brain, client=client)
    for name in list(providers):
        providers[name] = _TapProvider(providers[name], results)  # type: ignore[assignment]
    sink = _TriggerSink()
    replay = ComboReplay(
        cfg,
        Combo(fast=fast, deep=fast),
        inp,
        providers=providers,
        sources={s: _NullSource(s) for s in sources},
        speed=0.0,
        consent=consent,
    )
    replay.pipeline.fast._deep = sink  # type: ignore[assignment]  # spike: capture, don't execute
    original_run = replay.pipeline.fast.run_round

    async def capture_run() -> Any:
        before = len(prompts)
        parsed = await original_run()
        if len(prompts) > before:
            rounds_out.append(parsed)
        return parsed

    replay.pipeline.fast.run_round = capture_run  # type: ignore[method-assign]
    fastlane_mod.build_fast_user_prompt = capture_prompt  # type: ignore[assignment]
    print(f"Replaying {inp.label}: {len(inp.utterances)} lines through fast lane {fast} ...")
    t0 = time.perf_counter()
    try:
        await replay.run()
    finally:
        fastlane_mod.build_fast_user_prompt = original_prompt  # type: ignore[assignment]
        for p in providers.values():
            await p.aclose()
        await client.aclose()
    print(f"{len(prompts)} rounds in {time.perf_counter() - t0:.0f}s")

    rounds = []
    for i, (kw, res) in enumerate(zip(prompts, results, strict=False)):
        parsed = rounds_out[i] if i < len(rounds_out) else None
        rounds.append(
            {
                "i": i,
                "lines": [asdict(l) for l in kw["lines"]],
                "new_from_id": kw["new_from_id"],
                "goal": kw["goal"].text,
                "current_topic": kw["current_topic"],
                "mode_in": kw["mode"],
                "mode_source": kw["mode_source"],
                "sources": list(kw["sources"]),
                "allowed_kinds": list(kw["allowed_kinds"]),
                "triggers_allowed": kw["triggers_allowed"],
                "raw": res.data,
                "parsed": _parsed_dict(parsed),
                "usage": asdict(res.usage),
            }
        )
    stamp = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    out = Path(args.out) / stamp
    out.mkdir(parents=True, exist_ok=True)
    meta = {
        "input": inp.label,
        "fast": str(fast),
        "utterances": len(inp.utterances),
        "duration_seconds": inp.duration_seconds,
        "sources": sources,
    }
    (out / "rounds.json").write_text(json.dumps({"meta": meta, "rounds": rounds}, indent=1), encoding="utf-8")
    print(f"Wrote {out / 'rounds.json'}")
    return out


def _lane(spec: str) -> LaneSpec:
    provider, _, model = spec.partition(":")
    return LaneSpec(provider, model)


def _parsed_dict(p: Any) -> dict[str, Any] | None:
    if p is None:
        return None
    return {
        "topic": p.topic,
        "mode": p.mode,
        "mode_confidence": p.mode_confidence,
        "beat_break": p.beat_break,
        "triggers": [asdict(t) for t in p.triggers],
        "play": asdict(p.play) if p.play is not None else None,
        "rejected": list(p.rejected),
    }


# ── jev ───────────────────────────────────────────────────────────────────


# v3: code finds candidate terms (names, acronyms, ticket ids) and drops ones
# already said; Jev only judges whether a term is publicly look-up-able.
_TERM = re.compile(r"\b(?:[A-Z]{2,}-\d+|[A-Z][\w]*(?:[ -](?:[A-Z0-9][\w]*))*)")
_NOT_TERMS = frozenset(
    "i i'm i'll i'd i've okay ok so the a an and but or if then what which who when where why how yes no "
    "right sure fine good great exactly agreed fair not we we're we'd we've you you're it it's that that's "
    "this there they he she my our your one also let's lets do does did is are was can could would should "
    "monday tuesday wednesday thursday friday saturday sunday january february march april may june july "
    "august september october november december q1 q2 q3 q4 hey hi thanks thank well".split()
)


def candidate_terms(text: str) -> list[str]:
    out: list[str] = []
    for m in _TERM.finditer(text):
        words = [w for w in m.group(0).split() if w.lower().strip("'") not in _NOT_TERMS]
        term = " ".join(words).strip(" -")
        if len(term) >= 2 and term.lower() not in _NOT_TERMS and term not in out:
            out.append(term)
    return out


def v3_candidates(r: dict[str, Any], already: set[str]) -> dict[str, list[str]]:
    """New line id -> terms not in earlier lines, not a speaker, not already fired."""
    new_ids = _new_ids(r)
    earlier = " ".join(l["text"] for l in r["lines"] if l["id"] not in new_ids).lower()
    speakers = {l["speaker"].lower() for l in r["lines"]}
    out: dict[str, list[str]] = {}
    for l in r["lines"]:
        if l["id"] not in new_ids:
            continue
        out[l["id"]] = [
            t
            for t in candidate_terms(l["text"])
            if t.lower() not in earlier and t.lower() not in speakers and t.lower() not in already
        ]
    return out


def jev_request(
    r: dict[str, Any],
    lookup: str = "v3",
    candidates: dict[str, list[str]] | None = None,
    play: str = "v2",
) -> dict[str, Any]:
    """State + questions for one round. Kept narrow on purpose: Jev reads
    literally and degrades with irrelevant state (jev-1.13 jaggedness)."""
    new_ids = _new_ids(r)
    state = {
        "goal": r["goal"] or None,
        "current_topic": r["current_topic"] or "(none yet)",
        "earlier_lines": [_line(l) for l in r["lines"] if l["id"] not in new_ids],
        "new_lines": [_line(l) for l in r["lines"] if l["id"] in new_ids],
    }
    q: dict[str, Any] = {
        "mode": {
            "type": "choice",
            "instructions": "Which register best describes the conversation across `earlier_lines` and `new_lines`?",
            "criteria": MODE_CRITERIA,
        },
        "beat_break": {
            "type": "noul",
            "instructions": "Do `new_lines` move to a clearly different subject than `current_topic`?",
            "criteria": {
                "true": "The new lines are about a different subject than current_topic.",
                "false": "The new lines continue current_topic, or current_topic is (none yet).",
            },
        },
    }
    if r["triggers_allowed"] and r["sources"] and lookup == "v3":
        for l in r["lines"]:
            if l["id"] not in new_ids:
                continue
            line = {"id": l["id"], "speaker": l["speaker"], "text": l["text"]}
            for n, term in enumerate((candidates or {}).get(l["id"], [])):
                q[f"term_{l['id']}_{n}"] = {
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
                            "ticket id, a date or weekday, or an ordinary word."
                        ),
                    },
                }
            q[f"claim_{l['id']}"] = {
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
        q["lookup_source"] = {
            "type": "choice",
            "instructions": "Where would the most specific name or factual claim in `new_lines` best be looked up?",
            "criteria": {s: SOURCE_CRITERIA[s] for s in r["sources"] if s in SOURCE_CRITERIA},
        }
    elif r["triggers_allowed"] and r["sources"] and lookup == "v2":
        # v1's single "anything worth looking up?" said yes to lines that only
        # re-mention a name ("Who owns the Debezium fix?"). Jev reads
        # literally, so ask two literal questions per new line and combine
        # them in code: names something specific AND not discussed before.
        for l in r["lines"]:
            if l["id"] not in new_ids:
                continue
            line = {"id": l["id"], "speaker": l["speaker"], "text": l["text"]}
            q[f"names_{l['id']}"] = {
                "type": "noul",
                "instructions": {
                    "line": line,
                    "question": (
                        "Does `line` name a specific product, tool, company, organisation, person, project, "
                        "acronym or ticket number, or state a checkable fact such as a date, statistic or "
                        "historical claim?"
                    ),
                },
                "criteria": {
                    "true": "A proper name, acronym, ticket id, or a checkable factual claim appears in the line.",
                    "false": "Only opinions, plans, questions about people or tasks, agreement, or generic words.",
                },
            }
            q[f"seen_{l['id']}"] = {
                "type": "noul",
                "instructions": {
                    "line": line,
                    "question": (
                        "Were the specific names and facts in `line` already mentioned in `earlier_lines`?"
                    ),
                },
                "criteria": {
                    "true": "Every name or fact in the line already appears in earlier_lines.",
                    "false": "The line mentions a name or fact that is not in earlier_lines.",
                },
            }
        q["lookup_source"] = {
            "type": "choice",
            "instructions": "Where would the most specific name or factual claim in `new_lines` best be looked up?",
            "criteria": {s: SOURCE_CRITERIA[s] for s in r["sources"] if s in SOURCE_CRITERIA},
        }
    elif r["triggers_allowed"] and r["sources"]:
        q["lookup"] = {
            "type": "noul",
            "instructions": (
                "Does any line in `new_lines` name a specific tool, product, company, person, project, "
                "acronym or ticket, or make a checkable factual claim, that is worth looking up?"
            ),
            "criteria": {
                "true": "A specific named thing or a checkable factual claim appears in new_lines.",
                "false": "Only generic phrases, opinions, small talk or backchannels.",
            },
        }
        q["lookup_line"] = {
            "type": "choice",
            "instructions": "Which line in `new_lines` has the thing most worth looking up?",
            "criteria": {l["id"]: l["text"][:200] for l in r["lines"] if l["id"] in new_ids} | {"none": "No line."},
        }
        q["lookup_source"] = {
            "type": "choice",
            "instructions": "Where would the thing most worth looking up in `new_lines` best be found?",
            "criteria": {s: SOURCE_CRITERIA[s] for s in r["sources"] if s in SOURCE_CRITERIA},
        }
    kinds = {k: KIND_CRITERIA[k] for k in r["allowed_kinds"] if k in KIND_CRITERIA}
    if kinds and play == "v2":
        # Code gates first (exact): no play while the user is the one talking,
        # none on backchannels; `fact` plays come from lookups.
        new_lines = [l for l in r["lines"] if l["id"] in new_ids]
        if new_lines and not new_lines[-1]["is_user"]:
            for l in new_lines:
                if l["is_user"] or len(l["text"].split()) < _MIN_PLAY_WORDS:
                    continue
                line = {"id": l["id"], "speaker": l["speaker"], "text": l["text"]}
                for kind in kinds:
                    if kind not in PLAY_CONDITIONS:
                        continue
                    question, yes, no = PLAY_CONDITIONS[kind]
                    q[f"pk_{kind}_{l['id']}"] = {
                        "type": "noul",
                        "instructions": {"line": line, "question": question},
                        "criteria": {"true": yes, "false": no},
                    }
    elif kinds:
        q["play"] = {
            "type": "noul",
            "instructions": (
                "Would one short, concrete suggestion clearly help the user (the speaker marked is_user) "
                "right now, given `new_lines`? Most moments do not need one."
            ),
            "criteria": {
                "true": "One concrete suggestion would clearly help the user right now.",
                "false": "Nothing needs saying; a suggestion would be noise.",
            },
        }
        q["play_kind"] = {
            "type": "choice",
            "instructions": "If the user got one suggestion now, which kind would help most?",
            "criteria": kinds,
        }
    return {"state": state, "model": JEV_MODEL, "questions": q}


def _new_ids(r: dict[str, Any]) -> set[str]:
    ids = [l["id"] for l in r["lines"]]
    start = r["new_from_id"]
    if start is None or start not in ids:
        return set(ids[-1:])
    return set(ids[ids.index(start) :])


def _line(l: dict[str, Any]) -> dict[str, Any]:
    return {"id": l["id"], "speaker": l["speaker"], "is_user": l["is_user"], "text": l["text"]}


async def _ask(client: httpx.AsyncClient, key: str, body: dict[str, Any], sem: asyncio.Semaphore) -> dict[str, Any]:
    async with sem:
        for attempt in range(5):
            t0 = time.perf_counter()
            resp = await client.post(JEV_URL, json=body, headers={"Authorization": f"Bearer {key}"}, timeout=30)
            ms = (time.perf_counter() - t0) * 1000
            if resp.status_code in (429, 529) and attempt < 4:
                await asyncio.sleep(float(resp.headers.get("retry-after", 2**attempt)))
                continue
            if resp.status_code != 200:
                return {"error": f"HTTP {resp.status_code}: {resp.text[:300]}", "ms": ms}
            return {**resp.json(), "ms": ms}
    raise AssertionError("unreachable")


async def jev(args: argparse.Namespace) -> None:
    run = Path(args.run)
    doc = json.loads((run / "rounds.json").read_text(encoding="utf-8"))
    key = os.environ.get("TYPESAFE_API_KEY")
    if not key:
        sys.exit(
            "TYPESAFE_API_KEY is not set. Get a key at typesafe.ai, then in PowerShell: "
            '$env:TYPESAFE_API_KEY = "<key>" (this window) or setx TYPESAFE_API_KEY "<key>" (new windows).'
        )
    cfg = load_config(args.config)
    if not (cfg.brain.cloud_transcript_consent or args.yes_send_transcript):
        sys.exit("Refusing to send transcript text to api.typesafe.ai without --yes-send-transcript.")
    rounds = doc["rounds"]
    bodies = [jev_request(r, args.lookup) for r in rounds]
    sem = asyncio.Semaphore(args.concurrency)
    if args.lookup == "v3":
        async with httpx.AsyncClient() as client:
            answers = await _run_v3(client, key, rounds, sem)
        bodies = [a.pop("_request") for a in answers]
        (run / "jev-v3.json").write_text(json.dumps({"requests": bodies, "answers": answers}, indent=1), encoding="utf-8")
        report = build_report(doc, answers)
        (run / "report-v3.md").write_text(report, encoding="utf-8")
        print(report)
        print(f"Wrote {run / 'report-v3.md'}")
        return
    print(f"Asking {JEV_MODEL} about {len(rounds)} rounds ...")
    async with httpx.AsyncClient() as client:
        answers = await asyncio.gather(*(_ask(client, key, b, sem) for b in bodies))
    (run / f"jev-{args.lookup}.json").write_text(json.dumps({"requests": bodies, "answers": answers}, indent=1), encoding="utf-8")
    report = build_report(doc, answers)
    (run / f"report-{args.lookup}.md").write_text(report, encoding="utf-8")
    print(report)
    print(f"Wrote {run / f'report-{args.lookup}.md'}")


async def _run_v3(
    client: httpx.AsyncClient, key: str, rounds: list[dict[str, Any]], sem: asyncio.Semaphore
) -> list[dict[str, Any]]:
    """Sequential, like the live lane: a term that fired stays deduped."""
    fired: set[str] = set()
    out = []
    print(f"Asking {JEV_MODEL} about {len(rounds)} rounds (v3, sequential) ...")
    for r in rounds:
        cands = v3_candidates(r, fired)
        body = jev_request(r, "v3", cands)
        a = await _ask(client, key, body, sem)
        a["_request"] = body
        for k, v in a.get("answers", {}).items():
            if k.startswith("term_") and v["noul"] > YES:
                _, line_id, n = k.split("_")
                fired.add(cands[line_id][int(n)].lower())
        out.append(a)
    return out


# ── report ────────────────────────────────────────────────────────────────


def _pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))]


def _confusion(pairs: list[tuple[bool, bool]]) -> str:
    tp = sum(b and j for b, j in pairs)
    fn = sum(b and not j for b, j in pairs)
    fp = sum(j and not b for b, j in pairs)
    tn = sum(not b and not j for b, j in pairs)
    agree = (tp + tn) / len(pairs) if pairs else 0.0
    return f"agree {agree:.0%} (both yes {tp}, only baseline {fn}, only Jev {fp}, both no {tn})"


def build_report(doc: dict[str, Any], answers: list[dict[str, Any]]) -> str:
    meta, rounds = doc["meta"], doc["rounds"]
    ok = [(r, a) for r, a in zip(rounds, answers, strict=True) if "answers" in a and r["raw"] is not None]
    errors = [a["error"] for a in answers if "error" in a]

    mode_pairs, mode_conf = [], []
    beat, look, play = [], [], []
    anchor_hits = anchor_total = 0
    source_hits = source_total = 0
    kind_hits = kind_total = 0
    disagreements: list[str] = []
    write_needed = 0
    for r, a in ok:
        ans, raw, parsed = a["answers"], r["raw"], r["parsed"] or {}
        if r["mode_source"] != "user":
            mode_pairs.append((raw.get("mode", "unknown"), ans["mode"]["choice"]))
            mode_conf.append(ans["mode"]["confidence"])
        b_base = bool(raw.get("beat_break")) and r["current_topic"] is not None
        b_jev = ans["beat_break"]["noul"] > YES and r["current_topic"] is not None
        beat.append((b_base, b_jev))
        jev_write = b_jev or r["current_topic"] is None
        pick = jev_lookup(ans)
        if pick is not None:
            base_trig = parsed.get("triggers") or []
            l_base, (l_jev, j_line, j_score) = bool(base_trig), pick
            look.append((l_base, l_jev))
            jev_write = jev_write or l_jev
            if l_base and l_jev:
                anchor_total += 1
                anchor_hits += j_line in {t["anchor_id"] for t in base_trig}
                source_total += 1
                source_hits += ans["lookup_source"]["choice"] in {t["source"] for t in base_trig}
            if l_base != l_jev:
                disagreements.append(
                    f"- r{r['i']} lookup: baseline {[t['query'] for t in base_trig] or 'none'} · "
                    f"Jev {j_score:.2f} → {j_line} ({_line_text(r, j_line)})"
                )
        pp = jev_play(ans, r)
        if pp is not None:
            p_jev, j_kind, j_pscore = pp
            p_base = parsed.get("play") is not None
            play.append((p_base, p_jev))
            jev_write = jev_write or p_jev
            if p_base and p_jev:
                kind_total += 1
                kind_hits += j_kind == parsed["play"]["kind"]
            if p_base != p_jev:
                base_play = f"{parsed['play']['kind']}: {parsed['play']['text'][:90]}" if p_base else "none"
                disagreements.append(f"- r{r['i']} play: baseline {base_play} · Jev {j_pscore:.2f} ({j_kind})")
        write_needed += jev_write

    mode_agree = sum(b == j for b, j in mode_pairs) / len(mode_pairs) if mode_pairs else 0.0
    mode_confusions = Counter(f"{b}→{j}" for b, j in mode_pairs if b != j).most_common(5)
    jev_ms = [a["ms"] for a in answers if "answers" in a]
    base_ms = [r["usage"]["total_ms"] for r in rounds]
    jev_tokens = sum(a.get("usage", {}).get("input_tokens", 0) for a in answers)
    jev_usd = jev_tokens * JEV_USD_PER_MTOK / 1e6
    base_usd = sum(r["usage"]["cost_usd"] for r in rounds)
    base_in = sum(r["usage"]["input_tokens"] for r in rounds)
    mins = max(1e-9, meta.get("duration_seconds", 0) / 60 or _duration_minutes(rounds))

    out = [
        f"# Jev spike: {meta['input']}",
        "",
        f"Baseline fast lane `{meta['fast']}` · Jev `{JEV_MODEL}` · {len(rounds)} rounds, "
        f"{len(ok)} compared, {len(errors)} Jev errors · YES threshold {YES}",
        "",
        "## Agreement with the baseline fast lane",
        "",
        "The baseline is not ground truth. Disagreements are listed below to read by eye.",
        "",
        f"- **mode**: agree {mode_agree:.0%} over {len(mode_pairs)} rounds · Jev confidence "
        f"p50 {_pct(mode_conf, .5):.2f} · top mismatches {', '.join(f'{k} ×{v}' for k, v in mode_confusions) or 'none'}",
        f"- **beat_break**: {_confusion(beat)}",
        f"- **lookup?**: {_confusion(look)}" if look else "- **lookup?**: not asked (no sources)",
        f"- **lookup line** (both yes): {anchor_hits}/{anchor_total} Jev line is a baseline anchor",
        f"- **lookup source** (both yes): {source_hits}/{source_total}",
        f"- **play?**: {_confusion(play)}" if play else "- **play?**: never allowed this run",
        f"- **play kind** (both yes): {kind_hits}/{kind_total}",
        "",
        "## Latency and cost",
        "",
        "| | p50 ms | p95 ms | input tokens | $ total | $ / hour of talk |",
        "|---|---|---|---|---|---|",
        f"| baseline fast lane | {_pct(base_ms, .5):.0f} | {_pct(base_ms, .95):.0f} | {base_in:,} | "
        f"{base_usd:.4f} | {base_usd / mins * 60:.3f} |",
        f"| Jev gate | {_pct(jev_ms, .5):.0f} | {_pct(jev_ms, .95):.0f} | {jev_tokens:,} | "
        f"{jev_usd:.4f} | {jev_usd / mins * 60:.3f} |",
        "",
        f"**Gate effect:** Jev says something needs writing (topic change, lookup or play) in "
        f"{write_needed}/{len(ok)} rounds. With Jev in front, the text model would run in "
        f"{write_needed / max(1, len(ok)):.0%} of rounds instead of all of them.",
        "",
    ]
    if errors:
        out += ["## Jev errors", "", *[f"- {e}" for e in errors[:10]], ""]
    out += ["## Disagreements (lookup / play)", "", *(disagreements or ["- none"]), ""]
    return "\n".join(out)


def jev_lookup(ans: dict[str, Any]) -> tuple[bool, str, float] | None:
    """(fire?, best line id, score) from either question variant; None when
    lookups weren't asked this round."""
    if "lookup" in ans:
        return ans["lookup"]["noul"] > YES, ans["lookup_line"]["choice"], ans["lookup"]["noul"]
    best: tuple[float, str] | None = None
    if any(k.startswith("claim_") for k in ans):  # v3: any public term or world claim
        for key, a in ans.items():
            if key.startswith(("term_", "claim_")):
                line_id = key.split("_")[1]
                if best is None or a["noul"] > best[0]:
                    best = (a["noul"], line_id)
        return (best[0] > YES, best[1], best[0]) if best is not None else None
    for key, a in ans.items():
        if not key.startswith("names_"):
            continue
        line_id = key.removeprefix("names_")
        score = a["noul"] * (1 - ans[f"seen_{line_id}"]["noul"])
        if best is None or score > best[0]:
            best = (score, line_id)
    if best is None:
        return None
    return best[0] > LOOKUP_YES, best[1], best[0]


def jev_play(ans: dict[str, Any], r: dict[str, Any]) -> tuple[bool, str, float] | None:
    """(fire?, kind, score); None when no play kind was allowed this round."""
    if "play" in ans:
        return ans["play"]["noul"] > YES, ans["play_kind"]["choice"], ans["play"]["noul"]
    if not any(k in KIND_CRITERIA for k in r["allowed_kinds"]):
        return None
    best = max(
        ((a["noul"], k.split("_")[1]) for k, a in ans.items() if k.startswith("pk_")),
        default=(0.0, "-"),
    )
    return best[0] > PLAY_YES, best[1], best[0]


def _line_text(r: dict[str, Any], line_id: str) -> str:
    for l in r["lines"]:
        if l["id"] == line_id:
            return f"“{l['text'][:80]}”"
    return "-"


def _duration_minutes(rounds: list[dict[str, Any]]) -> float:
    ids: dict[str, str] = {}
    for r in rounds:
        for l in r["lines"]:
            ids.setdefault(l["id"], l["ts"])
    stamps = sorted(t for t in ids.values() if t)
    offsets = [float(t[1:-1]) for t in stamps if t.startswith("+") and t.endswith("s")]
    if offsets:  # scripts carry synthesized "+12.34s" offsets
        return max(offsets) / 60
    try:
        a, b = datetime.fromisoformat(stamps[0]), datetime.fromisoformat(stamps[-1])
        return (b - a).total_seconds() / 60
    except (IndexError, ValueError):
        return 0.0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="config/config.yaml")
    ap.add_argument("--yes-send-transcript", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record", help="replay through the real fast lane and save every round")
    rec.add_argument("--session")
    rec.add_argument("--fixture", action="store_true")
    rec.add_argument("--fast", help="lane override, e.g. openrouter:openai/gpt-oss-120b")
    rec.add_argument("--sources", default="wikipedia,web")
    rec.add_argument("--out", default="bench/jev-spike")
    j = sub.add_parser("jev", help="ask Jev about every recorded round and write report.md")
    j.add_argument("run", help="a bench/jev-spike/<ts> folder from `record`")
    j.add_argument("--concurrency", type=int, default=8)
    j.add_argument("--lookup", choices=("v1", "v2", "v3"), default="v3", help="lookup question wording (v1 = one noul)")
    args = ap.parse_args()
    if args.cmd == "record":
        asyncio.run(record(args))
    else:
        asyncio.run(jev(args))


if __name__ == "__main__":
    main()
