"""Deep lane: tap actions, auto triggers, budget/dedup."""

from __future__ import annotations

import asyncio
from typing import Any

from brain_fakes import FakeSource, ScriptedProvider, make_config, make_pipeline, utt

from sophist.collab.plays import Trigger
from sophist.event_bus import Topics


async def _events(q: asyncio.Queue[Any]) -> list[Any]:
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


async def _conversation(p: Any) -> None:
    await p.ingest(utt("u1", "Alice", "we should ship the Atlas migration on Friday"))
    await p.ingest(utt("u2", "Bob", "staging traffic isn't realistic, remember the Stripe webhook bug"))
    await p.ingest(utt("u3", "You", "I fixed the retry path in the webhook handler", is_user=True))


async def test_tap_respond_emits_act_state_and_tap_play() -> None:
    provider = ScriptedProvider(
        replies=[
            {
                "title": "Respond to Bob's staging concern",
                "bullets": ["You could point to the retry fix", "You could ask what traffic level is enough", "You could propose a canary"],
                "quote": "staging traffic isn't realistic",
            }
        ]
    )
    p = make_pipeline(provider)
    await _conversation(p)
    q = await p._bus.open_queue([Topics.BRAIN_ACT_STATE, Topics.COLLAB_PLAY])
    request_id = p.act("respond", "u2", None)
    assert request_id.startswith("r")
    await p.deep.wait_idle()
    events = await _events(q)
    states = [e.payload for e in events if e.topic == Topics.BRAIN_ACT_STATE]
    plays = [e.payload for e in events if e.topic == Topics.COLLAB_PLAY]
    assert [s["state"] for s in states] == ["running", "done"]
    assert all(s["request_id"] == request_id and s["action"] == "respond" for s in states)
    assert states[0]["anchor_utterance_id"] == "u2"
    assert set(states[0]) == {"request_id", "action", "anchor_utterance_id", "state", "message", "ts"}
    (play,) = plays
    assert play["origin"] == "tap" and play["request_id"] == request_id
    assert play["kind"] == "scaffold" and play["lane"] == "deep"
    assert play["quote"] == "staging traffic isn't realistic"
    assert play["body"].count("\n") == 2
    assert play["provider"] == "ollama" and play["model"] == "deep-model"
    assert provider.calls[0]["model"] == "deep-model"
    # the event order: done arrives after the play
    assert events[-1].topic == Topics.BRAIN_ACT_STATE and events[-1].payload["state"] == "done"


async def test_tap_lookup_with_text_uses_sources_and_bypasses_budget() -> None:
    wiki = FakeSource("wikipedia")
    provider = ScriptedProvider(
        replies=[{"passage": 1, "title": "Stripe webhooks retry failed deliveries for 3 days", "body": "line one"}]
    )
    p = make_pipeline(provider, sources={"wikipedia": wiki}, config=make_config(lookup_budget_per_minute=1))
    await _conversation(p)
    # Exhaust the auto budget.
    assert p.deep._budget.allow() is True
    assert p.deep.submit_trigger(Trigger("lookup", "Atlas", "wikipedia", "Atlas", "u1")) is False
    q = await p._bus.open_queue([Topics.BRAIN_ACT_STATE, Topics.COLLAB_PLAY])
    request_id = p.act("lookup", "u2", "Stripe webhook")
    await p.deep.wait_idle()
    events = await _events(q)
    plays = [e.payload for e in events if e.topic == Topics.COLLAB_PLAY]
    states = [e.payload["state"] for e in events if e.topic == Topics.BRAIN_ACT_STATE]
    assert states[0] == "running" and states[-1] == "done"
    assert wiki.queries == ["Stripe webhook"]
    (play,) = plays
    assert play["kind"] == "fact" and play["source"] == "wikipedia"
    assert play["url"] == "https://wikipedia.example/x"
    assert play["quote"] == "Stripe webhook" and play["anchor_utterance_id"] == "u2"
    assert play["request_id"] == request_id


