"""Fast lane: cadence, verification, gating, concurrency."""

from __future__ import annotations

import asyncio
from typing import Any

from brain_fakes import FakeClock, ScriptedProvider, fast_reply, make_pipeline, utt

from sophist.collab.fastlane import restore_speaker_labels, same_subject
from sophist.collab.plays import BufferedLine, find_quote, parse_fast_round
from sophist.event_bus import Topics

LONG = "we tested rollback on staging last week and it took about four minutes end to end honestly"  # 17 words


async def _feed(pipeline: Any, *payloads: dict[str, Any]) -> None:
    for p in payloads:
        await pipeline.ingest(p)


async def _drain(queue: asyncio.Queue[Any]) -> list[Any]:
    out = []
    while not queue.empty():
        out.append(queue.get_nowait())
    return out


# ── Cadence ─────────────────────────────────────────────────────────────────


async def test_silent_rounds_are_skipped() -> None:
    provider = ScriptedProvider(replies=[fast_reply()])
    clock = FakeClock()
    p = make_pipeline(provider, clock=clock)
    clock.advance(60)
    assert await p.fast.maybe_run() is None
    assert provider.calls == []

    await _feed(p, utt("u1", "Alice", LONG + " and more words to cross the threshold of twenty five"))
    clock.advance(20)  # the first round of a session waits out the warm-up
    assert await p.fast.maybe_run() is not None
    assert len(provider.calls) == 1
    # Nothing new since → silence → no call, however long we wait.
    clock.advance(120)
    assert await p.fast.maybe_run() is None
    assert len(provider.calls) == 1


async def test_cadence_words_turn_close_and_interval() -> None:
    provider = ScriptedProvider()
    provider.default = fast_reply()
    clock = FakeClock()
    p = make_pipeline(provider, clock=clock)

    await _feed(p, utt("u1", "Alice", "short line here"))
    assert not p.fast.should_run()
    clock.advance(8.1)  # max_interval is not enough for the first round
    assert not p.fast.should_run()
    clock.advance(12)  # warm-up over
    assert p.fast.should_run()
    await p.fast.run_round()

    await _feed(p, utt("u1b", "Alice", "another short line"))
    clock.advance(8.1)  # after the first round: max_interval with any new text
    assert p.fast.should_run()
    await p.fast.run_round()

    await _feed(p, utt("u2", "Alice", "a few more words"))
    assert not p.fast.should_run()
    await _feed(p, utt("u3", "Bob", "and bob replies with a full sentence"))  # speaker change
    assert not p.fast.should_run()  # too soon after the last round
    clock.advance(4.1)
    assert not p.fast.should_run()  # turn-change rounds need a 6 s gap
    clock.advance(2.0)
    assert p.fast.should_run()
    await p.fast.run_round()

    await _feed(p, utt("u4", "Bob", LONG), utt("u5", "Bob", LONG))  # ≥ 25 words, same speaker
    assert p.fast.should_run()


async def test_no_concurrent_rounds() -> None:
    provider = ScriptedProvider(delay=0.1)
    provider.default = fast_reply()
    p = make_pipeline(provider)
    await _feed(p, utt("u1", "Alice", LONG), utt("u2", "Bob", LONG))
    results = await asyncio.gather(p.fast.run_round(), p.fast.run_round(), p.fast.maybe_run())
    assert provider.max_in_flight == 1
    assert len(provider.calls) == 1
    assert sum(r is not None for r in results) == 1
    # Text that arrives during a round is coalesced into the next one.
    slow = asyncio.create_task(p.fast.run_round())
    await asyncio.sleep(0.01)
    await _feed(p, utt("u3", "Alice", LONG + " " + LONG))
    await slow
    assert p.fast.should_run()


# ── Output + verification ──────────────────────────────────────────────────


