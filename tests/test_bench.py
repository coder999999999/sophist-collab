"""sophist bench: inputs, combos, virtual-clock replay, judge parsing,
report math, consent gate. Scripted fake providers only (no network)."""

from __future__ import annotations

import asyncio
import io
import json
import time
from pathlib import Path
from typing import Any

import pytest
from brain_fakes import FakeSource, ScriptedProvider, fast_reply
from rich.console import Console

from sophist.bench.judge import PLAY_FIELDS, Judge, parse_scores
from sophist.bench.replay import (
    FIXTURE,
    TICK_SECONDS,
    BenchError,
    BenchInput,
    Combo,
    ComboReplay,
    ComboResult,
    LaneSpec,
    ReplayClock,
    ReplayUtterance,
    build_combos,
    load_input,
    parse_lane_spec,
    parse_script,
    pick_taps,
)
from sophist.bench.report import compute_stats, cost_per_hour, percentile, recommend
from sophist.bench.runner import BenchOptions, run_bench
from sophist.config import BrainConfig, Config, DeepLaneConfig, FastLaneConfig, ModelPrice
from sophist.event_bus import Topics

FROZEN = lambda: 0.0  # noqa: E731  (real clock that never moves: purely virtual time)


def _cfg(**brain: Any) -> Config:
    return Config(
        brain=BrainConfig(
            fast=FastLaneConfig(model="fast-model"),
            deep=DeepLaneConfig(model="deep-model"),
            **brain,
        )
    )


def _u(uid: str, speaker: str, words: int, t: float, *, is_user: bool = False) -> ReplayUtterance:
    # First word "staging" keeps fake topics ("...rollback on staging...")
    # grounded, so the fast lane's topic check doesn't drop them.
    text = " ".join(["staging", *(f"w{i}" for i in range(1, words))])
    return ReplayUtterance(uid, speaker, text, t, is_user, f"S_{speaker}")


def _input(utterances: list[ReplayUtterance], goal: str = "") -> BenchInput:
    return BenchInput(label="test", path=Path("test.txt"), kind="script", utterances=utterances, goal=goal)


def _quiet() -> Console:
    return Console(file=io.StringIO(), width=200)


# ── Combos ─────────────────────────────────────────────────────────────────


def test_parse_lane_spec_keeps_colons_and_slashes() -> None:
    assert parse_lane_spec("ollama:qwen2.5:3b-instruct") == LaneSpec("ollama", "qwen2.5:3b-instruct")
    assert parse_lane_spec("openrouter:anthropic/claude-haiku-4.5") == LaneSpec("openrouter", "anthropic/claude-haiku-4.5")
    assert parse_lane_spec("openrouter:x/y").cloud and not parse_lane_spec("ollama:x").cloud
    for bad in ("qwen2.5:3b", "ollama:", "gemini"):
        with pytest.raises(BenchError):
            parse_lane_spec(bad)
    with pytest.raises(BenchError, match="openrouter:anthropic"):
        parse_lane_spec("anthropic:claude-haiku-4-5")


def test_cross_product_dedups_and_caps() -> None:
    f = [LaneSpec("ollama", "a"), LaneSpec("ollama", "b"), LaneSpec("ollama", "a"), LaneSpec("openrouter", "x/c")]
    d = [LaneSpec("ollama", "big"), LaneSpec("openrouter", "y/z")]
    combos, dropped = build_combos(f, d, max_combos=4)
    assert len(combos) + len(dropped) == 6  # 3 distinct fast × 2 deep
    assert len(combos) == 4 and len(dropped) == 2
    assert combos[0] == Combo(LaneSpec("ollama", "a"), LaneSpec("ollama", "big"))
    assert combos[1] == Combo(LaneSpec("ollama", "a"), LaneSpec("openrouter", "y/z"))
    assert dropped[-1] == Combo(LaneSpec("openrouter", "x/c"), LaneSpec("openrouter", "y/z"))


