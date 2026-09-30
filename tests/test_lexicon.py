"""Room lexicon: gathering the room's names and handing them to the fast lane."""

from __future__ import annotations

import asyncio

from brain_fakes import ScriptedProvider, fast_reply, make_config, make_pipeline, utt

from sophist.collab.fastlane import topic_grounded
from sophist.collab.lexicon import RoomLexicon, discord_terms, heard_terms, soundex
from sophist.collab.plays import BufferedLine
from sophist.event_bus import EventBus, Topics


def test_soundex_pairs_common_mishearings() -> None:
    assert soundex("Jab") == soundex("Jev")
    assert soundex("cloud") == soundex("Claude")
    assert soundex("Jev") != soundex("Sonnet")
    assert soundex("") == ""


def test_discord_terms_rank_server_words_and_skip_channel_filler() -> None:
    snap = {
        "guild_name": "Jev Lab",
        "channel_name": "General",
        "guild_channels": ["general", "jev-dev", "jev-releases", "off-topic", "memes", "benchmarks"],
        "members": [{"display": "Alice"}, {"display": "  "}, {"nope": 1}],
    }
    terms = discord_terms(snap)
    assert terms[0] == "Jev"  # named by the server and two channels
    assert {"Lab", "releases", "benchmarks"} <= set(terms)
    assert not {"general", "General", "dev", "off", "topic", "memes"} & set(terms)
    assert terms[-1] == "Alice"


def test_lexicon_puts_glossary_first_dedupes_and_caps() -> None:
    lex = RoomLexicon(["Jev", " Claude ", ""], max_terms=3)
    lex.update_from_discord({"guild_channels": ["jev-chat", "sonnet-tests", "opus-tests"]})
    assert lex.terms() == ["Jev", "Claude", "tests"]


def test_heard_terms_are_the_ones_that_sound_like_the_transcript() -> None:
    terms = ["Jev", "Claude", "Sonnet", "Jev Lab"]
    heard = heard_terms(terms, "so what are the learning needs for jab, like on the cloud")
    assert heard == ["Jev", "Claude"]


def test_room_term_grounds_its_known_spelling() -> None:
    lines = [BufferedLine(id="u1", speaker="Speaker A", text="we moved it all to cloud", ts="", is_user=False)]
    assert not topic_grounded("Claude", lines)
    assert topic_grounded("Claude", lines, ["Claude"])


async def test_glossary_names_that_were_heard_reach_the_prompt() -> None:
    config = make_config()
    config.collab.glossary = ["Jev", "Sonnet"]
    provider = ScriptedProvider(replies=[fast_reply(topic="Speaker A's view on learning Jev")])
    p = make_pipeline(provider, config=config)
    q = await p._bus.open_queue([Topics.COLLAB_TOPIC])
    await p.ingest(utt("u1", "Dana", "I want to see what the learning needs are for jab before we start"))
    await p.fast.run_round()
    prompt = str(provider.calls[-1]["user"])
    assert "ROOM NAMES" in prompt and "Jev" in prompt
    assert "Sonnet" not in prompt  # nothing sounded like it
    ev = q.get_nowait()
    assert ev.payload["topic"] == "Speaker A's view on learning Jev"


async def test_no_room_names_line_when_nothing_sounds_familiar() -> None:
    config = make_config()
    config.collab.glossary = ["Sonnet"]
    provider = ScriptedProvider(replies=[fast_reply()])
    p = make_pipeline(provider, config=config)
    await p.ingest(utt("u1", "Dana", "we tested rollback on staging last week"))
    await p.fast.run_round()
    assert "ROOM NAMES" not in str(provider.calls[-1]["user"])


async def test_discord_state_feeds_the_lexicon() -> None:
    bus = EventBus()
    provider = ScriptedProvider(replies=[fast_reply()])
    p = make_pipeline(provider, bus=bus)
    await p.open()
    await bus.publish(Topics.DISCORD_STATE, {"guild_name": "Jev Lab", "guild_channels": ["jev-dev"], "members": []})
    for _ in range(20):
        await asyncio.sleep(0)
        if p.lexicon.terms():
            break
    assert p.lexicon.terms()[0] == "Jev"
    await p.close()