async def test_topic_published_with_contract_shape_and_verified_catchup() -> None:
    provider = ScriptedProvider(
        replies=[
            fast_reply(
                catchup=["tested rollback on staging", "this was never said by anyone"],
            )
        ]
    )
    p = make_pipeline(provider)
    q = await p._bus.open_queue([Topics.COLLAB_TOPIC])
    await _feed(p, utt("u1", "Alice", LONG), utt("u2", "Bob", "staging traffic isn't realistic though"))
    await p.fast.run_round()
    (ev,) = await _drain(q)
    topic = ev.payload
    assert set(topic) == {
        "topic", "mode", "mode_confidence", "mode_source", "tone", "tone_confidence", "tone_source",
        "beat_break", "catchup", "gist", "open_question", "speakers", "anchor_utterance_id", "latency_ms", "ts",
    }
    assert topic["speakers"] == {"Speaker A": "L_Alice", "Speaker B": "L_Bob"}
    assert topic["mode"] == "meeting" and topic["mode_source"] == "auto"
    assert topic["catchup"] == ['Speaker A: "tested rollback on staging"']
    assert topic["anchor_utterance_id"] == "u2"
    assert p.topic == topic


async def test_gist_keeps_known_speakers_and_grounded_points() -> None:
    provider = ScriptedProvider(
        replies=[
            fast_reply(
                gist=[
                    "Speaker A: rollback was tested on staging",
                    "Speaker Q: invented person weighs in on rollback",
                    "Speaker B: quantum pineapples solve everything",
                    "Speaker B: staging traffic is not realistic",
                ],
            )
        ]
    )
    p = make_pipeline(provider)
    q = await p._bus.open_queue([Topics.COLLAB_TOPIC])
    await _feed(p, utt("u1", "Alice", LONG), utt("u2", "Bob", "staging traffic isn't realistic though"))
    await p.fast.run_round()
    (ev,) = await _drain(q)
    # Only three points are read; the unknown speaker and the ungrounded point go.
    assert ev.payload["gist"] == ["Speaker A: rollback was tested on staging"]


async def test_fabricated_quote_play_is_rejected() -> None:
    provider = ScriptedProvider(
        replies=[
            fast_reply(
                play={"kind": "fact", "text": "You could note X", "quote": "we lost thirty percent of users", "anchor_id": "u1"}
            )
        ]
    )
    p = make_pipeline(provider)
    await _feed(p, utt("u1", "Alice", LONG), utt("u2", "You", "I think we should wait", is_user=True))
    p.fast._mode = "meeting"
    parsed = await p.fast.run_round()
    assert parsed is not None and parsed.play is None
    assert any("fabricated_quote" in r for r in parsed.rejected)
    assert list(p.state.plays) == []


async def test_bad_anchor_is_rejected_even_with_real_quote() -> None:
    provider = ScriptedProvider(
        replies=[
            fast_reply(
                play={"kind": "fact", "text": "You could mention the rollback time", "quote": "tested rollback on staging", "anchor_id": "u999"}
            )
        ]
    )
    p = make_pipeline(provider)
    await _feed(p, utt("u1", "Alice", LONG), utt("u2", "You", "okay", is_user=True))
    p.fast._mode = "meeting"
    parsed = await p.fast.run_round()
    assert parsed is not None and parsed.play is None
    assert any("bad_anchor" in r for r in parsed.rejected)


async def test_valid_play_published_with_exact_span_and_rebound_anchor() -> None:
    provider = ScriptedProvider(
        replies=[
            fast_reply(
                play={
                    "kind": "remind",
                    "text": "You could remind them rollback was already tested on staging",
                    # decorated + case/punctuation drift; lives on u1 not u2
                    # ("Alice" -> "Speaker A": names are anonymized before the
                    # model ever sees them, so a scripted reply must echo
                    # back the pseudonym the prompt actually used).
                    "quote": "[u1] Speaker A: Tested rollback, on staging",
                    "anchor_id": "u2",
                }
            )
        ]
    )
    p = make_pipeline(provider)
    q = await p._bus.open_queue([Topics.COLLAB_PLAY])
    await _feed(p, utt("u1", "Alice", "we tested rollback on staging last week"), utt("u2", "You", "ok so friday then", is_user=True))
    p.fast._mode = "meeting"
    await p.fast.run_round()
    (ev,) = await _drain(q)
    play = ev.payload
    assert play["kind"] == "remind" and play["origin"] == "auto" and play["lane"] == "fast"
    assert play["quote"] == "tested rollback on staging"
    assert play["quote"] in "we tested rollback on staging last week"
    assert play["anchor_utterance_id"] == "u1"
    assert play["request_id"] is None and play["id"].startswith("p")
    assert len(play["title"]) <= 160


