"""Fast lane: world knowledge, lookup results and room notes reach the prompt."""

from __future__ import annotations

from brain_fakes import ScriptedProvider, fast_reply, make_pipeline, utt

from sophist.collab.plays import NOTES_MAX, BufferedLine, Play, parse_fast_round

LONG = "we watched hells kitchen last night with my sister and she screamed at the tv the whole time honestly"


def test_fast_prompt_invites_world_knowledge_but_keeps_quotes_verbatim() -> None:
    from sophist.collab.fastlane import FAST_SYSTEM
    from sophist.collab.modes import KIND_HELP

    assert "Use what you know" in FAST_SYSTEM
    assert 'never "what is X"' in FAST_SYSTEM
    assert "Copy quotes word for word" in FAST_SYSTEM
    assert "never invent quotes, ids, facts" not in FAST_SYSTEM.lower()
    assert "never 'what is X'" in KIND_HELP


def test_notes_parse_collapsed_and_clipped() -> None:
    lines = [BufferedLine(id="u1", speaker="A", text="anything")]
    raw = fast_reply(notes="  Hell's Kitchen = Ramsay's   show;\n Speaker A watches with sister  ")
    parsed = parse_fast_round(raw, lines, enabled_sources=[], allowed_kinds=[])
    assert parsed.notes == "Hell's Kitchen = Ramsay's show; Speaker A watches with sister"

    raw = fast_reply(notes="x" * (NOTES_MAX + 50))
    assert len(parse_fast_round(raw, lines, enabled_sources=[], allowed_kinds=[]).notes) <= NOTES_MAX

    raw = fast_reply(notes=None)
    assert parse_fast_round(raw, lines, enabled_sources=[], allowed_kinds=[]).notes == ""


async def test_room_notes_carry_across_rounds_and_survive_an_empty_reply() -> None:
    provider = ScriptedProvider(
        replies=[
            fast_reply(notes="Hell's Kitchen = Ramsay's cooking show; Speaker A watches it with their sister"),
            fast_reply(notes=""),
            fast_reply(notes="Speaker A and B both watch Hell's Kitchen; B thinks season 2 was the best"),
        ]
    )
    p = make_pipeline(provider)
    await p.goal_store.update(mode_override="casual")

    await _round(p, provider, "u1", "Alice", LONG)
    assert "ROOM NOTES" not in provider.calls[0]["user"]  # nothing yet on round one

    await _round(p, provider, "u2", "Bob", "season two was the best one by far and nobody can tell me otherwise")
    assert "ROOM NOTES (yours, from earlier rounds; carry them forward in notes): Hell's Kitchen = Ramsay's" in (
        provider.calls[1]["user"]
    )

    # Round two returned "" → the previous notes are kept, not wiped.
    await _round(p, provider, "u3", "Alice", "okay but the finale of season two was genuinely a mess and you know it")
    assert "watches it with their sister" in provider.calls[2]["user"]

    p.fast.reset()
    assert p.fast._notes == ""


async def test_recent_lookups_reach_the_prompt_as_bodies() -> None:
    provider = ScriptedProvider(replies=[fast_reply()])
    p = make_pipeline(provider)
    await p.state.publish_play(
        Play(
            id="p0",
            kind="fact",
            title="Hell's Kitchen",
            body="Gordon Ramsay's cooking competition, on Fox since 2005; two chefs per season fight for a head-chef job.",
        )
    )
    await p.state.publish_play(Play(id="p1", kind="ask", title="Which season is your favourite?", body="a sayable line"))
    await p.state.publish_play(Play(id="p2", kind="explain", title="Head chef", body=""))  # no body → skipped

    await _round(p, provider, "u1", "Alice", LONG)
    user = provider.calls[0]["user"]
    assert "ALREADY LOOKED UP (build on these" in user
    assert "- Hell's Kitchen: Gordon Ramsay's cooking competition" in user
    assert "Which season is your favourite?: a sayable line" not in user  # say cards are not facts
    assert "- Head chef" not in user


def test_recent_fact_bodies_newest_last_and_capped() -> None:
    from sophist.collab.state import BrainState

    state = BrainState.__new__(BrainState)
    state.plays = [
        {"kind": "fact", "title": f"T{i}", "body": f"body {i}"} for i in range(6)
    ] + [{"kind": "check", "title": "C", "body": "b" * 500}]
    got = state.recent_fact_bodies(n=3, each=60)
    assert [g.split(":")[0] for g in got] == ["T4", "T5", "C"]
    assert all(len(g) <= 60 for g in got)


async def _round(p, provider, uid: str, who: str, text: str) -> None:  # type: ignore[no-untyped-def]
    await p.ingest(utt(uid, who, text))
    assert await p.fast.run_round() is not None