async def test_default_combos_are_local_models_times_configured_deep(tmp_path: Path) -> None:
    provider = ScriptedProvider()
    provider.default = fast_reply()
    cfg = _cfg()
    opts = BenchOptions(fixture=True, dry_run=True, out_dir=tmp_path)
    out = await run_bench(cfg, opts, console=_quiet(), provider_factory=lambda b, c: {"ollama": provider})
    assert [(r.fast, r.deep) for r in out.dry_run] == [
        ("ollama:fast-model", "ollama:deep-model"),
        ("ollama:deep-model", "ollama:deep-model"),
    ]
    assert provider.calls == []  # dry run never calls a model


# ── Script + session parsing ──────────────────────────────────────────────


def test_parse_script_formats() -> None:
    text = """# goal: Decide on the launch
# a comment
Alice: we should ship on Friday
- **Bob:** not before the load test
  which is scheduled for Monday
[01:05] You: what does the load test cover?
"""
    utts, goal = parse_script(text)
    assert goal == "Decide on the launch"
    assert [(u.id, u.speaker, u.is_user) for u in utts] == [("u1", "Alice", False), ("u2", "Bob", False), ("u3", "You", True)]
    assert utts[1].text == "not before the load test which is scheduled for Monday"
    assert utts[0].t == 0.0 and 0 < utts[1].t < 65.0 and utts[2].t == 65.0


def test_parse_script_rejects_garbage_loudly() -> None:
    with pytest.raises(BenchError, match="Line 1"):
        parse_script("this has no speaker prefix at all\nAlice: hi there")
    with pytest.raises(BenchError, match="no utterances"):
        parse_script("# only comments\n\n")


def test_bundled_fixture_is_realistic() -> None:
    inp = load_input(None, fixture=True)
    assert inp.kind == "script" and inp.path == FIXTURE
    assert set(inp.speakers) == {"Priya", "Marcus", "You"}
    assert any(u.is_user for u in inp.utterances)
    assert 4 * 60 <= inp.duration_seconds <= 7 * 60
    assert inp.goal