async def test_observer_mode_drops_plays_that_need_the_users_words() -> None:
    point = {"kind": "point", "text": "You could mention your retry fix", "quote": "tested rollback on staging", "anchor_id": "u1"}
    fact = {"kind": "fact", "text": "Rollback was tested on staging only", "quote": "tested rollback on staging", "anchor_id": "u1"}
    provider = ScriptedProvider(replies=[fast_reply(play=point), fast_reply(play=fact)])
    clock = FakeClock()
    p = make_pipeline(provider, clock=clock)
    p.fast._mode = "meeting"
    await _feed(p, utt("u1", "Alice", LONG), utt("u2", "Bob", LONG))  # nobody is the user
    parsed = await p.fast.run_round()
    assert parsed is not None and parsed.play is None
    assert any("kind_not_allowed:point" in r for r in parsed.rejected)
    assert "The user has not spoken yet" in provider.calls[0]["user"]
    allowed = provider.calls[0]["user"].split("PLAY KINDS ALLOWED:")[1].split(".")[0]
    assert "point" not in allowed and "ask" in allowed

    await _feed(p, utt("u3", "Alice", LONG + " " + LONG))
    parsed = await p.fast.run_round()
    assert parsed is not None and parsed.play is not None and parsed.play.kind == "fact"


async def test_observer_in_debate_still_gets_ask_and_counter() -> None:
    from sophist.collab.modes import allowed_play_kinds

    assert set(allowed_play_kinds("debate", observer=True)) == {"fact", "counter", "ask"}
    assert set(allowed_play_kinds("debate", observer=False)) == {"fact", "counter", "steelman", "point", "ask"}
    assert allowed_play_kinds("interview_candidate", observer=True) == ("ask", "fact")

    counter = {
        "kind": "counter",
        "text": "You could counter: staging passing says nothing about prod load",
        "quote": "tested rollback on staging",
        "anchor_id": "u1",
    }
    provider = ScriptedProvider(replies=[fast_reply(mode="debate", play=counter)])
    p = make_pipeline(provider)
    await p.goal_store.update(mode_override="debate")
    await _feed(p, utt("u1", "Alice", LONG), utt("u2", "Bob", LONG))
    parsed = await p.fast.run_round()
    assert parsed is not None and parsed.play is not None and parsed.play.kind == "counter"


async def test_mode_override_respected() -> None:
    provider = ScriptedProvider(replies=[fast_reply(mode="casual", mode_confidence=0.99)])
    p = make_pipeline(provider)
    await p.goal_store.update(mode_override="debate")
    q = await p._bus.open_queue([Topics.COLLAB_TOPIC])
    await _feed(p, utt("u1", "Alice", LONG), utt("u2", "You", "I disagree with that claim", is_user=True))
    await p.fast.run_round()
    (ev,) = await _drain(q)
    assert ev.payload["mode"] == "debate"
    assert ev.payload["mode_source"] == "user"
    assert ev.payload["mode_confidence"] == 1.0
    assert "MODE: debate (set by the user" in provider.calls[0]["user"]
    assert "counter" in provider.calls[0]["user"]


async def test_auto_mode_hysteresis() -> None:
    provider = ScriptedProvider(
        replies=[fast_reply(mode="meeting", mode_confidence=0.4), fast_reply(mode="casual", mode_confidence=0.3)]
    )
    p = make_pipeline(provider)
    await _feed(p, utt("u1", "Alice", LONG + " " + LONG))
    first = await p.fast.run_round()
    assert first is not None and first.mode == "meeting"  # from unknown: accept
    await _feed(p, utt("u2", "Alice", LONG + " " + LONG))
    second = await p.fast.run_round()
    assert second is not None and second.mode == "meeting"  # low confidence: keep