async def test_tap_fact_check_without_text_picks_query_then_verdict() -> None:
    web = FakeSource("web")
    provider = ScriptedProvider(
        replies=[
            {"query": "Atlas migration Friday", "quote": "ship the Atlas migration"},
            {"verdict": "contradicts", "passage": 1, "title": "Atlas migration is scheduled for Monday", "body": "per notes"},
        ]
    )
    p = make_pipeline(provider, sources={"web": web})
    await _conversation(p)
    q = await p._bus.open_queue([Topics.COLLAB_PLAY])
    p.act("fact_check", "u1", None)
    await p.deep.wait_idle()
    (ev,) = await _events(q)
    assert ev.payload["kind"] == "check" and ev.payload["verdict"] == "contradicts"
    assert ev.payload["quote"] == "ship the Atlas migration"
    assert web.queries == ["Atlas migration Friday"]
    assert len(provider.calls) == 2


async def test_catch_up_drops_unverifiable_bullets() -> None:
    provider = ScriptedProvider(
        replies=[
            {
                "topic": "Whether to ship Atlas on Friday",
                "bullets": [
                    {"text": "Alice wants Friday", "quote": "ship the Atlas migration on Friday"},
                    {"text": "Invented point", "quote": "we lost half our users"},
                ],
            }
        ]
    )
    p = make_pipeline(provider)
    await _conversation(p)
    q = await p._bus.open_queue([Topics.COLLAB_PLAY])
    p.act("catch_up", None, None)
    await p.deep.wait_idle()
    (ev,) = await _events(q)
    play = ev.payload
    assert play["kind"] == "catchup" and play["quote"] == ""
    assert play["anchor_utterance_id"] == "u3"
    # The quote-attribution half is rendered from the (anonymized) speaker
    # label, not the free-text bullet the scripted model returned.
    assert play["body"] == 'Alice wants Friday — Speaker A: "ship the Atlas migration on Friday"'


async def test_tap_error_states_are_actionable() -> None:
    provider = ScriptedProvider()
    p = make_pipeline(provider)
    await _conversation(p)
    q = await p._bus.open_queue([Topics.BRAIN_ACT_STATE])
    p.act("explain", "u-gone", None)
    p.act("lookup", "u1", "Atlas")  # no sources enabled
    await p.deep.wait_idle()
    errors = [e.payload for e in await _events(q) if e.payload["state"] == "error"]
    messages = sorted(e["message"] for e in errors)
    assert any("no longer in memory" in m for m in messages)
    assert any("No lookup sources are on" in m for m in messages)
    assert provider.calls == []


async def test_model_failure_reports_error_state() -> None:
    provider = ScriptedProvider(replies=[None])
    p = make_pipeline(provider)
    await _conversation(p)
    q = await p._bus.open_queue([Topics.BRAIN_ACT_STATE])
    p.act("respond", "u2", None)
    await p.deep.wait_idle()
    states = [e.payload for e in await _events(q)]
    assert states[-1]["state"] == "error"
    assert "deep-lane model call failed" in states[-1]["message"]


async def test_auto_trigger_publishes_relevant_play_and_dedups() -> None:
    wiki = FakeSource("wikipedia")
    provider = ScriptedProvider(
        replies=[
            {"passage": 1, "title": "Stripe is a payments company", "body": "b"},
        ]
    )
    p = make_pipeline(provider, sources={"wikipedia": wiki})
    await _conversation(p)
    q = await p._bus.open_queue([Topics.COLLAB_PLAY, Topics.BRAIN_ACT_STATE])
    trig = Trigger("lookup", "Stripe", "wikipedia", "Stripe webhook bug", "u2")
    assert p.deep.submit_trigger(trig) is True
    assert p.deep.submit_trigger(trig) is False  # dedup
    await p.deep.wait_idle()
    events = await _events(q)
    assert [e.topic for e in events] == [Topics.COLLAB_PLAY]  # no act_state for auto work
    play = events[0].payload
    assert play["origin"] == "auto" and play["request_id"] is None and play["lane"] == "deep"


