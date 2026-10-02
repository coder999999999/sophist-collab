"""WP11: the Jev decision gate in front of the fast lane."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from brain_fakes import FakeClock, FakeSource, ScriptedProvider, fast_reply, make_pipeline, utt

from sophist.collab.gate import build_request, candidate_terms
from sophist.collab.jev import JevClient, JevResult
from sophist.collab.plays import BufferedLine
from sophist.collab.providers import CallUsage, SettingsError
from sophist.config import (
    BrainConfig,
    CollabConfig,
    Config,
    DeepLaneConfig,
    FastLaneConfig,
    JevGateConfig,
)
from sophist.event_bus import EventBus, Topics

LONG = "we tested rollback on staging last week and it took about four minutes end to end honestly"

Answers = Callable[[dict[str, Any]], dict[str, dict[str, Any]] | None]


def quiet(questions: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Jev says: nothing changed, nothing to look up, no play."""
    out: dict[str, dict[str, Any]] = {}
    for qid, q in questions.items():
        if q["type"] == "noul":
            out[qid] = {"type": "noul", "noul": 0.05}
        elif qid == "mode":
            out[qid] = {"type": "choice", "choice": "meeting", "confidence": 0.95}
        else:
            first = next(iter(q["criteria"]))
            out[qid] = {"type": "choice", "choice": first, "confidence": 0.9}
    return out


def with_(**nouls: float) -> Answers:
    def answer(questions: dict[str, Any]) -> dict[str, dict[str, Any]]:
        out = quiet(questions)
        for qid, value in nouls.items():
            if qid in questions:
                out[qid] = {"type": "noul", "noul": value}
        return out

    return answer


class FakeJev:
    model = "jev-test"

    def __init__(self, answers: Answers = quiet, *, available: bool = True) -> None:
        self.answers = answers
        self.available = available
        self.calls: list[dict[str, Any]] = []

    def availability(self) -> tuple[bool, str | None]:
        return (True, None) if self.available else (False, "Set the TYPESAFE_API_KEY environment variable.")

    async def ask(self, state: Any, questions: dict[str, dict[str, Any]]) -> JevResult:
        self.calls.append({"state": state, "questions": questions})
        answers = self.answers(questions)
        usage = CallUsage(provider="typesafe", model=self.model, input_tokens=300, total_ms=150.0, ok=answers is not None)
        return JevResult(answers=answers, usage=usage)

    async def aclose(self) -> None:
        return None


def gate_config(enabled: bool = True, consent: bool = True) -> Config:
    return Config(
        brain=BrainConfig(
            # No draft period: tests pin the steady-state topic rules.
            fast=FastLaneConfig(model="fast-model", topic_settle_seconds=0.0),
            deep=DeepLaneConfig(model="deep-model"),
            cloud_transcript_consent=consent,
            jev=JevGateConfig(enabled=enabled),
        ),
        collab=CollabConfig(),
    )


def gated(jev: FakeJev, provider: ScriptedProvider, **kw: Any) -> Any:
    clock = FakeClock()
    p = make_pipeline(provider, config=kw.pop("config", gate_config()), jev=jev, clock=clock, **kw)
    return p, clock


# ── Switch ──────────────────────────────────────────────────────────────────


async def test_switch_off_means_no_jev_calls() -> None:
    jev = FakeJev()
    provider = ScriptedProvider(replies=[fast_reply()])
    p, _ = gated(jev, provider, config=gate_config(enabled=False))
    await p.ingest(utt("u1", "Alice", LONG + " " + LONG))
    assert await p.fast.run_round() is not None
    assert jev.calls == [] and len(provider.calls) == 1


async def test_nothing_to_write_skips_the_text_call() -> None:
    jev = FakeJev()
    provider = ScriptedProvider()
    provider.default = fast_reply()
    p, clock = gated(jev, provider)
    await p.ingest(utt("u1", "Alice", LONG + " " + LONG))
    await p.fast.run_round()  # first round names the topic
    assert len(provider.calls) == 1

    clock.advance(10)
    await p.ingest(utt("u2", "Bob", LONG + " " + LONG))
    r = await p.fast.run_round()
    assert r is not None and r.topic == ""
    assert len(jev.calls) == 2
    assert len(provider.calls) == 1  # gated: no text call
    assert p.fast.rounds_gated == 1