async def test_at_most_two_triggers_reach_the_deep_lane() -> None:
    # Fact checks on an uncapitalised quote: no candidate names, so neither
    # the name rule nor the seen-term screen applies; only the cap of 2.
    trig = lambda q: {"kind": "fact_check", "query": q, "source": "wikipedia", "quote": "upgrade finished", "anchor_id": "u1"}  # noqa: E731
    provider = ScriptedProvider(replies=[fast_reply(triggers=[trig("a"), trig("b"), trig("c"), trig("d")])])
    from brain_fakes import FakeSource

    p = make_pipeline(provider, sources={"wikipedia": FakeSource("wikipedia")})
    await p.goal_store.update(mode_override="meeting")
    submitted: list[Any] = []
    p.deep.submit_trigger = lambda t: submitted.append(t) or True  # type: ignore[method-assign]
    await _feed(p, utt("u1", "Alice", "the Postgres upgrade finished " + LONG))
    parsed = await p.fast.run_round()
    assert parsed is not None
    assert len(parsed.triggers) == 2
    assert [t.query for t in submitted] == ["a", "b"]


async def test_a_lookup_must_quote_a_name() -> None:
    from brain_fakes import FakeSource

    trig = lambda q, quote: {"kind": "lookup", "query": q, "source": "wikipedia", "quote": quote, "anchor_id": "u1"}  # noqa: E731
    provider = ScriptedProvider(
        replies=[fast_reply(triggers=[trig("green screen streaming", "green screen"), trig("Postgres 16", "Postgres 16")])]
    )
    p = make_pipeline(provider, sources={"wikipedia": FakeSource("wikipedia")})
    await p.goal_store.update(mode_override="meeting")
    submitted: list[Any] = []
    p.deep.submit_trigger = lambda t: submitted.append(t) or True  # type: ignore[method-assign]
    await _feed(p, utt("u1", "Alice", "green screen on Postgres 16 " + LONG))
    parsed = await p.fast.run_round()
    assert parsed is not None
    assert [t.query for t in submitted] == ["Postgres 16"]
    assert "trigger:no_name:green screen streaming" in parsed.rejected


async def test_unknown_mode_allows_triggers_but_no_plays() -> None:
    from brain_fakes import FakeSource

    trig = {"kind": "lookup", "query": "Postgres", "source": "wikipedia", "quote": "Postgres", "anchor_id": "u1"}
    fact = {"kind": "fact", "text": "Postgres is a database", "quote": "Postgres", "anchor_id": "u1"}
    provider = ScriptedProvider(replies=[fast_reply(mode="unknown", mode_confidence=0.1, triggers=[trig], play=fact)])
    p = make_pipeline(provider, sources={"wikipedia": FakeSource("wikipedia")})
    submitted: list[Any] = []
    p.deep.submit_trigger = lambda t: submitted.append(t) or True  # type: ignore[method-assign]
    await _feed(p, utt("u1", "Alice", "the Postgres upgrade finished " + LONG))
    parsed = await p.fast.run_round()
    prompt = provider.calls[0]["user"]
    assert "TRIGGER SOURCES: wikipedia" in prompt and "play must be null" in prompt
    assert "Decide the register now" in prompt
    assert parsed is not None and parsed.play is None
    assert [t.query for t in submitted] == ["Postgres"]


