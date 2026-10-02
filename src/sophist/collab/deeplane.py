"""Deep lane: slower, smarter work on a trigger or a tap.

Actions (docs/sidekick-plan.md §3.2):
- lookup      retrieval (notes / wikipedia / web) → compressed `fact` play
- fact_check  retrieval → verdict (supports | contradicts | unclear) `check` play
- respond     3-part scaffold for answering a line → `scaffold` play; with
              no line and no text, for chiming in on the current topic
- explain     short definition, notes first → `explain` play
- catch_up    grounded recap of the recent conversation → `catchup` play
- followup    a question about a shown card → `answer` play threaded under it

Auto triggers from the fast lane go through LookupDedup + LookupBudget
and only publish when the result is relevant (quiet by default). Tap
actions (`act`) bypass cooldown and budget, report progress with
`brain.act_state` (running → done | error) and publish a play with
origin "tap" and the request id.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from ..event_bus import EventBus, Topics
from .modes import DEFAULT_TONE, TONE_FRAGMENTS, budget_factor
from .plays import (
    QUOTE_MAX,
    TITLE_MAX,
    BufferedLine,
    Play,
    Trigger,
    clip,
    excerpt,
    find_quote,
    render_quote_bullet,
)
from .providers import SettingsError
from .state import ANON_USER_LABEL

if TYPE_CHECKING:
    from .goal import GoalStore
    from .ledger import BrainLedger
    from .providers import BrainSettings, CompletionResult
    from .retrieval import LookupSource, Passage
    from .state import BrainState
    from .triggers import LookupBudget, LookupDedup

logger = structlog.get_logger(__name__)

ACTIONS: tuple[str, ...] = ("lookup", "fact_check", "respond", "explain", "catch_up", "followup")

_SOURCE_TIMEOUT_SECONDS = 12.0
_CATCH_UP_LINES = 80
_CHIME_IN_LINES = 20
_MAX_CONCURRENT = 2


class ActionError(Exception):
    """A tap action that can't complete; the message is shown to the user."""


@dataclass
class _Run:
    """Accumulates cost/latency across the calls of one action."""

    started: float = field(default_factory=time.perf_counter)
    cost_usd: float = 0.0
    provider: str = ""
    model: str = ""

    def add(self, result: CompletionResult) -> None:
        self.cost_usd += result.usage.cost_usd
        self.provider = result.usage.provider
        self.model = result.usage.model

    @property
    def latency_ms(self) -> int:
        return round((time.perf_counter() - self.started) * 1000)


# ── Prompts + schemas ──────────────────────────────────────────────────────

_QUERY_SYSTEM = """Pick what to search for so someone in a live conversation understands the TARGET line. Reply with JSON only.
query: 1-6 search words naming the specific thing (a product, company, person, term, ticket, or the claim). Not a paraphrase of the whole sentence.
quote: the exact words from the TARGET line that name it."""

_QUERY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"query": {"type": "string"}, "quote": {"type": "string"}},
    "required": ["query", "quote"],
    "additionalProperties": False,
}

_LOOKUP_SYSTEM = """You turn search results into a note for someone in a live conversation. Reply with JSON only.
passage: the number of the passage that is about QUERY as the conversation uses it, or 0 if none is.
title: one line, at most 90 characters, the most useful fact from that passage for this conversation. Concrete; no "This article".
body: at most 3 short lines with only facts stated in that passage. No advice, no speculation."""

_LOOKUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"passage": {"type": "integer"}, "title": {"type": "string"}, "body": {"type": "string"}},
    "required": ["passage", "title", "body"],
    "additionalProperties": False,
}

_CHECK_SYSTEM = """You fact-check one claim from a live conversation against search results. Reply with JSON only.
verdict: supports if the passages back the claim, contradicts if they conflict with it, unclear if they don't settle it.
passage: the number of the passage that best settles it, or 0 if none does.
title: one line, at most 90 characters, stating what the sources say about the claim.
body: at most 3 short lines citing what the passages say. Only facts stated in the passages."""