async def test_refresh_runs_a_full_round_now_and_then() -> None:
    jev = FakeJev()
    provider = ScriptedProvider()
    provider.default = fast_reply()
    p, clock = gated(jev, provider)
    await p.ingest(utt("u1", "Alice", LONG + " " + LONG))
    await p.fast.run_round()
    clock.advance(61)  # past refresh_seconds
    await p.ingest(utt("u2", "Bob", LONG + " " + LONG))
    await p.fast.run_round()
    assert len(provider.calls) == 2


async def test_topic_changes_need_beat_break_and_gap() -> None:
    jev = FakeJev(with_(beat_break=0.9))
    provider = ScriptedProvider()
    provider.default = fast_reply(topic="Whether to page the on call rotation", beat_break=True)
    provider.replies = [fast_reply(topic="Whether rollback on staging is enough")]
    p, clock = gated(jev, provider)
    await p.ingest(utt("u1", "Alice", "rollback on staging " + LONG))
    await p.fast.run_round()
    assert p.fast._topic == "Whether rollback on staging is enough"

    clock.advance(10)  # beat break, but inside the 30 s gap: gated
    await p.ingest(utt("u2", "Bob", "the on call rotation page " + LONG))
    await p.fast.run_round()
    assert len(provider.calls) == 1
    assert p.fast._topic == "Whether rollback on staging is enough"

    clock.advance(25)  # 35 s since the topic was set
    await p.ingest(utt("u3", "Bob", "the on call rotation page again " + LONG))
    r = await p.fast.run_round()
    assert len(provider.calls) == 2
    assert r is not None and r.beat_break is True
    assert p.fast._topic == "Whether to page the on call rotation"


async def test_gate_beat_break_with_a_reworded_topic_is_not_a_change() -> None:
    jev = FakeJev(with_(beat_break=0.9))
    provider = ScriptedProvider()
    provider.replies = [
        fast_reply(topic="Whether to ship the Atlas migration"),
        fast_reply(topic="Shipping the Atlas migration on Friday"),
    ]
    p, clock = gated(jev, provider)
    await p.ingest(utt("u1", "Alice", "ship the Atlas migration " + LONG))
    await p.fast.run_round()
    clock.advance(65)
    await p.ingest(utt("u2", "Bob", "Atlas migration on Friday " + LONG))
    r = await p.fast.run_round()
    assert r is not None and r.beat_break is False
    assert p.fast._topic == "Whether to ship the Atlas migration"


async def test_gate_beat_break_asks_for_the_new_subject() -> None:
    jev = FakeJev(with_(beat_break=0.9))
    provider = ScriptedProvider()
    provider.default = fast_reply()
    p, clock = gated(jev, provider)
    await p.ingest(utt("u1", "Alice", LONG + " " + LONG))
    await p.fast.run_round()
    assert "moved to a different subject" not in provider.calls[0]["user"]  # first topic: no note
    clock.advance(40)
    await p.ingest(utt("u2", "Bob", LONG + " " + LONG))
    await p.fast.run_round()
    assert "moved to a different subject in the lines from <NEW onward" in provider.calls[1]["user"]


async def test_first_topic_is_a_draft_the_next_rounds_may_rewrite() -> None:
    jev = FakeJev(quiet)  # no beat break, ever
    provider = ScriptedProvider()
    provider.replies = [
        fast_reply(topic="Speaker A's view on switching models"),
        fast_reply(topic="Whether switching models fixed the mystery bug"),
        fast_reply(topic="Something else entirely about models"),
    ]
    p, clock = gated(jev, provider)
    p.fast._cfg = p.fast._cfg.model_copy(update={"topic_settle_seconds": 60.0})
    await p.ingest(utt("u1", "Alice", "switching models twice since " + LONG))
    await p.fast.run_round()
    assert p.fast._topic == "Speaker A's view on switching models"

    clock.advance(15)  # inside the draft window: rewritten, no divider
    await p.ingest(utt("u2", "Alice", "the mystery bug came back after switching models " + LONG))
    r = await p.fast.run_round()
    assert "first draft" in provider.calls[1]["user"]
    assert r is not None and r.beat_break is False
    assert p.fast._topic == "Whether switching models fixed the mystery bug"

    clock.advance(60)  # draft window over: back to beat breaks only
    await p.ingest(utt("u3", "Alice", "models models " + LONG))
    await p.fast.run_round()
    assert p.fast._topic == "Whether switching models fixed the mystery bug"