async def test_play_echoing_a_shown_card_is_rejected() -> None:
    from sophist.collab.plays import Play

    provider = ScriptedProvider(
        replies=[
            fast_reply(
                play={
                    "kind": "remind",
                    "text": 'Recall the earlier note: "text city ASCII: A text-based city projection made of ASCII"',
                    "quote": "tested rollback on staging",
                    "anchor_id": "u1",
                }
            )
        ]
    )
    p = make_pipeline(provider)
    await p.goal_store.update(mode_override="meeting")
    await p.state.publish_play(
        Play(id="p0", kind="explain", title="text city ASCII: A text-based city projection made of ASCII characters")
    )
    await _feed(p, utt("u1", "Alice", LONG + " " + LONG))
    parsed = await p.fast.run_round()
    assert "CARDS ALREADY SHOWN" in provider.calls[0]["user"]
    assert parsed is not None and parsed.play is None
    assert "play:echoes_card" in parsed.rejected
    assert len(p.state.plays) == 1


async def test_play_cooldown_blocks_next_play() -> None:
    fact = {"kind": "fact", "text": "Rollback was tested on staging", "quote": "tested rollback on staging", "anchor_id": "u1"}
    provider = ScriptedProvider(replies=[fast_reply(play=fact), fast_reply(play=fact)])
    clock = FakeClock()
    p = make_pipeline(provider, clock=clock)
    await p.goal_store.update(mode_override="meeting")
    await _feed(p, utt("u1", "Alice", LONG + " " + LONG))
    assert (await p.fast.run_round()).play is not None  # type: ignore[union-attr]
    clock.advance(10)
    await _feed(p, utt("u2", "Alice", LONG + " " + LONG))
    second = await p.fast.run_round()
    assert second is not None and second.play is None
    assert "play must be null" in provider.calls[1]["user"]


async def test_failed_call_publishes_nothing_but_is_metered() -> None:
    provider = ScriptedProvider(replies=[None])
    p = make_pipeline(provider)
    q = await p._bus.open_queue([Topics.COLLAB_TOPIC, Topics.BRAIN_CALL])
    await _feed(p, utt("u1", "Alice", LONG + " " + LONG))
    assert await p.fast.run_round() is None
    events = await _drain(q)
    assert [e.topic for e in events] == [Topics.BRAIN_CALL]
    assert events[0].payload["ok"] is False and events[0].payload["lane"] == "fast"


# ── Quote matcher unit checks ──────────────────────────────────────────────


def test_find_quote_requires_whole_words_in_order() -> None:
    lines = [BufferedLine(id="u1", speaker="A", text="We concatenate the staging logs; it's fine.")]
    assert find_quote("cat", lines) is None
    assert find_quote("staging logs it's", lines) == (lines[0], "staging logs; it's")
    assert find_quote("logs staging", lines) is None


def test_echoes_card_needs_a_run_of_title_words() -> None:
    from sophist.collab.plays import echoes_card

    titles = ["Stripe webhooks retry failed deliveries for 3 days", "Atlas"]
    assert echoes_card("You could recall that Stripe webhooks retry failed deliveries", titles)
    assert not echoes_card("You could ask whether Stripe retries at all", titles)
    assert not echoes_card("You could mention Atlas again", titles)  # too short a title to match on


def test_parse_caps_triggers_before_validation() -> None:
    lines = [BufferedLine(id="u1", speaker="A", text="Kafka and Datadog and Stripe")]
    bad = {"kind": "lookup", "query": "x", "source": "web", "quote": "not there", "anchor_id": "u1"}
    good = {"kind": "lookup", "query": "Kafka", "source": "web", "quote": "Kafka", "anchor_id": "u1"}
    parsed = parse_fast_round(
        fast_reply(triggers=[bad, bad, good]), lines, enabled_sources=["web"], allowed_kinds=[]
    )
    assert parsed.triggers == []


def test_topic_grounding_rejects_echoed_prompt_example() -> None:
    from sophist.collab.fastlane import topic_grounded
    from sophist.collab.plays import BufferedLine

    lines = [
        BufferedLine(id="u1", speaker="Luigi", text="Used to be Russian. Like the Dutch company gets bought.", ts="", is_user=False),
        BufferedLine(id="u2", speaker="Luigi", text="I think it's a very good idea.", ts="", is_user=False),
    ]
    assert not topic_grounded("Whether to ship the Atlas migration this sprint", lines)
    assert topic_grounded("Luigi's opinion on a Dutch company being bought", lines)
    assert topic_grounded("What is this", lines)  # no content words: nothing to check