async def test_followup_answers_from_the_card_and_threads_under_it() -> None:
    web = FakeSource("web")
    provider = ScriptedProvider(
        replies=[
            {"title": "Respond to Bob", "bullets": ["a", "b", "c"], "quote": "staging traffic isn't realistic"},
            {"passage": 1, "title": "Bob means production-shaped load, not volume", "body": "line one\nline two"},
        ]
    )
    p = make_pipeline(provider, sources={"web": web})
    await _conversation(p)
    q = await p._bus.open_queue([Topics.COLLAB_PLAY, Topics.BRAIN_ACT_STATE])
    p.act("respond", "u2", None)
    await p.deep.wait_idle()
    (parent,) = [e.payload for e in await _events(q) if e.topic == Topics.COLLAB_PLAY]

    rid = p.act("followup", None, "what does Bob mean by realistic?", play_id=parent["id"])
    await p.deep.wait_idle()
    events = await _events(q)
    (child,) = [e.payload for e in events if e.topic == Topics.COLLAB_PLAY]
    assert child["kind"] == "answer" and child["parent_id"] == parent["id"] and child["request_id"] == rid
    assert child["title"] == "what does Bob mean by realistic?"
    assert child["body"].splitlines() == ["Bob means production-shaped load, not volume", "line one", "line two"]
    assert child["quote"] == parent["quote"] and child["anchor_utterance_id"] == "u2"
    assert child["source"] == "web" and child["url"] == "https://web.example/x"
    assert web.queries == ["what does Bob mean by realistic?"]
    prompt = provider.calls[1]["user"]
    assert "CARD (scaffold): Respond to Bob" in prompt and "QUESTION: what does Bob mean by realistic?" in prompt
    states = [e.payload["state"] for e in events if e.topic == Topics.BRAIN_ACT_STATE]
    assert states[0] == "running" and states[-1] == "done"


async def test_followup_on_a_forgotten_card_is_an_error() -> None:
    provider = ScriptedProvider()
    p = make_pipeline(provider)
    await _conversation(p)
    q = await p._bus.open_queue([Topics.BRAIN_ACT_STATE])
    p.act("followup", None, "why?", play_id="p999")
    await p.deep.wait_idle()
    states = [e.payload for e in await _events(q)]
    assert states[-1]["state"] == "error" and "no longer in memory" in states[-1]["message"]
    assert provider.calls == []


async def test_explain_without_results_errors_instead_of_paraphrasing() -> None:
    provider = ScriptedProvider()
    p = make_pipeline(provider, sources={"wikipedia": FakeSource("wikipedia", passages=[])})
    await _conversation(p)
    q = await p._bus.open_queue([Topics.BRAIN_ACT_STATE, Topics.COLLAB_PLAY])
    p.act("explain", "u1", "Atlas")
    await p.deep.wait_idle()
    events = await _events(q)
    assert [e.topic for e in events][-1] == Topics.BRAIN_ACT_STATE
    assert events[-1].payload["state"] == "error"
    assert 'Nothing found for "Atlas" on wikipedia' in events[-1].payload["message"]
    assert provider.calls == []  # never asked the model to make something up


async def test_respond_prompt_asks_for_lines_the_user_could_say() -> None:
    from sophist.collab.deeplane import _RESPOND_SYSTEM

    assert "could actually say" in _RESPOND_SYSTEM
    assert "Ideas, not a script" not in _RESPOND_SYSTEM