async def test_text_topic_is_ignored_without_a_gate_beat_break() -> None:
    jev = FakeJev(with_(claim_u2=0.9))  # a lookup forces a text call, topic unchanged
    provider = ScriptedProvider()
    provider.replies = [fast_reply(topic="Whether rollback on staging is enough"), fast_reply(topic="Something else")]
    p, clock = gated(jev, provider, sources={"wikipedia": FakeSource("wikipedia")})
    p.deep.submit_trigger = lambda t: True  # type: ignore[method-assign]
    await p.ingest(utt("u1", "Alice", "rollback on staging " + LONG))
    await p.fast.run_round()
    clock.advance(40)
    await p.ingest(utt("u2", "Bob", "Postgres 12 went end of life in November 2024 " + LONG))
    r = await p.fast.run_round()
    assert len(provider.calls) == 2
    assert "TOPIC: unchanged" in provider.calls[1]["user"]
    assert r is not None and r.beat_break is False
    assert p.fast._topic == "Whether rollback on staging is enough"


# ── Mode, plays, lookups ────────────────────────────────────────────────────


async def test_gate_owns_the_mode() -> None:
    def answers(questions: dict[str, Any]) -> dict[str, dict[str, Any]]:
        out = quiet(questions)
        out["mode"] = {"type": "choice", "choice": "casual", "confidence": 0.9}
        return out

    jev = FakeJev(answers)
    provider = ScriptedProvider(replies=[fast_reply(mode="debate", mode_confidence=0.99)])
    p, _ = gated(jev, provider)
    await p.ingest(utt("u1", "Alice", LONG + " " + LONG))
    r = await p.fast.run_round()
    assert r is not None and r.mode == "casual"


async def test_only_the_gated_play_kind_reaches_the_prompt() -> None:
    jev = FakeJev(with_(play_ask_u2=0.85))
    play = {"kind": "ask", "text": "You could ask what depends on it", "quote": "at all", "anchor_id": "u2"}
    provider = ScriptedProvider()
    provider.replies = [fast_reply(), fast_reply(play=play)]
    p, clock = gated(jev, provider)
    await p.goal_store.update(mode_override="meeting", chattiness="chatty")
    await p.ingest(utt("u1", "You", "what's the rollback plan here " + LONG, is_user=True))
    await p.fast.run_round()
    clock.advance(120)
    await p.ingest(utt("u2", "Bob", "Orders don't depend on Debezium at all, it's only analytics"))
    r = await p.fast.run_round()
    prompt = provider.calls[-1]["user"]
    assert "PLAY KINDS ALLOWED: ask." in prompt
    assert "PLAY: one ask play responding to line u2." in prompt
    assert r is not None and r.play is not None and r.play.kind == "ask"


async def test_no_play_questions_while_the_user_is_talking() -> None:
    jev = FakeJev()
    provider = ScriptedProvider()
    provider.default = fast_reply()
    p, _ = gated(jev, provider)
    await p.goal_store.update(mode_override="meeting", chattiness="chatty")
    await p.ingest(utt("u1", "Bob", "Orders don't depend on Debezium at all, it's only analytics"))
    await p.ingest(utt("u2", "You", "hang on, finance reads that stream for month end close", is_user=True))
    await p.fast.run_round()
    assert not any(q.startswith("play_") for q in jev.calls[0]["questions"])


async def test_triggers_only_from_gated_lines() -> None:
    jev = FakeJev(with_(term_0=0.95))  # the first candidate term: "Postgres" on u2
    trig = lambda q, a, quote: {"kind": "lookup", "query": q, "source": "wikipedia", "quote": quote, "anchor_id": a}  # noqa: E731
    provider = ScriptedProvider()
    provider.replies = [
        fast_reply(),
        fast_reply(triggers=[trig("rollback", "u1", "rollback"), trig("Postgres 16", "u2", "Postgres")]),
    ]
    p, clock = gated(jev, provider, sources={"wikipedia": FakeSource("wikipedia")})
    submitted: list[Any] = []
    p.deep.submit_trigger = lambda t: submitted.append(t) or True  # type: ignore[method-assign]
    await p.ingest(utt("u1", "Alice", "rollback on staging " + LONG))
    await p.fast.run_round()
    clock.advance(10)
    await p.ingest(utt("u2", "Bob", "moving to Postgres 16 next week " + LONG))
    await p.fast.run_round()
    assert "LOOK UP ONLY from these lines: u2 (Postgres 16)" in provider.calls[1]["user"]
    assert [t.query for t in submitted] == ["Postgres 16"]