async def test_open_question_published_capped_and_grounded() -> None:
    long_q = "Speaker B: is staging traffic realistic enough to trust the rollback timing we measured last week?"
    provider = ScriptedProvider(replies=[fast_reply(open_question=long_q)])
    p = make_pipeline(provider)
    q = await p._bus.open_queue([Topics.COLLAB_TOPIC])
    await _feed(p, utt("u1", "Alice", LONG), utt("u2", "Bob", "staging traffic isn't realistic though"))
    await p.fast.run_round()
    (ev,) = await _drain(q)
    oq = ev.payload["open_question"]
    assert oq is not None and len(oq) <= 90 and oq.startswith("Speaker B: is staging traffic")


async def test_open_question_dropped_when_ungrounded_or_not_text() -> None:
    for bad in ["Speaker A: do quantum pineapples dream?", 42, "", None]:
        provider = ScriptedProvider(replies=[fast_reply(open_question=bad)])
        p = make_pipeline(provider)
        q = await p._bus.open_queue([Topics.COLLAB_TOPIC])
        await _feed(p, utt("u1", "Alice", LONG), utt("u2", "Bob", "staging traffic isn't realistic though"))
        await p.fast.run_round()
        (ev,) = await _drain(q)
        assert ev.payload["open_question"] is None, bad


# ── Code checks the prompt only asks for ────────────────────────────────────


def _lookup(q: str, quote: str, anchor: str) -> dict[str, Any]:
    return {"kind": "lookup", "query": q, "source": "wikipedia", "quote": quote, "anchor_id": anchor}


async def test_triggers_on_old_lines_are_dropped() -> None:
    from brain_fakes import FakeSource

    provider = ScriptedProvider()
    provider.replies = [fast_reply(), fast_reply(triggers=[_lookup("Postgres", "Postgres", "u1")])]
    clock = FakeClock()
    p = make_pipeline(provider, sources={"wikipedia": FakeSource("wikipedia")}, clock=clock)
    submitted: list[Any] = []
    p.deep.submit_trigger = lambda t: submitted.append(t) or True  # type: ignore[method-assign]
    await _feed(p, utt("u1", "Alice", "the Postgres upgrade finished " + LONG))
    await p.fast.run_round()
    await _feed(p, utt("u2", "Bob", LONG + " " + LONG))
    parsed = await p.fast.run_round()
    assert parsed is not None and parsed.triggers == []
    assert "trigger:old_line:u1" in parsed.rejected
    assert submitted == []


async def test_triggers_for_names_already_said_or_looked_up_are_dropped() -> None:
    from brain_fakes import FakeSource

    provider = ScriptedProvider()
    provider.replies = [
        fast_reply(triggers=[_lookup("Debezium connector", "Debezium", "u1")]),
        fast_reply(triggers=[_lookup("Debezium fix owner", "Debezium", "u2")]),
    ]
    clock = FakeClock()
    p = make_pipeline(provider, sources={"wikipedia": FakeSource("wikipedia")}, clock=clock)
    submitted: list[Any] = []
    p.deep.submit_trigger = lambda t: submitted.append(t.query) or True  # type: ignore[method-assign]
    await _feed(p, utt("u1", "Alice", "the Debezium connector drops events " + LONG))
    await p.fast.run_round()
    await _feed(p, utt("u2", "Bob", "who owns the Debezium fix then " + LONG))
    parsed = await p.fast.run_round()
    assert submitted == ["Debezium connector"]
    assert parsed is not None and any(r.startswith("trigger:seen:") for r in parsed.rejected)


# ── Voice ───────────────────────────────────────────────────────────────────


def test_fast_prompt_has_a_voice_and_does_not_assign_work() -> None:
    from sophist.collab.fastlane import FAST_SYSTEM

    assert "Match the room" in FAST_SYSTEM
    assert "Never assign work" in FAST_SYSTEM
    assert "running one" in FAST_SYSTEM  # meeting = someone is visibly running one