async def test_respond_with_no_line_chimes_in_on_the_topic() -> None:
    from sophist.collab.deeplane import _CHIME_IN_SYSTEM, _RESPOND_STANCE

    provider = ScriptedProvider(
        replies=[
            {
                "title": "Joining the Friday ship debate",
                "bullets": ["I'd ship behind the flag", "Staging won't tell us more", "What would make Friday feel safe?"],
            }
        ]
    )
    p = make_pipeline(provider)
    await _conversation(p)
    await p.state.publish_topic({"topic": "Whether to ship Atlas on Friday", "mode": "meeting"})
    q = await p._bus.open_queue([Topics.BRAIN_ACT_STATE, Topics.COLLAB_PLAY])
    request_id = p.act("respond", None, None)
    await p.deep.wait_idle()
    events = await _events(q)
    states = [e.payload for e in events if e.topic == Topics.BRAIN_ACT_STATE]
    (play,) = [e.payload for e in events if e.topic == Topics.COLLAB_PLAY]
    assert [s["state"] for s in states] == ["running", "done"]
    assert states[0]["message"] == "Drafting ways to chime in…"
    assert all(s["anchor_utterance_id"] == "u3" and s["request_id"] == request_id for s in states)
    assert play["kind"] == "scaffold" and play["origin"] == "tap"
    assert play["quote"] == "" and play["anchor_utterance_id"] == "u3"
    assert play["title"] == "Joining the Friday ship debate" and play["body"].count("\n") == 2
    (call,) = provider.calls
    assert call["system"] == _CHIME_IN_SYSTEM and "TARGET" not in call["user"]
    assert "TOPIC NOW: Whether to ship Atlas on Friday" in call["user"]
    assert _RESPOND_STANCE["meeting"] in call["user"]
    assert "[u1] " in call["user"] and "[u2] " in call["user"]


async def test_chime_in_with_nothing_said_is_an_error() -> None:
    provider = ScriptedProvider()
    p = make_pipeline(provider)
    q = await p._bus.open_queue([Topics.BRAIN_ACT_STATE])
    p.act("respond", None, None)
    await p.deep.wait_idle()
    states = [e.payload for e in await _events(q)]
    assert [s["state"] for s in states] == ["running", "error"]
    assert states[-1]["message"] == "Nothing to chime in on yet."
    assert provider.calls == []


async def test_chattiness_scales_trigger_budget() -> None:
    provider = ScriptedProvider()
    provider.default = {"passage": 0, "title": "", "body": ""}
    p = make_pipeline(provider, sources={"web": FakeSource("web")}, config=make_config(lookup_budget_per_minute=2))
    await _conversation(p)
    trig = lambda q: Trigger("lookup", q, "web", "Atlas", "u1")  # noqa: E731

    await p.goal_store.update(chattiness="quiet")  # cap 1
    assert p.deep.submit_trigger(trig("a")) is True
    assert p.deep.submit_trigger(trig("b")) is False

    await p.goal_store.update(chattiness="chatty")  # cap 4
    assert p.deep.submit_trigger(trig("c")) is True
    assert p.deep.submit_trigger(trig("d")) is True
    assert p.deep.submit_trigger(trig("e")) is True
    assert p.deep.submit_trigger(trig("f")) is False
    await p.deep.wait_idle()


def test_lookup_budget_factor_never_drops_below_one() -> None:
    from brain_fakes import FakeClock

    from sophist.collab.triggers import LookupBudget

    clock = FakeClock()
    budget = LookupBudget(per_minute=1, clock=clock)
    assert budget.allow(0.5) is True
    assert budget.allow(0.5) is False
    clock.advance(61)
    assert budget.allow(0.5) is True


async def test_auto_trigger_irrelevant_or_unclear_stays_quiet() -> None:
    provider = ScriptedProvider(
        replies=[
            {"passage": 0, "title": "Unrelated", "body": ""},
            {"verdict": "supports", "passage": 0, "title": "No passage settles it", "body": ""},
        ]
    )
    p = make_pipeline(provider, sources={"web": FakeSource("web")})
    await _conversation(p)
    q = await p._bus.open_queue([Topics.COLLAB_PLAY])
    p.deep.submit_trigger(Trigger("lookup", "Atlas", "web", "Atlas", "u1"))
    p.deep.submit_trigger(Trigger("fact_check", "retry path", "web", "retry path", "u3"))
    await p.deep.wait_idle()
    assert await _events(q) == []
    assert len(provider.calls) == 2
