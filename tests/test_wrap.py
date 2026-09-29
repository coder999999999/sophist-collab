"""Session wrap tally: counters, thresholds, selection, rallies."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sophist.collab import wrap
from sophist.collab.plays import BufferedLine
from sophist.collab.wrap import WrapTally, is_backchannel

T0 = datetime(2026, 9, 29, 20, 0, tzinfo=UTC)

W50 = " ".join(["word"] * 50)


def ts(at: float) -> str:
    return (T0 + timedelta(seconds=at)).isoformat()


class Feed:
    def __init__(self) -> None:
        self.t = WrapTally()
        self.n = 0

    def say(self, who: str, text: str, at: float, *, user: bool = False) -> str:
        self.n += 1
        uid = f"u{self.n}"
        line = BufferedLine(id=uid, speaker=who, text=text, ts=ts(at), is_user=user, speaker_label=f"L_{who}")
        self.t.add_line(line, who)
        return uid

    def pad(self, at: float = 700) -> None:
        """Make the session long enough and two-sided."""
        self.say("Pad", "just padding the end of the session here", at)

    def rows(self) -> dict[str, dict[str, Any]]:
        out = self.t.finalize()
        assert out is not None
        return {h["kind"]: h for h in out["highlights"]}

    def result(self) -> dict[str, Any]:
        out = self.t.finalize()
        assert out is not None
        return out


def winners(f: Feed) -> dict[str, Any]:
    f.t.finalize()
    return f.t._winners()


# ── Eligibility ────────────────────────────────────────────────────────────


def test_short_session_gets_no_card() -> None:
    f = Feed()
    f.say("Sam", W50, 0)
    f.say("Jo", W50, 300)
    assert f.t.finalize() is None


def test_one_speaker_gets_no_card() -> None:
    f = Feed()
    f.say("Sam", W50, 0)
    f.say("Sam", W50, 900)
    assert f.t.finalize() is None


def test_payload_shape() -> None:
    f = Feed()
    f.say("Sam", W50, 0)
    f.pad()
    out = f.result()
    assert out["duration_s"] == 700
    assert out["session_started"] == ts(0)
    assert out["complete"] is True
    assert out["disagreement"] is None
    row = out["highlights"][0]
    assert set(row) == {"kind", "speaker_label", "display_name", "is_user", "value", "seconds", "quote", "utterance_id", "ts"}


def test_backchannel_matches_ui_list() -> None:
    assert is_backchannel("Mm-hmm.")
    assert is_backchannel("yeah ok")
    assert not is_backchannel("no")
    assert not is_backchannel("yeah I think so")


# ── Counters ───────────────────────────────────────────────────────────────


def test_most_words_threshold_and_winner() -> None:
    f = Feed()
    for i in range(9):
        f.say("Sam", W50, i * 10)
    f.say("Jo", W50, 95)
    f.pad()
    assert "most_words" not in winners(f)

    f = Feed()
    for i in range(10):
        f.say("Sam", W50, i * 10)
    f.say("Jo", W50, 105)
    f.pad()
    w = winners(f)
    assert w["most_words"].key == "L_Sam" and w["most_words"].value == 500


def test_backchannels_do_not_count_as_words_or_last_word() -> None:
    f = Feed()
    for i in range(10):
        f.say("Sam", W50, i * 10)
    f.say("Jo", "a real last line from jo", 690)
    f.say("Sam", "yeah", 700)
    w = winners(f)
    assert w["most_words"].value == 500
    assert w["last_word"].key == "L_Jo"


def test_longest_turn_merges_close_lines_and_splits_on_gap() -> None:
    f = Feed()
    f.say("Sam", W50, 0)
    f.say("Sam", W50, 3)
    f.say("Sam", W50, 6)  # 150 words, 6 s
    f.say("Sam", W50, 20)  # gap ≥ 4 s: new turn
    f.say("Jo", "ok so anyway", 30)
    f.pad()
    w = winners(f)
    assert w["longest_turn"].value == 150
    assert w["longest_turn"].seconds == 6


def test_longest_turn_threshold() -> None:
    f = Feed()
    f.say("Sam", W50, 0)
    f.say("Sam", W50, 2)
    f.pad()
    assert "longest_turn" not in winners(f)


def test_most_questions() -> None:
    f = Feed()
    for i in range(5):
        f.say("Jo", f"what about option {i}?", i * 30)
        f.say("Sam", "not sure honestly", i * 30 + 10)
    f.pad()
    w = winners(f)
    assert w["most_questions"].key == "L_Jo" and w["most_questions"].value == 5


def test_best_question_counts_answers_until_asker_returns() -> None:
    f = Feed()
    f.say("Jo", "Hmm. Wait, why does the bus even matter?", 0)
    f.say("Sam", W50, 10)
    f.say("Alex", W50, 60)
    f.say("Sam", W50, 120)
    f.say("Jo", "ok that makes sense now", 200)  # closes the question
    f.say("Sam", W50, 210)  # not counted
    f.pad()
    q = winners(f)["best_question"]
    assert q.key == "L_Jo"
    assert q.value == 150
    assert q.quote == "Wait, why does the bus even matter?"
    assert q.seconds == 120


def test_best_question_needs_enough_answer() -> None:
    f = Feed()
    f.say("Jo", "why though?", 0)
    f.say("Sam", W50, 10)
    f.say("Jo", "fine", 20)
    f.pad()
    assert "best_question" not in winners(f)


def test_best_question_window_expires() -> None:
    f = Feed()
    f.say("Jo", "why though?", 0)
    f.say("Sam", W50, 10)
    f.say("Sam", W50, 700)  # past the 10-minute window: closes, not counted
    f.say("Alex", W50, 710)
    f.say("Alex", W50, 712)
    f.say("Alex", W50, 714)
    assert "best_question" not in winners(f)


def test_new_question_closes_the_open_one() -> None:
    f = Feed()
    f.say("Jo", "first question?", 0)
    for i in range(3):
        f.say("Sam", W50, 10 + i * 10)
    f.say("Alex", "second question?", 50)
    f.say("Sam", W50, 60)
    f.pad()
    q = winners(f)["best_question"]
    assert q.quote == "first question?" and q.value == 150


def test_topic_starter_from_beat_breaks() -> None:
    f = Feed()
    u1 = f.say("Rio", "so about the trip", 0)
    f.t.add_topic({"topic": "The trip", "mode": "casual", "beat_break": False})
    u2 = f.say("Rio", "ok new thing, pizza", 100)
    f.t.add_topic({"topic": "Pizza", "beat_break": True, "anchor_utterance_id": u2})
    u3 = f.say("Rio", "and what about movies", 200)
    f.t.add_topic({"topic": "Movies", "beat_break": True, "anchor_utterance_id": u3})
    f.t.add_topic({"topic": "Movies", "beat_break": True, "anchor_utterance_id": "missing"})
    assert u1
    f.pad()
    out = f.result()
    assert out["topics"] == 4
    assert f.t._winners()["topic_starter"].value == 2


def test_icebreaker_is_the_line_after_the_longest_gap() -> None:
    f = Feed()
    f.say("Sam", "talking", 0)
    f.say("Jo", "anyway, what did everyone eat", 25)
    f.say("Alex", "pasta", 90)  # 65 s gap
    f.say("Sam", "nice", 100)
    f.pad(700)
    w = winners(f)
    # the 600 s pad gap is the longest; check the explicit case separately
    f2 = Feed()
    f2.say("Sam", "talking", 0)
    f2.say("Alex", "so, pasta anyone", 65)
    for i in range(35):
        f2.say("Sam", "more", 70 + i * 16)
    f2.say("Jo", "last", 630)
    ice = winners(f2)["icebreaker"]
    assert ice.key == "L_Alex" and ice.value == 65 and ice.quote == "so, pasta anyone"
    assert w["icebreaker"].key == "L_Pad"


def test_icebreaker_threshold() -> None:
    f = Feed()
    for i in range(40):
        f.say("Sam" if i % 2 else "Jo", "line", i * 18)
    assert "icebreaker" not in winners(f)


def test_sparked_lookups_dedup_and_sources() -> None:
    f = Feed()
    ids = [f.say("Alex", f"have you heard of thing {i}", i * 10) for i in range(4)]
    for i, uid in enumerate(ids[:3]):
        f.t.add_play({"id": f"p{i}", "source": "wikipedia", "anchor_utterance_id": uid})
    f.t.add_play({"id": "p0", "source": "wikipedia", "anchor_utterance_id": ids[0]})  # repeat
    f.t.add_play({"id": "p9", "source": "model", "anchor_utterance_id": ids[3]})  # not a lookup
    f.pad()
    assert winners(f)["sparked_lookups"].value == 3


def test_numbers_and_actually() -> None:
    f = Feed()
    for i in range(4):
        f.say("Sam", "it was 40% cheaper and two hundred dollars, 3.5 stars", i * 10)
        f.say("Jo", "actually, actually no", i * 10 + 5)
    f.pad()
    w = winners(f)
    assert w["numbers"].key == "L_Sam" and w["numbers"].value == 12
    assert w["actually"].key == "L_Jo" and w["actually"].value == 8


def test_rename_updates_display_name() -> None:
    f = Feed()
    for i in range(10):
        f.say("Speaker_1", W50, i * 10)
    f.pad()
    f.t.rename("L_Speaker_1", "Sam")
    rows = f.result()["highlights"]
    assert any(r["display_name"] == "Sam" for r in rows)


def test_user_is_eligible() -> None:
    f = Feed()
    for i in range(10):
        f.say("You", W50, i * 10, user=True)
    f.pad()
    row = f.rows()["most_words"]
    assert row["is_user"] is True and row["speaker_label"] == "L_You"


# ── Selection ──────────────────────────────────────────────────────────────


def test_select_one_per_person_priority_and_cap() -> None:
    m = wrap._Moment
    w = {
        "best_question": m("a", 1),
        "most_words": m("a", 1),  # a already has one: skipped
        "longest_turn": m("b", 1),
        "topic_starter": m("c", 1),
        "most_questions": m("d", 1),
        "sparked_lookups": m("e", 1),
        "icebreaker": m("f", 1),  # past the cap
    }
    rows = wrap.select(w, {})
    assert [k for k, _ in rows] == ["best_question", "longest_turn", "topic_starter", "most_questions", "sparked_lookups"]


def test_ties_go_to_the_earlier_speaker() -> None:
    f = Feed()
    for i in range(10):
        f.say("Sam", W50, i * 20)
        f.say("Jo", W50, i * 20 + 10)
    f.pad()
    assert winners(f)["most_words"].key == "L_Sam"


def test_reset_forgets_everything() -> None:
    f = Feed()
    f.say("Sam", W50, 0)
    f.pad()
    f.t.reset()
    assert f.t.finalize() is None


# ── Friendly disagreement ─────────────────────────────────────────────────


def rally(f: Feed, start: float, turns: int, *, markers: bool, a: str = "Sam", b: str = "Alex") -> list[str]:
    ids = []
    for i in range(turns):
        who = a if i % 2 == 0 else b
        text = "no but pineapple is fine" if markers else "pineapple is fine on pizza"
        ids.append(f.say(who, text, start + i * 5))
    return ids


def test_rally_with_markers_fires() -> None:
    f = Feed()
    f.t.add_topic({"topic": "Pineapple on pizza", "mode": "casual"})
    rally(f, 0, 10, markers=True)
    f.pad()
    d = f.result()["disagreement"]
    assert d is not None
    assert d["turns"] == 10
    assert {d["a"]["display_name"], d["b"]["display_name"]} == {"Sam", "Alex"}
    assert d["topic"] == "Pineapple on pizza"


def test_calm_alternation_does_not_fire() -> None:
    f = Feed()
    rally(f, 0, 12, markers=False)
    f.pad()
    assert f.result()["disagreement"] is None


def test_debate_mode_fires_without_markers() -> None:
    f = Feed()
    f.t.add_topic({"topic": "Pizza", "mode": "debate"})
    rally(f, 0, 8, markers=False)
    f.pad()
    assert f.result()["disagreement"]["turns"] == 8


def test_short_rally_does_not_fire() -> None:
    f = Feed()
    rally(f, 0, 7, markers=True)
    f.pad()
    assert f.result()["disagreement"] is None


def test_slow_replies_break_the_rally() -> None:
    f = Feed()
    for i in range(10):
        f.say("Sam" if i % 2 == 0 else "Alex", "no but really", i * 12)
    f.pad()
    assert f.result()["disagreement"] is None


def test_backchannel_from_a_third_person_does_not_break_it() -> None:
    f = Feed()
    rally(f, 0, 5, markers=True)
    f.say("Rio", "mm-hmm", 23)
    rally(f, 25, 5, markers=True, a="Alex", b="Sam")
    f.pad()
    assert f.result()["disagreement"]["turns"] == 10


def test_good_sport_receipts_and_peacemaker() -> None:
    f = Feed()
    f.t.add_topic({"topic": "Pineapple on pizza", "mode": "casual"})
    ids = rally(f, 0, 9, markers=True)
    f.say("Alex", "ok fair point, fair point", 45)
    f.say("Sam", "no but still", 50)
    f.say("Alex", "you're right, fair point", 55)
    f.t.add_play({"id": "p1", "source": "wikipedia", "anchor_utterance_id": ids[2]})
    f.say("Rio", "ok who's hungry, let's talk food", 60)
    f.t.add_topic({"topic": "Food", "beat_break": True, "ts": ts(80)})
    f.pad()
    d = f.result()["disagreement"]
    assert d["turns"] == 12
    assert d["good_sport"]["display_name"] == "Alex"
    assert d["good_sport"]["phrase"] == "fair point" and d["good_sport"]["count"] == 3
    assert d["receipts"] == {"speaker_label": "L_Sam", "display_name": "Sam", "is_user": False, "source": "wikipedia"}
    assert d["peacemaker"]["display_name"] == "Rio"


def test_no_peacemaker_when_topic_changes_late() -> None:
    f = Feed()
    rally(f, 0, 10, markers=True)
    f.say("Rio", "anyway", 55)
    f.t.add_topic({"topic": "Food", "beat_break": True, "ts": ts(200)})
    f.pad()
    assert f.result()["disagreement"]["peacemaker"] is None


# ── Line everyone picked up ──────────────────────────────────────────────


def test_echo_candidates_and_reselect() -> None:
    f = Feed()
    f.say("Alex", "honestly the bus schedule is the whole point of this plan", 0)
    f.say("Sam", "the bus schedule though, that changes everything", 10)
    f.say("Jo", "right, if the schedule is bad the bus plan dies", 20)
    f.say("Rio", "bus schedule, yes, schedule matters", 30)
    f.say("Sam", "unrelated remark about lunch options today", 200)
    f.pad()
    out = f.result()
    cands = f.t.pick_candidates()
    assert cands[0]["quote"].startswith("honestly the bus schedule")
    assert cands[0]["echoes"] == 3
    merged = f.t.reselect(out, cands[0])
    kinds = [h["kind"] for h in merged["highlights"]]
    assert kinds[0] == "line_picked_up"
    assert merged["highlights"][0]["display_name"] == "Alex"


def test_long_session_memory_is_bounded() -> None:
    f = Feed()
    for i in range(5000):
        f.say(f"S{i % 4}", f"topic number {i} with several distinct words like alpha{i} beta{i}", i * 3)
    f.t.finalize()
    assert len(f.t._seq_by_id) <= 4000
    assert len(f.t._candidates) <= wrap.ECHO_KEEP * 2
    assert len(f.t._open_candidates) == 0