_CHECK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["supports", "contradicts", "unclear"]},
        "passage": {"type": "integer"},
        "title": {"type": "string"},
        "body": {"type": "string"},
    },
    "required": ["verdict", "passage", "title", "body"],
    "additionalProperties": False,
}

_RESPOND_SYSTEM = """The user asked for help responding to the TARGET line in a live conversation. Reply with JSON only.
title: one line, at most 90 characters, naming what to respond to.
bullets: exactly 3 lines the user could actually say, each under 120 characters: first person, natural spoken English, each taking a different angle (agree and add, push back, ask). No "You could" preamble, no labels. Ground them in what was said; never invent facts, numbers or history.
quote: the exact words from the TARGET line being responded to."""

_CHIME_IN_SYSTEM = """The user wants to chime in on what is being discussed now in a live conversation. Reply with JSON only.
title: one line, at most 90 characters, naming the thread the user is joining.
bullets: exactly 3 lines the user could actually say, each under 120 characters: first person, natural spoken English, each taking a different angle (agree and add, push back, ask). Speak to where the conversation stands now, not to one passing remark. No "You could" preamble, no labels. Ground them in what was said; never invent facts, numbers or history."""

_CHIME_IN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "bullets": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
    },
    "required": ["title", "bullets"],
    "additionalProperties": False,
}

_RESPOND_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "bullets": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        "quote": {"type": "string"},
    },
    "required": ["title", "bullets", "quote"],
    "additionalProperties": False,
}

_RESPOND_STANCE: dict[str, str] = {
    "debate": "Stance: address the claim directly with evidence, a counter, or a sharper version of the user's point.",
    "interview_candidate": "Stance: three openers the user could say (set the context, what they did, the result).",
    "interview_interviewer": "Stance: a follow-up that digs into the answer.",
    "meeting": "Stance: move toward a decision, owner or next step.",
    "support": "Stance: acknowledge the issue, next step, what to confirm.",
    "casual": "Stance: light and friendly.",
    "unknown": "Stance: clear and constructive.",
}

_EXPLAIN_SYSTEM = """Explain a term from a live conversation in plain words, as the conversation uses it. Reply with JSON only.
passage: the number of the passage you relied on, or 0 if no passage is about this meaning of the term.
title: "<term>: <definition>" in one line, at most 90 characters.
body: at most 2 short lines on how the term applies here, using only what the transcript and that passage say."""

_EXPLAIN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"passage": {"type": "integer"}, "title": {"type": "string"}, "body": {"type": "string"}},
    "required": ["passage", "title", "body"],
    "additionalProperties": False,
}

_CATCHUP_SYSTEM = """Catch someone up on a live conversation they drifted from. Reply with JSON only.
topic: one present-tense sentence, at most 90 characters, on what is being discussed now.
bullets: 3-6 key points in order, each with text (under 100 characters, neutral) and quote (exact words from the transcript that back it, without the [id] or speaker)."""

_CATCHUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "topic": {"type": "string"},
        "bullets": {
            "type": "array",
            "maxItems": 6,
            "items": {
                "type": "object",
                "properties": {"text": {"type": "string"}, "quote": {"type": "string"}},
                "required": ["text", "quote"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["topic", "bullets"],
    "additionalProperties": False,
}


_FOLLOWUP_SYSTEM = """The user tapped a card the sidekick showed during a live conversation and asked a follow-up question about it. Reply with JSON only.
passage: the number of the passage you relied on, or 0 if none applies.
title: one line, at most 90 characters, answering the question directly.
body: at most 4 short lines. Use only the card, the transcript and the passages; if they don't settle it, say so in one line. Never invent facts, numbers or quotes."""

_FOLLOWUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"passage": {"type": "integer"}, "title": {"type": "string"}, "body": {"type": "string"}},
    "required": ["passage", "title", "body"],
    "additionalProperties": False,
}