async def test_fired_terms_are_not_asked_again() -> None:
    jev = FakeJev(with_(term_0=0.95))
    provider = ScriptedProvider()
    provider.default = fast_reply()
    p, clock = gated(jev, provider, sources={"wikipedia": FakeSource("wikipedia")})
    p.deep.submit_trigger = lambda t: True  # type: ignore[method-assign]
    await p.ingest(utt("u1", "Alice", "we use Datadog " + LONG))
    await p.fast.run_round()
    asked = [q["instructions"]["term"] for q in jev.calls[0]["questions"].values() if "term" in str(q["instructions"])]
    assert asked == ["Datadog"]
    # Same name again in a new line with nothing before it in the buffer window:
    p.state.lines.clear()
    clock.advance(10)
    await p.ingest(utt("u2", "Bob", "Datadog again " + LONG))
    await p.fast.run_round()
    assert not any(k.startswith("term_") for k in jev.calls[1]["questions"])


# ── Failure and ledger ──────────────────────────────────────────────────────


async def test_jev_failure_runs_the_full_round() -> None:
    jev = FakeJev(lambda q: None)
    provider = ScriptedProvider()
    provider.default = fast_reply()
    p, clock = gated(jev, provider)
    await p.ingest(utt("u1", "Alice", LONG + " " + LONG))
    await p.fast.run_round()
    clock.advance(10)
    await p.ingest(utt("u2", "Bob", LONG + " " + LONG))
    await p.fast.run_round()
    assert len(provider.calls) == 2  # never a silent skip
    assert "TOPIC: unchanged" not in provider.calls[1]["user"]


async def test_gate_calls_land_in_the_ledger() -> None:
    jev = FakeJev()
    provider = ScriptedProvider(replies=[fast_reply()])
    p, _ = gated(jev, provider)
    await p.ingest(utt("u1", "Alice", LONG + " " + LONG))
    await p.fast.run_round()
    snap = p.ledger.snapshot(p.settings)
    assert snap["lanes"]["gate"]["calls"] == 1
    assert snap["lanes"]["gate"]["provider"] == "typesafe"
    assert [r["lane"] for r in snap["recent"]] == ["gate", "fast"]


# ── Debug trace (brain.gate) ────────────────────────────────────────────────


async def test_each_gate_call_publishes_its_trace() -> None:
    jev = FakeJev(with_(term_0=0.95))
    provider = ScriptedProvider()
    provider.default = fast_reply()
    p, clock = gated(jev, provider, sources={"wikipedia": FakeSource("wikipedia")})
    p.deep.submit_trigger = lambda t: True  # type: ignore[method-assign]
    await p.ingest(utt("u1", "Alice", LONG + " " + LONG))
    await p.fast.run_round()
    clock.advance(10)
    await p.ingest(utt("u2", "Bob", "moving to Postgres 16 next week " + LONG))
    await p.fast.run_round()
    clock.advance(10)
    await p.ingest(utt("u3", "Alice", LONG + " " + LONG))
    await p.fast.run_round()

    first, looked, skipped = p.gate_log()
    assert first["outcome"] == "text" and "topic" in first["wrote"]
    assert first["beat_break"]["first_topic"] is True
    assert looked["outcome"] == "text" and looked["wrote"] == ["lookup"]
    assert looked["terms"] == [{"line_id": "u2", "term": "Postgres 16", "score": 0.95, "passed": True}]
    assert looked["picked"]["lookups"] == ["u2"]
    assert looked["mode"] == {"choice": "meeting", "confidence": 0.95}
    assert looked["new_lines"][0]["id"] == "u2"
    assert skipped["outcome"] == "skipped" and skipped["wrote"] == []
    assert skipped["beat_break"] == {"score": 0.05, "threshold": 0.6, "gap_ok": False, "first_topic": False}


async def test_play_scores_show_kinds_the_mode_disallows() -> None:
    jev = FakeJev(with_(play_counter_u2=0.9))
    provider = ScriptedProvider()
    provider.default = fast_reply()
    p, clock = gated(jev, provider)
    await p.ingest(utt("u1", "Alice", LONG + " " + LONG))
    await p.fast.run_round()
    clock.advance(10)
    await p.ingest(utt("u2", "Bob", LONG + " " + LONG))
    await p.fast.run_round()
    trace = p.gate_log()[-1]
    top = trace["plays"][0]
    assert (top["kind"], top["score"]) == ("counter", 0.9)
    assert top["passed"] is (top["allowed"] is True)