def test_casual_mode_may_speak() -> None:
    from sophist.collab.modes import MODE_FRAGMENTS, allowed_play_kinds

    assert set(allowed_play_kinds("casual", observer=False)) == {"fact", "remind", "ask", "point"}
    assert set(allowed_play_kinds("casual", observer=True)) == {"fact", "remind", "ask"}
    assert "Stay very quiet" not in MODE_FRAGMENTS["casual"]
    assert "action item" not in MODE_FRAGMENTS["meeting"]


async def test_topic_moves_only_on_beat_break_and_gap() -> None:
    provider = ScriptedProvider()
    provider.replies = [
        fast_reply(topic="Whether to ship the Atlas migration"),
        fast_reply(topic="Whether to ship Atlas migration Friday"),  # reworded, no beat break
        fast_reply(topic="Whether to staff the on call rotation", beat_break=True),  # inside the gap
        fast_reply(topic="Whether to staff the on call rotation", beat_break=True),  # after the gap
    ]
    clock = FakeClock()
    p = make_pipeline(provider, clock=clock)
    topics: list[tuple[str, bool]] = []
    for i, words in enumerate(["ship the Atlas migration", "ship Atlas Friday", "the on call rotation", "on call rotation staff"]):
        await _feed(p, utt(f"u{i + 1}", "Alice", f"{words} {LONG}"))
        r = await p.fast.run_round()
        assert r is not None
        topics.append((p.fast._topic or "", r.beat_break))
        clock.advance(12)
    assert topics == [
        ("Whether to ship the Atlas migration", False),
        ("Whether to ship the Atlas migration", False),
        ("Whether to ship the Atlas migration", False),
        ("Whether to staff the on call rotation", True),
    ]


async def test_first_topic_is_a_draft_for_the_settle_window() -> None:
    provider = ScriptedProvider()
    provider.replies = [
        fast_reply(topic="Speaker B's view on switching models"),
        fast_reply(topic="Speaker A's view on switching models"),  # same subject, still a draft
        fast_reply(topic="Speaker A on switching models again"),  # after the window, no beat break
    ]
    clock = FakeClock()
    p = make_pipeline(provider, clock=clock)
    p.fast._cfg = p.fast._cfg.model_copy(update={"topic_settle_seconds": 60.0})
    seen: list[tuple[str, bool]] = []
    for i, gap in enumerate([15, 60, 0]):
        await _feed(p, utt(f"u{i + 1}", "Alice", f"switching models {LONG}"))
        r = await p.fast.run_round()
        assert r is not None
        seen.append((p.fast._topic or "", r.beat_break))
        clock.advance(gap)
    assert seen == [
        ("Speaker B's view on switching models", False),
        ("Speaker A's view on switching models", False),
        ("Speaker A's view on switching models", False),
    ]


async def test_beat_break_without_a_new_topic_is_dropped() -> None:
    provider = ScriptedProvider()
    provider.default = fast_reply(beat_break=True)
    clock = FakeClock()
    p = make_pipeline(provider, clock=clock)
    await _feed(p, utt("u1", "Alice", LONG + " " + LONG))
    await p.fast.run_round()
    clock.advance(60)
    await _feed(p, utt("u2", "Bob", LONG + " " + LONG))
    r = await p.fast.run_round()
    assert r is not None and r.beat_break is False