def test_session_dir_with_votes(tmp_path: Path) -> None:
    session = tmp_path / "sessions" / "2026-09-16T10-00-00"
    session.mkdir(parents=True)
    rows = [
        {"id": "u1", "display_name": "Alice", "text": "we ship Friday", "timestamp": "2026-09-16T10:00:00+00:00", "is_user": False},
        {"id": "u2", "display_name": "You", "text": "", "timestamp": "2026-09-16T10:00:03+00:00", "is_user": True},
        {"id": "u3", "display_name": "You", "text": "why Friday", "timestamp": "2026-09-16T10:00:09+00:00", "is_user": True},
    ]
    (session / "transcript.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    (session / "meta.json").write_text(json.dumps({"config": {"collab": {"goal": "launch sync"}}}), encoding="utf-8")
    (session / "events.jsonl").write_text(
        json.dumps({"topic": "collab.play", "data": {"id": "p2", "kind": "ask", "title": "t", "anchor_utterance_id": "u1"}}),
        encoding="utf-8",
    )
    (session / "feedback.jsonl").write_text(
        "\n".join(
            json.dumps(v)
            for v in [
                {"play_id": "p1", "vote": "down", "play": {"id": "p1", "kind": "fact", "anchor_utterance_id": "u1"}},
                {"play_id": "p1", "vote": "up", "play": {"id": "p1", "kind": "fact", "anchor_utterance_id": "u1"}},
                {"play_id": "p2", "vote": "down", "play": None},
                {"play_id": "p3", "vote": "pin", "play": None},
            ]
        ),
        encoding="utf-8",
    )
    inp = load_input(None, sessions_dir=tmp_path / "sessions")  # newest session is the default
    assert inp.kind == "session" and inp.goal == "launch sync"
    assert [(u.id, u.t) for u in inp.utterances] == [("u1", 0.0), ("u3", 9.0)]
    assert inp.votes["p1"]["vote"] == "up"
    assert inp.votes["p2"]["play"]["kind"] == "ask"  # snapshot recovered from events.jsonl
    assert "p3" not in inp.votes


def test_default_input_falls_back_to_fixture(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    (tmp_path / "empty" / "transcript.jsonl").write_text("", encoding="utf-8")
    assert load_input(None, sessions_dir=tmp_path).path == FIXTURE


def test_tap_plan_is_deterministic_and_cycles_actions() -> None:
    inp = load_input(None, fixture=True)
    plan = pick_taps(inp.utterances, 3)
    assert plan == pick_taps(inp.utterances, 3)
    assert sorted(a for _, a in plan) == ["explain", "fact_check", "respond"]
    by_id = {u.id: u for u in inp.utterances}
    assert all(not by_id[uid].is_user for uid, _ in plan)
    assert len({uid for uid, _ in plan}) == 3


# ── Virtual clock replay ───────────────────────────────────────────────────


def predict_rounds(utts: list[ReplayUtterance], cfg: FastLaneConfig) -> list[float]:
    """Independent re-statement of the fast-lane cadence (plan §3.1) with
    instant calls, stepped on the live 0.25 s tick."""
    new_words, turn_closed = 0, False
    pending: float | None = None
    last_round: float | None = None
    last_speaker: str | None = None
    fired: list[float] = []

    def should(now: float) -> bool:
        if pending is None or new_words == 0:
            return False
        if last_round is None:
            return new_words >= cfg.warmup_words or now - pending >= cfg.warmup_seconds
        if new_words >= cfg.min_new_words:
            return True
        if turn_closed and new_words >= 6 and (last_round is None or now - last_round >= 6.0):
            return True
        ref = last_round if last_round is not None else pending
        return now - ref >= cfg.max_interval_seconds

    def fire(now: float) -> None:
        nonlocal new_words, turn_closed, pending, last_round
        fired.append(now)
        new_words, turn_closed, pending, last_round = 0, False, None, now

    def run_until(target: float, now: float) -> float:
        while True:
            if should(now):
                fire(now)
                continue
            if now >= target:
                return now
            now = min(now + TICK_SECONDS, target)

    now = 0.0
    for u in utts:
        now = run_until(u.t, now)
        if pending is None:
            pending = now
        new_words += u.words
        if last_speaker is not None and u.speaker != last_speaker:
            turn_closed = True
        last_speaker = u.speaker
        if should(now):
            fire(now)
    run_until(utts[-1].t + max(cfg.max_interval_seconds, cfg.warmup_seconds) + TICK_SECONDS, now)
    return fired


async def _replay(inp: BenchInput, provider: ScriptedProvider, **kw: Any) -> ComboResult:
    spec = LaneSpec("ollama", "fast-model")
    replay = ComboReplay(
        _cfg(),
        Combo(spec, LaneSpec("ollama", "deep-model")),
        inp,
        providers={"ollama": provider},
        sources=kw.pop("sources", {}),
        real_clock=kw.pop("real_clock", FROZEN),
        **kw,
    )
    return await replay.run()


async def test_virtual_clock_hand_computed_rounds() -> None:
    provider = ScriptedProvider()
    provider.default = fast_reply()
    utts = [
        _u("u1", "Alice", 45, 0.0),  # ≥ 40 warm-up words → first round at 0
        _u("u2", "Alice", 5, 2.0),  # 8 s after the last round → interval round at 8
        _u("u3", "Bob", 8, 20.0),  # turn closed, ≥ 6 words, ≥ 4 s since last → round at 20
        _u("u4", "Bob", 3, 21.0),  # trailing text → interval round at 28
    ]
    result = await _replay(_input(utts), provider, speed=0.0)
    assert result.rounds_run == 4 == len(provider.calls)
    assert [round(e.t, 2) for e in result.of(Topics.COLLAB_TOPIC)] == [0.0, 8.0, 20.0, 28.0]
    assert predict_rounds(utts, FastLaneConfig(model="x")) == [0.0, 8.0, 20.0, 28.0]


async def test_virtual_clock_matches_cadence_rules_on_fixture() -> None:
    provider = ScriptedProvider()
    # A topic word that recurs through the fixture, so every round's topic
    # passes the fast lane's grounding check and marks the round time.
    provider.default = fast_reply(topic="The migration plan")
    inp = load_input(None, fixture=True)
    result = await _replay(inp, provider, speed=0.0)
    predicted = predict_rounds(inp.utterances, FastLaneConfig(model="x"))
    assert result.rounds_run == len(predicted) == len(provider.calls)
    assert [round(e.t, 2) for e in result.of(Topics.COLLAB_TOPIC)] == [round(t, 2) for t in predicted]
    assert result.virtual_seconds < inp.duration_seconds + 30


class _StepClock:
    """A 'real' clock the test advances by hand."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def test_slow_calls_are_charged_and_coalesce_text() -> None:
    # Each call takes 0.3 s of real time; at speed 100 that is 30 s of
    # conversation, so u2 (t=3) and u3 (t=6) arrive while round 1 is in flight.
    utts = [_u("u1", "Alice", 45, 0.0), _u("u2", "Bob", 30, 3.0), _u("u3", "Alice", 30, 6.0)]
    instant = ScriptedProvider()
    instant.default = fast_reply()
    fast = await _replay(_input(utts), instant, speed=0.0)
    assert fast.rounds_run == 3

    slow = ScriptedProvider(delay=0.3)
    slow.default = fast_reply()
    result = await _replay(_input(utts), slow, speed=100.0, real_clock=time.perf_counter)
    assert result.rounds_run == 2
    assert "[u2]" in slow.calls[1]["user"] and "[u3]" in slow.calls[1]["user"]
    t1, t2 = (e.t for e in result.of(Topics.COLLAB_TOPIC))
    assert 29 <= t1 <= 50 and t1 + 29 <= t2 <= t1 + 50


def test_replay_clock_jumps_and_scales() -> None:
    real = _StepClock()
    c = ReplayClock(speed=2.0, real=real)
    assert c() == 0.0
    real.now = 1.0
    assert c() == 2.0
    c.jump_to(10.0)
    assert c() == 10.0
    c.jump_to(5.0)  # never backwards
    assert c() == 10.0
    real.now = 2.0
    assert c() == 12.0


async def test_taps_exercise_the_deep_lane() -> None:
    def reply(kw: dict[str, Any]) -> dict[str, Any] | None:
        name = kw["schema_name"]
        if name == "fast_round":
            return fast_reply()
        if name == "respond":
            return {"title": "Respond to it", "bullets": ["a", "b", "c"], "quote": "w1 w2"}
        if name in ("fact_check", "explain", "lookup"):
            return {"query": "w1", "quote": "w1", "verdict": "supports", "passage": 1, "title": "It checks out", "body": "x"}
        return None

    provider = ScriptedProvider()
    provider.default = reply
    utts = [_u(f"u{i}", "Alice" if i % 2 else "Bob", 12, i * 5.0) for i in range(1, 9)]
    taps = pick_taps(utts, 3)
    result = await _replay(_input(utts), provider, speed=0.0, taps=taps, sources={"wikipedia": FakeSource("wikipedia")})
    assert [t["action"] for t in result.taps] == [a for _, a in taps]
    states = [e.payload["state"] for e in result.of(Topics.BRAIN_ACT_STATE)]
    assert states.count("done") == 3
    tap_plays = [e.payload for e in result.of(Topics.COLLAB_PLAY) if e.payload["origin"] == "tap"]
    assert len(tap_plays) == 3
    stats = compute_stats(result, duration_s=3600)
    assert stats.taps_requested == 3 and stats.taps_ok == 3 and stats.deep_calls >= 3


# ── Report math ────────────────────────────────────────────────────────────


def test_percentiles() -> None:
    assert percentile([], 0.5) is None
    assert percentile([7.0], 0.95) == 7.0
    assert percentile([1, 2, 3, 4], 0.5) == 2.5
    assert percentile([4, 1, 3, 2, 5], 0.5) == 3.0
    assert percentile(list(range(1, 101)), 0.95) == pytest.approx(95.05)
    assert percentile([100, 200], 0.95) == pytest.approx(195.0)


def test_cost_per_hour() -> None:
    assert cost_per_hour(0.05, 300) == pytest.approx(0.60)
    assert cost_per_hour(0.0, 300) == 0.0
    assert cost_per_hour(1.0, 0) is None


def _result_with(calls: list[dict[str, Any]], topics_at: list[float], plays: list[dict[str, Any]]) -> ComboResult:
    from sophist.bench.replay import BenchEvent

    r = ComboResult(combo=Combo(LaneSpec("openrouter", "v/fast"), LaneSpec("ollama", "deep")))
    for c in calls:
        r.events.append(BenchEvent(Topics.BRAIN_CALL, c, 0.0))
    for t in topics_at:
        r.events.append(BenchEvent(Topics.COLLAB_TOPIC, {"topic": f"topic {t}", "mode": "meeting", "anchor_utterance_id": "u1"}, t))
    for p in plays:
        r.events.append(BenchEvent(Topics.COLLAB_PLAY, p, 1.0))
    r.rounds_run = sum(1 for c in calls if c["lane"] == "fast")
    return r


def _call(lane: str, ms: float, cost: float = 0.0, ok: bool = True) -> dict[str, Any]:
    return {"lane": lane, "total_ms": ms, "cost_usd": cost, "ok": ok, "input_tokens": 1000, "output_tokens": 100}


def test_compute_stats_latency_cost_quality_and_agreement() -> None:
    calls = [_call("fast", ms, 0.001) for ms in (1000, 2000, 3000, 4000)] + [_call("fast", 50, ok=False)]
    calls += [_call("deep", 5000, 0.01)]
    plays = [
        {"id": "p1", "kind": "fact", "origin": "auto", "anchor_utterance_id": "u3"},
        {"id": "p2", "kind": "ask", "origin": "tap", "anchor_utterance_id": "u5"},
    ]
    r = _result_with(calls, [12.5, 20.0], plays)
    votes = {
        "old1": {"vote": "up", "play": {"kind": "fact", "anchor_utterance_id": "u3"}},
        "old2": {"vote": "up", "play": {"kind": "ask", "anchor_utterance_id": "u5"}},
    }
    s = compute_stats(
        r,
        duration_s=600,
        play_scores={"p1": {"grounded": 5, "useful": 4, "non_redundant": 5}, "p2": {"grounded": 3, "useful": 2}},
        topic_scores={"t1": {"accuracy": 4}, "t2": {"accuracy": 5}},
        votes=votes,
    )
    assert s.topic_lock_s == 12.5
    assert s.fast_calls == 5 and s.fast_failed == 1
    assert s.fast_p50_ms == 2500 and s.fast_p95_ms == pytest.approx(3850)
    assert s.deep_p50_ms == 5000
    assert s.cost_usd == pytest.approx(0.014)
    assert s.cost_per_hour == pytest.approx(0.084)
    assert s.plays_auto == 1 and s.plays_tap == 1
    assert s.grounded == 4.0 and s.useful == 3.0 and s.non_redundant == 5.0 and s.topic_accuracy == 4.5
    assert s.quality == pytest.approx((4.5 + 4.0 + 3.0) / 3)
    assert s.agree_n == 2 and s.agree_pct == 50.0


def test_recommendation_picks_fastest_acceptable_best_quality_best_value() -> None:
    from sophist.bench.report import ComboStats

    def st(name: str, p50: float, quality: float | None, per_hour: float, fail: int = 0) -> ComboStats:
        return ComboStats(
            combo=name, fast=name, deep="d", duration_s=300, topic_lock_s=10.0, fast_p50_ms=p50,
            fast_calls=10, fast_failed=fail, quality=quality, cost_per_hour=per_hour,
        )

    stats = [
        st("tiny", 800, 2.9, 0.0),  # fast but not acceptable
        st("local8b", 1800, 3.8, 0.0),
        st("cloud", 900, 4.4, 0.40),
        st("broken", 100, 5.0, 0.0, fail=9),  # fast lane mostly failing
    ]
    rec = recommend(stats)
    assert rec.fastest_acceptable == "cloud"
    assert rec.best_quality == "cloud"
    assert rec.best_value == "local8b"
    assert rec.line.startswith("Recommendation:") and "best value: local8b" in rec.line
    assert "No recommendation" in recommend([st("broken", 100, 5.0, 0.0, fail=9)]).line


# ── Judge ──────────────────────────────────────────────────────────────────


def test_parse_scores_tolerates_junk() -> None:
    data = {
        "plays": [
            {"id": "p1", "grounded": 5, "useful": "4", "non_redundant": 3.0},
            {"id": "p2", "grounded": 9, "useful": 0, "non_redundant": True},  # nothing valid → dropped
            {"id": "p3", "grounded": 2},  # partial is kept
            {"id": "p1", "grounded": 1, "useful": 1, "non_redundant": 1},  # duplicate → first wins
            {"id": "nope", "grounded": 5},
            "garbage",
        ]
    }
    got = parse_scores(data, "plays", ["p1", "p2", "p3"], PLAY_FIELDS)
    assert got == {"p1": {"grounded": 5, "useful": 4, "non_redundant": 3}, "p3": {"grounded": 2}}
    assert parse_scores(None, "plays", ["p1"], PLAY_FIELDS) == {}
    assert parse_scores({"items": [{"id": "p1", "useful": 5}]}, "plays", ["p1"], PLAY_FIELDS) == {"p1": {"useful": 5}}
    assert parse_scores({"plays": "nope"}, "plays", ["p1"], PLAY_FIELDS) == {}


async def test_judge_batches_retries_and_reports_unscored() -> None:
    def reply(kw: dict[str, Any]) -> dict[str, Any] | None:
        ids = kw["user"].split("(ids: ")[1].split(")")[0].split(", ")
        return {"plays": [{"id": i, "grounded": 4, "useful": 4, "non_redundant": 4} for i in ids if i != "p7"]}

    provider = ScriptedProvider(replies=[None])  # first call fails, then retried
    provider.default = reply
    judge = Judge(provider, "judge-model", play_batch=6)  # type: ignore[arg-type]
    items = [(f"p{i}", f"### ITEM p{i}") for i in range(1, 9)]
    scores = await judge.score_plays(items, goal="g")
    assert set(scores) == {f"p{i}" for i in range(1, 9)} - {"p7"}
    assert judge.stats.failed_calls == 1
    assert judge.stats.unscored == 1
    # batch 1: fail + retry; batch 2: one call (+1 retry for the missing p7)
    assert judge.stats.calls == 4
    assert all(c["temperature"] == 0.0 for c in provider.calls)


# ── Consent + end to end ───────────────────────────────────────────────────


class _CloudProvider(ScriptedProvider):
    cloud = True


def _fake_world() -> tuple[ScriptedProvider, _CloudProvider]:
    local = ScriptedProvider()
    local.default = fast_reply()
    cloud = _CloudProvider("openrouter")

    def cloud_reply(kw: dict[str, Any]) -> dict[str, Any] | None:
        if kw["schema_name"] == "fast_round":
            return fast_reply()
        ids = kw["user"].split("(ids: ")[1].split(")")[0].split(", ") if "(ids: " in kw["user"] else []
        key = "topics" if kw["schema_name"] == "judge_topics" else "plays"
        return {key: [{"id": i, "accuracy": 4, "grounded": 4, "useful": 4, "non_redundant": 4} for i in ids]}

    cloud.default = cloud_reply
    return local, cloud


async def test_cloud_combo_refused_without_consent(tmp_path: Path) -> None:
    local, cloud = _fake_world()
    opts = BenchOptions(fixture=True, fast=["openrouter:vendor/fast"], deep=["ollama:deep-model"], no_judge=True, out_dir=tmp_path)
    with pytest.raises(BenchError, match="--yes-send-transcript"):
        await run_bench(
            _cfg(), opts, console=_quiet(), provider_factory=lambda b, c: {"ollama": local, "openrouter": cloud}
        )
    assert cloud.calls == [] and local.calls == []


async def test_cloud_combo_needs_a_key(tmp_path: Path) -> None:
    local, cloud = _fake_world()
    cloud.availability = lambda: (False, "Set the OPENROUTER_API_KEY environment variable and restart.")  # type: ignore[method-assign]
    opts = BenchOptions(fixture=True, fast=["openrouter:vendor/fast"], yes_send_transcript=True, no_judge=True, out_dir=tmp_path)
    with pytest.raises(BenchError, match="setx"):
        await run_bench(_cfg(), opts, console=_quiet(), provider_factory=lambda b, c: {"ollama": local, "openrouter": cloud})


async def test_end_to_end_with_consent_writes_reports(tmp_path: Path) -> None:
    local, cloud = _fake_world()
    cfg = _cfg(prices={"fast": ModelPrice(input=1.0, output=5.0)})
    opts = BenchOptions(
        fixture=True,
        fast=["ollama:fast-model", "openrouter:vendor/fast"],
        deep=["ollama:deep-model"],
        judge="openrouter:vendor/judge",
        yes_send_transcript=True,
        speed=0.0,
        out_dir=tmp_path,
    )
    out = await run_bench(
        cfg,
        opts,
        console=_quiet(),
        provider_factory=lambda b, c: {"ollama": local, "openrouter": cloud},
        sources={},
        real_clock=FROZEN,
    )
    assert [s.fast for s in out.stats] == ["ollama:fast-model", "openrouter:vendor/fast"]
    assert all(s.topic_lock_s is not None and s.topic_accuracy == 4.0 for s in out.stats)
    assert out.recommendation is not None and out.recommendation.best_value == "fast-model + deep-model"
    assert out.report_md is not None and out.report_md.exists()
    assert out.results_json is not None
    results = json.loads(out.results_json.read_text(encoding="utf-8"))
    assert len(results["combos"]) == 2 and results["meta"]["judge"] == "openrouter:vendor/judge"
    assert "| Fast lane |" in out.report_md.read_text(encoding="utf-8")


async def test_dry_run_estimates_cost_without_calling_models(tmp_path: Path) -> None:
    local, cloud = _fake_world()
    cfg = _cfg(prices={"fast": ModelPrice(input=1.0, output=5.0)})
    opts = BenchOptions(fixture=True, fast=["openrouter:vendor/fast", "openrouter:vendor/unpriced"], deep=["ollama:deep-model"], taps=3, dry_run=True, out_dir=tmp_path)
    out = await run_bench(cfg, opts, console=_quiet(), provider_factory=lambda b, c: {"ollama": local, "openrouter": cloud})
    priced, unpriced = out.dry_run
    assert cloud.calls == [] and local.calls == []
    assert priced.rounds > 5 and priced.fast_input_tokens > priced.rounds * 300
    expected = (priced.fast_input_tokens * 1.0 + priced.fast_output_tokens * 5.0) / 1_000_000
    assert priced.cost_usd == pytest.approx(expected)
    assert priced.deep_calls >= 6  # 3 taps × 2
    assert unpriced.cost_usd is None and unpriced.unpriced == ["openrouter:vendor/unpriced"]
    assert list(tmp_path.iterdir()) == []  # noqa: ASYNC240  (nothing written)


async def test_interrupt_keeps_partial_results(tmp_path: Path) -> None:
    local = ScriptedProvider(delay=0.05)
    local.default = fast_reply()
    opts = BenchOptions(fixture=True, fast=["ollama:fast-model"], deep=["ollama:deep-model"], no_judge=True, warmup=False, out_dir=tmp_path)
    task = asyncio.create_task(
        run_bench(_cfg(), opts, console=_quiet(), provider_factory=lambda b, c: {"ollama": local}, sources={})
    )
    while len(local.calls) < 2:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    task.cancel()
    out = await task
    assert out.interrupted
    assert len(out.stats) == 1 and out.stats[0].interrupted and out.stats[0].fast_calls >= 1
    assert out.report_md is not None and "Interrupted" in out.report_md.read_text(encoding="utf-8")