def _transcript(lines: Sequence[BufferedLine], target_id: str | None = None) -> str:
    out = []
    for l in lines:
        mark = " [user]" if l.is_user else ""
        tgt = "   <TARGET" if target_id is not None and l.id == target_id else ""
        out.append(f"[{l.id}] {l.speaker}{mark}: {l.text}{tgt}")
    return "\n".join(out)


def _sayable_bullets(data: dict[str, Any]) -> list[str]:
    bullets = [clip(str(b), 160) for b in (data.get("bullets") or []) if str(b).strip()][:3]
    if not bullets:
        raise ActionError("The model didn't return anything usable; try again.")
    return bullets


def _chosen_passage(data: dict[str, Any], passages: Sequence[Passage]) -> Passage | None:
    """The passage the model says it used (1-based), or None for 0 /
    out-of-range / missing. Source attribution follows this, so a play
    never links to a result the model ignored."""
    try:
        n = int(data.get("passage") or 0)
    except (TypeError, ValueError):
        return None
    return passages[n - 1] if 1 <= n <= len(passages) else None


def _passages_block(passages: Sequence[Passage]) -> str:
    return "\n\n".join(
        f"[{i + 1}] {p.title} ({p.source})\n{p.body[:700]}" for i, p in enumerate(passages)
    )


# ── Lane ───────────────────────────────────────────────────────────────────