async def test_jev_failure_is_traced_as_fallback() -> None:
    jev = FakeJev(lambda q: None)
    provider = ScriptedProvider(replies=[fast_reply()])
    p, _ = gated(jev, provider)
    await p.ingest(utt("u1", "Alice", LONG + " " + LONG))
    await p.fast.run_round()
    (trace,) = p.gate_log()
    assert trace["outcome"] == "fallback" and trace["ok"] is False
    assert trace["new_lines"][0]["id"] == "u1"


# ── Settings switch ─────────────────────────────────────────────────────────


async def test_settings_toggle_needs_consent_and_key() -> None:
    bus = EventBus()
    published: list[tuple[str, dict[str, Any]]] = []
    publish = bus.publish

    async def record(topic: str, payload: dict[str, Any]) -> None:
        published.append((topic, payload))
        await publish(topic, payload)

    bus.publish = record  # type: ignore[method-assign]
    jev = FakeJev()
    p = make_pipeline(ScriptedProvider(), config=gate_config(enabled=False, consent=False), jev=jev, bus=bus)
    with pytest.raises(SettingsError, match="send transcript text"):
        await p.settings.update({"jev": {"enabled": True}})

    snap = await p.settings.update({"cloud_transcript_consent": True, "jev": {"enabled": True}})
    assert snap["jev"]["enabled"] is True and p.settings.gate_active()
    changed = [pl for topic, pl in published if topic == Topics.BRAIN_SETTINGS_CHANGED]
    assert changed and changed[-1]["jev"]["enabled"] is True

    snap = await p.settings.update({"cloud_transcript_consent": False})
    assert snap["jev"]["enabled"] is False and not p.settings.gate_active()

    jev.available = False
    await p.settings.update({"cloud_transcript_consent": True})
    with pytest.raises(SettingsError, match="TYPESAFE_API_KEY"):
        await p.settings.update({"jev": {"enabled": True}})


async def test_startup_errors_for_enabled_gate_without_consent() -> None:
    p = make_pipeline(ScriptedProvider(), config=gate_config(enabled=True, consent=False), jev=FakeJev())
    assert any("brain.jev.enabled" in e for e in p.settings.startup_errors())


# ── Request building ────────────────────────────────────────────────────────


def test_candidate_terms() -> None:
    assert candidate_terms("Okay, the Postgres 16 move and ticket ATL-482, see Dana on Monday.") == [
        "Postgres 16",
        "ATL-482",
        "Dana",
    ]


def test_request_skips_terms_said_before_and_speakers() -> None:
    lines = [
        BufferedLine(id="u1", speaker="Dana", text="We should look at Kubernetes"),
        BufferedLine(id="u2", speaker="Marcus", text="Kubernetes and Dana and Stripe"),
    ]
    req = build_request(
        lines=lines,
        new_from_id="u2",
        current_topic="t",
        ask_mode=True,
        lookup_sources=["web"],
        fired_terms=["stripe"],
        play_kinds=[],
    )
    assert [term for _, term in req.terms.values()] == []
    assert "lookup_source" not in req.questions  # one source: nothing to choose


# ── HTTP client ─────────────────────────────────────────────────────────────


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> JevClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return JevClient(JevGateConfig(), client=http, env={"TYPESAFE_API_KEY": "ts-test"})


async def test_client_parses_answers_and_prices_input() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            json={
                "model": "jev-1.13.0",
                "answers": {"x": {"type": "noul", "noul": 0.9}},
                "usage": {"input_tokens": 1_000_000, "output_tokens": 20},
            },
        )

    res = await _client(handler).ask({"a": 1}, {"x": {"type": "noul", "instructions": "?"}})
    assert res.ok and res.answers == {"x": {"type": "noul", "noul": 0.9}}
    assert res.usage.cost_usd == pytest.approx(0.042)
    assert seen[0].headers["authorization"] == "Bearer ts-test"


async def test_client_retries_rate_limit_then_reports_errors() -> None:
    statuses = iter([429, 500])

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(next(statuses), headers={"retry-after": "0"}, text="nope")

    res = await _client(handler).ask({}, {})
    assert not res.ok and res.usage.error is not None and "HTTP 500" in res.usage.error


def test_client_availability_names_the_env_var() -> None:
    c = JevClient(JevGateConfig(), env={})
    ok, reason = c.availability()
    assert not ok and reason is not None and "Settings → Keys" in reason and "TYPESAFE_API_KEY" in reason