async def test_reworded_topic_is_not_a_change_and_keeps_the_gap() -> None:
    provider = ScriptedProvider()
    provider.replies = [
        fast_reply(topic="College athletes earning NIL money"),
        fast_reply(topic="College athletes earning money through NIL", beat_break=True),  # same subject
        fast_reply(topic="Google certification labs", beat_break=True),  # real change, 12 s later
    ]
    clock = FakeClock()
    p = make_pipeline(provider, clock=clock)
    seen: list[tuple[str, bool]] = []
    for i, words in enumerate(["college athletes NIL money", "athletes earning through NIL", "Google certification labs"]):
        await _feed(p, utt(f"u{i + 1}", "Alice", f"{words} {LONG}"))
        r = await p.fast.run_round()
        assert r is not None
        seen.append((p.fast._topic or "", r.beat_break))
        clock.advance(65 if i == 0 else 12)
    assert seen == [
        ("College athletes earning NIL money", False),
        ("College athletes earning NIL money", False),
        ("Google certification labs", True),
    ]


def test_same_subject() -> None:
    assert same_subject("M dashes in text corpora", "M dashes usage in literature")
    assert same_subject("live performance", "live performance")
    assert same_subject("college athletes earning NIL money", "athlete NIL earnings and charity golf tournament")
    assert not same_subject("stable coin currency conversion", "overcharging or undercharging")
    assert not same_subject("Google certification labs", "agent readable documentation versus lab process")
    assert not same_subject("Bob's view on the budget", "Bob's view on hiring")
    assert not same_subject("pricing strategy for international company", "Elon Musk")

# ── Sayable lines ───────────────────────────────────────────────────────────


async def test_say_play_keeps_the_line_in_title_and_why_in_body() -> None:
    line = "Bob, what error rate on the canary would make you comfortable flipping it Friday, and who watches it?"
    ask = {"kind": "ask", "text": line, "why": "he named the risk, not a threshold", "quote": "tested rollback on staging", "anchor_id": "u1"}
    provider = ScriptedProvider(replies=[fast_reply(mode="meeting", play=ask)])
    p = make_pipeline(provider)
    q = await p._bus.open_queue([Topics.COLLAB_PLAY])
    await _feed(p, utt("u1", "Alice", "we tested rollback on staging last week"), utt("u2", "Bob", LONG, is_user=True))
    p.fast._mode = "meeting"
    parsed = await p.fast.run_round()
    assert parsed is not None and parsed.play is not None
    assert parsed.play.why == "he named the risk, not a threshold"
    (ev,) = await _drain(q)
    play = ev.payload
    assert play["title"] == line  # a sayable line survives whole, not clipped at 90
    assert play["body"] == "he named the risk, not a threshold"


async def test_fast_prompt_asks_for_a_line_to_say_out_loud() -> None:
    from sophist.collab.fastlane import FAST_SYSTEM
    from sophist.collab.modes import KIND_HELP

    assert "say out loud" in FAST_SYSTEM
    assert "why = the reason this helps now" in FAST_SYSTEM
    assert "never script" not in FAST_SYSTEM
    assert "say out loud" in KIND_HELP


def test_play_without_why_still_parses() -> None:
    lines = [BufferedLine(id="u1", speaker="A", text="we tested rollback on staging")]
    raw = fast_reply(play={"kind": "fact", "text": "Rollback was tested on staging", "quote": "rollback on staging", "anchor_id": "u1"})
    parsed = parse_fast_round(raw, lines, enabled_sources=["web"], allowed_kinds=["fact"])
    assert parsed.play is not None and parsed.play.why == ""


def test_restore_speaker_labels_fixes_shortened_pseudonyms() -> None:
    labels = {"Speaker A", "Speaker D", "You"}
    assert restore_speaker_labels("D's view on superintelligence", labels) == "Speaker D's view on superintelligence"
    assert restore_speaker_labels("D: compares it to C compilers", labels) == "Speaker D: compares it to C compilers"
    assert restore_speaker_labels("Speaker D's view", labels) == "Speaker D's view"
    # Letters that aren't speakers in the buffer, or aren't possessive, stay.
    assert restore_speaker_labels("C's backdoor and Plan B", labels) == "C's backdoor and Plan B"
    assert restore_speaker_labels("the A team", labels) == "the A team"
    assert restore_speaker_labels("Speaker A: wants Plan D: ship", labels) == "Speaker A: wants Plan D: ship"
    assert restore_speaker_labels("D's view", {"You"}) == "D's view"