class DeepLane:
    def __init__(
        self,
        *,
        bus: EventBus,
        settings: BrainSettings,
        ledger: BrainLedger,
        state: BrainState,
        goal_store: GoalStore,
        sources: dict[str, LookupSource],
        budget: LookupBudget,
        dedup: LookupDedup,
    ) -> None:
        self._bus = bus
        self._settings = settings
        self._ledger = ledger
        self._state = state
        self._goal_store = goal_store
        self._sources = sources
        self._budget = budget
        self._dedup = dedup
        self._tasks: set[asyncio.Task[Any]] = set()
        self._sem = asyncio.Semaphore(_MAX_CONCURRENT)

    @property
    def source_names(self) -> list[str]:
        return list(self._sources.keys())

    @property
    def busy(self) -> bool:
        """Any deep-lane work in flight (streaming partials yield to it)."""
        return bool(self._tasks)

    async def stop(self) -> None:
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def wait_idle(self) -> None:
        """Test helper: wait for in-flight work."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ── Auto triggers (from the fast lane) ─────────────────────────────────

    def submit_trigger(self, trigger: Trigger) -> bool:
        """Queue a verified trigger. False when deduped or over budget."""
        if trigger.source not in self._sources:
            return False
        if not self._dedup.fresh(trigger.query, trigger.source):
            logger.debug("brain.deep.dedup_skip", query=trigger.query, source=trigger.source)
            return False
        if not self._budget.allow(budget_factor(self._goal_store.current.chattiness)):
            logger.info("brain.deep.budget_exhausted", query=trigger.query, used=self._budget.used_in_window)
            return False
        self._spawn(self._run_trigger(trigger))
        return True

    async def _run_trigger(self, trigger: Trigger) -> Play | None:
        try:
            async with self._sem:
                anchor = self._state.line(trigger.anchor_id)
                context = self._state.lines_around(trigger.anchor_id) or ([anchor] if anchor else [])
                action = "fact_check" if trigger.kind == "fact_check" else "lookup"
                order = [trigger.source] + [s for s in self._sources if s != trigger.source]
                return await self._lookup_or_check(
                    action=action,
                    query=trigger.query,
                    quote=trigger.quote,
                    anchor_id=trigger.anchor_id,
                    context=context,
                    order=order,
                    origin="auto",
                    request_id=None,
                )
        except (ActionError, SettingsError) as e:
            logger.info("brain.deep.trigger_dropped", query=trigger.query, reason=str(e))
            return None
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("brain.deep.trigger_crashed", query=trigger.query)
            return None

    # ── Tap actions ────────────────────────────────────────────────────────

    def act(
        self, action: str, anchor_utterance_id: str | None, text: str | None, play_id: str | None = None
    ) -> str:
        """Start a tap action in the background. Returns the request id."""
        if action not in ACTIONS:
            raise ValueError(f"action must be one of: {', '.join(ACTIONS)}")
        request_id = self._state.next_request_id()
        self._spawn(self.run_action(request_id, action, anchor_utterance_id, text, play_id))
        return request_id

    async def run_action(
        self,
        request_id: str,
        action: str,
        anchor_utterance_id: str | None,
        text: str | None,
        play_id: str | None = None,
    ) -> Play | None:
        text = (text or "").strip() or None
        anchor_id = anchor_utterance_id
        try:
            if action == "catch_up":
                latest = self._state.recent_lines(1)
                anchor_id = latest[-1].id if latest else anchor_id
                await self._act_state(request_id, action, anchor_id, "running", "Catching you up…")
                play = await self._catch_up(request_id)
            elif action == "respond" and anchor_id is None and text is None:
                latest = self._state.recent_lines(1)
                anchor_id = latest[-1].id if latest else None
                await self._act_state(request_id, action, anchor_id, "running", "Drafting ways to chime in…")
                play = await self._chime_in(request_id)
            elif action == "followup":
                play = await self._followup(request_id, play_id, text)
                anchor_id = play.anchor_utterance_id
            else:
                context, anchor = self._context(anchor_id, text)
                if anchor is not None:
                    anchor_id = anchor.id
                if action == "respond":
                    await self._act_state(request_id, action, anchor_id, "running", "Drafting ways to respond…")
                    play = await self._respond(request_id, context, anchor, text)
                elif action == "explain":
                    play = await self._explain(request_id, context, anchor, text)
                else:
                    play = await self._tap_lookup(request_id, action, context, anchor, text)
            await self._act_state(request_id, action, anchor_id, "done", play.title)
            return play
        except (ActionError, SettingsError) as e:
            await self._act_state(request_id, action, anchor_id, "error", str(e))
            return None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("brain.deep.action_crashed", action=action, request_id=request_id)
            await self._act_state(request_id, action, anchor_id, "error", f"Something went wrong: {e}")
            return None

    async def _act_state(
        self, request_id: str, action: str, anchor_id: str | None, state: str, message: str
    ) -> None:
        await self._bus.publish(
            Topics.BRAIN_ACT_STATE,
            {
                "request_id": request_id,
                "action": action,
                "anchor_utterance_id": anchor_id,
                "state": state,
                "message": message,
                "ts": datetime.now(UTC).isoformat(),
            },
        )

    def _context(
        self, anchor_id: str | None, text: str | None
    ) -> tuple[list[BufferedLine], BufferedLine | None]:
        if anchor_id:
            anchor = self._state.line(anchor_id)
            if anchor is None:
                if text is None:
                    raise ActionError("That line is no longer in memory; tap a more recent line.")
            else:
                return self._state.lines_around(anchor.id), anchor
        if text is None:
            raise ActionError("Tap a line or select some text first.")
        recent = self._state.recent_lines(15)
        return recent, (recent[-1] if recent else None)

    # ── LLM helper ─────────────────────────────────────────────────────────

    async def _call(
        self,
        run: _Run,
        *,
        action: str,
        system: str,
        user: str,
        schema: dict[str, Any],
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        provider, sel = self._settings.resolve("deep")
        lane_cfg = self._settings.lane_config("deep")
        result = await provider.complete_json(
            model=sel.model,
            system=system,
            user=user,
            schema=schema,
            schema_name=action,
            max_tokens=max_tokens or lane_cfg.max_tokens,
            temperature=lane_cfg.temperature,
        )
        await self._ledger.record(lane="deep", action=action, result=result, system=system, user=user)
        run.add(result)
        if result.data is None:
            raise ActionError(f"The deep-lane model call failed: {result.usage.error or 'no JSON reply'}")
        return result.data

    def _goal_line(self) -> str:
        goal = self._goal_store.current
        return f"GOAL: {goal.text}\n" if goal.text else ""

    # ── Retrieval ──────────────────────────────────────────────────────────

    async def _retrieve(self, query: str, order: Sequence[str]) -> tuple[str | None, list[Passage]]:
        for name in order:
            source = self._sources.get(name)
            if source is None:
                continue
            try:
                passages = await asyncio.wait_for(source.query(query, k=2), _SOURCE_TIMEOUT_SECONDS)
            except (TimeoutError, Exception):
                logger.warning("brain.deep.source_failed", source=name, query=query)
                continue
            if passages:
                return name, list(passages)
        return None, []

    def _order(self, action: str) -> list[str]:
        prefs = {
            "lookup": ["notes", "wikipedia", "web"],
            "fact_check": ["web", "wikipedia", "notes"],
            "explain": ["notes", "wikipedia", "web"],
        }[action]
        return [s for s in prefs if s in self._sources]

    # ── Actions ────────────────────────────────────────────────────────────

    async def _pick_query(
        self, run: _Run, action: str, context: list[BufferedLine], anchor: BufferedLine
    ) -> tuple[str, str]:
        data = await self._call(
            run,
            action=action,
            system=_QUERY_SYSTEM,
            user=f"{self._goal_line()}TRANSCRIPT:\n{_transcript(context, anchor.id)}",
            schema=_QUERY_SCHEMA,
            max_tokens=80,
        )
        query = " ".join(str(data.get("query") or "").split())[:80]
        if not query:
            raise ActionError("Couldn't find anything specific to look up in that line.")
        found = find_quote(str(data.get("quote") or ""), [anchor])
        quote = found[1] if found else excerpt(anchor.text)
        return query, quote

    async def _tap_lookup(
        self,
        request_id: str,
        action: str,
        context: list[BufferedLine],
        anchor: BufferedLine | None,
        text: str | None,
    ) -> Play:
        run = _Run()
        anchor_id = anchor.id if anchor else None
        if text is not None:
            query = text[:120]
            found = find_quote(text, context, prefer_id=anchor_id)
            quote = found[1] if found else (excerpt(anchor.text) if anchor else "")
            if found:
                anchor = found[0]
        else:
            assert anchor is not None
            what = "check" if action == "fact_check" else "look up"
            await self._act_state(request_id, action, anchor.id, "running", f"Finding what to {what}…")
            query, quote = await self._pick_query(run, action, context, anchor)
        order = self._order(action)
        if not order:
            raise ActionError("No lookup sources are on; turn one on in Settings → Lookups.")
        verb = "Checking" if action == "fact_check" else "Looking up"
        where = order[0] if len(order) == 1 else " / ".join(order)
        await self._act_state(
            request_id, action, anchor.id if anchor else anchor_id, "running", f'{verb} "{clip(query, 60)}" on {where}…'
        )
        play = await self._lookup_or_check(
            action=action,
            query=query,
            quote=quote,
            anchor_id=anchor.id if anchor else anchor_id,
            context=context,
            order=order,
            origin="tap",
            request_id=request_id,
            run=run,
        )
        if play is None:
            raise ActionError(f'Nothing relevant found for "{clip(query, 60)}".')
        return play

    async def _lookup_or_check(
        self,
        *,
        action: str,
        query: str,
        quote: str,
        anchor_id: str | None,
        context: list[BufferedLine],
        order: Sequence[str],
        origin: str,
        request_id: str | None,
        run: _Run | None = None,
    ) -> Play | None:
        run = run or _Run()
        source_name, passages = await self._retrieve(query, order)
        if not passages:
            if origin == "tap":
                raise ActionError(f'No results for "{clip(query, 60)}" on {", ".join(order) or "any source"}.')
            logger.info("brain.deep.trigger_no_results", query=query, sources=list(order))
            return None
        user = (
            f"{self._goal_line()}QUERY: {query}\nFROM THE CONVERSATION: \"{quote}\"\n\n"
            f"TRANSCRIPT:\n{_transcript(context[-10:], anchor_id)}\n\nPASSAGES:\n{_passages_block(passages)}"
        )
        if action == "fact_check":
            data = await self._call(run, action=action, system=_CHECK_SYSTEM, user=user, schema=_CHECK_SCHEMA)
            verdict = str(data.get("verdict") or "unclear")
            if verdict not in ("supports", "contradicts", "unclear"):
                verdict = "unclear"
            chosen = _chosen_passage(data, passages)
            if chosen is None:
                verdict = "unclear"
            if origin == "auto" and verdict == "unclear":
                return None  # quiet: an inconclusive auto check isn't worth a chip
            kind = "check"
        else:
            data = await self._call(run, action=action, system=_LOOKUP_SYSTEM, user=user, schema=_LOOKUP_SCHEMA)
            chosen = _chosen_passage(data, passages)
            if chosen is None:
                return None  # grounded or nothing
            verdict = None
            kind = "fact"
        title = clip(str(data.get("title") or ""), TITLE_MAX)
        if not title:
            return None
        top = chosen or passages[0]
        play = Play(
            id=self._state.next_play_id(),
            kind=kind,
            title=title,
            body=str(data.get("body") or "").strip()[:600],
            quote=quote,
            anchor_utterance_id=anchor_id,
            source=top.source or source_name or "web",
            url=top.url_or_path or None,
            verdict=verdict,
            origin=origin,
            request_id=request_id,
            lane="deep",
            provider=run.provider,
            model=run.model,
            latency_ms=run.latency_ms,
            cost_usd=round(run.cost_usd, 6),
        )
        await self._state.publish_play(play)
        return play

    async def _respond(
        self,
        request_id: str,
        context: list[BufferedLine],
        anchor: BufferedLine | None,
        text: str | None,
    ) -> Play:
        if anchor is None:
            raise ActionError("Nothing to respond to yet.")
        run = _Run()
        focus = f'\nFOCUS ON: "{text}"' if text else ""
        user = f"{self._respond_frame()}{focus}\n\nTRANSCRIPT:\n{_transcript(context, anchor.id)}"
        data = await self._call(run, action="respond", system=_RESPOND_SYSTEM, user=user, schema=_RESPOND_SCHEMA)
        bullets = _sayable_bullets(data)
        found = find_quote(str(data.get("quote") or ""), [anchor])
        quote = excerpt(found[1], QUOTE_MAX) if found else excerpt(anchor.text)
        play = Play(
            id=self._state.next_play_id(),
            kind="scaffold",
            title=clip(str(data.get("title") or f"Responding to {anchor.speaker}"), TITLE_MAX),
            body="\n".join(bullets),
            quote=quote,
            anchor_utterance_id=anchor.id,
            source="model",
            origin="tap",
            request_id=request_id,
            lane="deep",
            provider=run.provider,
            model=run.model,
            latency_ms=run.latency_ms,
            cost_usd=round(run.cost_usd, 6),
        )
        await self._state.publish_play(play)
        return play

    async def _chime_in(self, request_id: str) -> Play:
        """`respond` with no line: three ways into the current topic. The card
        has no quote and sits under the latest line."""
        lines = self._state.recent_lines(_CHIME_IN_LINES)
        if not lines:
            raise ActionError("Nothing to chime in on yet.")
        run = _Run()
        topic_text = str((self._state.topic or {}).get("topic") or "").strip()
        topic_line = f"\nTOPIC NOW: {topic_text}" if topic_text else ""
        user = f"{self._respond_frame()}{topic_line}\n\nTRANSCRIPT:\n{_transcript(lines)}"
        data = await self._call(run, action="respond", system=_CHIME_IN_SYSTEM, user=user, schema=_CHIME_IN_SCHEMA)
        bullets = _sayable_bullets(data)
        play = Play(
            id=self._state.next_play_id(),
            kind="scaffold",
            title=clip(str(data.get("title") or topic_text or "Ways to chime in"), TITLE_MAX),
            body="\n".join(bullets),
            quote="",
            anchor_utterance_id=lines[-1].id,
            source="model",
            origin="tap",
            request_id=request_id,
            lane="deep",
            provider=run.provider,
            model=run.model,
            latency_ms=run.latency_ms,
            cost_usd=round(run.cost_usd, 6),
        )
        await self._state.publish_play(play)
        return play

    def _respond_frame(self) -> str:
        """Goal, user label, mode stance and tone, shared by both respond prompts."""
        goal = self._goal_store.current
        topic = self._state.topic or {}
        mode = goal.mode_override or str(topic.get("mode") or "unknown")
        tone = goal.tone_override or str(topic.get("tone") or DEFAULT_TONE)
        return (
            f"{self._goal_line()}USER: {ANON_USER_LABEL}\n{_RESPOND_STANCE.get(mode, _RESPOND_STANCE['unknown'])}\n"
            f"{TONE_FRAGMENTS.get(tone, TONE_FRAGMENTS[DEFAULT_TONE])}"
        )

    async def _explain(
        self,
        request_id: str,
        context: list[BufferedLine],
        anchor: BufferedLine | None,
        text: str | None,
    ) -> Play:
        run = _Run()
        anchor_id = anchor.id if anchor else None
        if text is not None:
            term = text[:80]
            found = find_quote(text, context, prefer_id=anchor_id)
            quote = found[1] if found else (excerpt(anchor.text) if anchor else "")
        else:
            assert anchor is not None
            await self._act_state(request_id, "explain", anchor_id, "running", "Finding the term to explain…")
            term, quote = await self._pick_query(run, "explain", context, anchor)
        await self._act_state(request_id, "explain", anchor_id, "running", f'Explaining "{clip(term, 60)}"…')
        order = self._order("explain")
        if not order:
            raise ActionError("No lookup sources are on; turn one on in Settings → Lookups.")
        source_name, passages = await self._retrieve(term, order)
        if not passages:
            # Without a source the model can only paraphrase the transcript
            # back, which is worse than saying so.
            raise ActionError(f'Nothing found for "{clip(term, 60)}" on {", ".join(order)}.')
        user = (
            f"{self._goal_line()}TERM: {term}\n\nTRANSCRIPT:\n{_transcript(context[-8:], anchor_id)}"
            f"\n\nPASSAGES:\n{_passages_block(passages)}"
        )
        data = await self._call(run, action="explain", system=_EXPLAIN_SYSTEM, user=user, schema=_EXPLAIN_SCHEMA, max_tokens=200)
        title = clip(str(data.get("title") or ""), TITLE_MAX)
        if not title:
            raise ActionError(f'Couldn\'t explain "{clip(term, 60)}".')
        top = _chosen_passage(data, passages)
        play = Play(
            id=self._state.next_play_id(),
            kind="explain",
            title=title,
            body=str(data.get("body") or "").strip()[:400],
            quote=quote,
            anchor_utterance_id=anchor_id,
            source=(top.source or source_name or "web") if top else "model",
            url=(top.url_or_path or None) if top else None,
            origin="tap",
            request_id=request_id,
            lane="deep",
            provider=run.provider,
            model=run.model,
            latency_ms=run.latency_ms,
            cost_usd=round(run.cost_usd, 6),
        )
        await self._state.publish_play(play)
        return play

    async def _followup(self, request_id: str, play_id: str | None, question: str | None) -> Play:
        if not question:
            raise ActionError("Type a question about the card first.")
        parent = self._state.find_play(play_id) if play_id else None
        if parent is None:
            raise ActionError("That card is no longer in memory; open a more recent one.")
        run = _Run()
        anchor_id = str(parent.get("anchor_utterance_id") or "") or None
        context = self._state.lines_around(anchor_id) if anchor_id else []
        if not context:
            context = self._state.recent_lines(10)
        await self._act_state(request_id, "followup", anchor_id, "running", f'Digging into "{clip(question, 60)}"…')
        order = self._order("lookup")
        source_name, passages = await self._retrieve(question, order) if order else (None, [])
        card = f"CARD ({parent.get('kind')}): {parent.get('title')}\n{parent.get('body') or ''}".strip()
        if parent.get("quote"):
            card += f'\nCARD QUOTE: "{parent["quote"]}"'
        block = f"\n\nPASSAGES:\n{_passages_block(passages)}" if passages else ""
        user = (
            f"{self._goal_line()}{card}\n\nQUESTION: {question}\n\n"
            f"TRANSCRIPT:\n{_transcript(context[-10:], anchor_id)}{block}"
        )
        data = await self._call(
            run, action="followup", system=_FOLLOWUP_SYSTEM, user=user, schema=_FOLLOWUP_SCHEMA, max_tokens=300
        )
        headline = clip(str(data.get("title") or ""), TITLE_MAX)
        if not headline:
            raise ActionError("The model didn't return an answer; try rephrasing the question.")
        lines = [headline] + [ln.strip() for ln in str(data.get("body") or "").splitlines() if ln.strip()][:4]
        top = _chosen_passage(data, passages)
        play = Play(
            id=self._state.next_play_id(),
            kind="answer",
            title=clip(question, TITLE_MAX),
            body="\n".join(lines)[:700],
            quote=str(parent.get("quote") or ""),
            anchor_utterance_id=anchor_id,
            source=(top.source or source_name or "web") if top else "model",
            url=(top.url_or_path or None) if top else None,
            origin="tap",
            request_id=request_id,
            lane="deep",
            provider=run.provider,
            model=run.model,
            latency_ms=run.latency_ms,
            cost_usd=round(run.cost_usd, 6),
            parent_id=str(parent["id"]),
        )
        await self._state.publish_play(play)
        return play

    async def _catch_up(self, request_id: str) -> Play:
        lines = self._state.recent_lines(_CATCH_UP_LINES)
        if not lines:
            raise ActionError("Nothing has been said yet.")
        run = _Run()
        user = f"{self._goal_line()}TRANSCRIPT:\n{_transcript(lines)}"
        data = await self._call(run, action="catch_up", system=_CATCHUP_SYSTEM, user=user, schema=_CATCHUP_SCHEMA, max_tokens=600)
        bullets: list[str] = []
        items = data.get("bullets")
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            point = clip(str(item.get("text") or ""), 120)
            found = find_quote(str(item.get("quote") or ""), lines)
            if not point or found is None:
                continue  # unverifiable bullets are dropped, not shown
            line, span = found
            bullets.append(f"{point} — {render_quote_bullet(line, excerpt(span, 100))}")
        if not bullets:
            raise ActionError("Couldn't build a grounded recap yet; try again in a moment.")
        play = Play(
            id=self._state.next_play_id(),
            kind="catchup",
            title=clip(str(data.get("topic") or "Catch-up"), TITLE_MAX),
            body="\n".join(bullets),
            quote="",
            anchor_utterance_id=lines[-1].id,
            source="model",
            origin="tap",
            request_id=request_id,
            lane="deep",
            provider=run.provider,
            model=run.model,
            latency_ms=run.latency_ms,
            cost_usd=round(run.cost_usd, 6),
        )
        await self._state.publish_play(play)
        return play
