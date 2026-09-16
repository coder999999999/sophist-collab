"""`sophist bench` orchestration: pick the input and the combos, enforce
the cloud consent rule, replay every combo with a progress bar, judge,
print the table + recommendation and write bench/<ts>/.

Ctrl+C stops the run and still prints/writes whatever finished.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import structlog
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)

from ..collab.providers import CallUsage, CompletionResult, LLMProvider, build_providers, cost_for
from ..collab.retrieval import LookupSource, build_sources
from ..config import BrainConfig, Config
from ..event_bus import Topics
from .judge import Judge, TranscriptLine, render_play_item, render_topic_item
from .replay import (
    BenchError,
    BenchInput,
    CachedSource,
    Combo,
    ComboReplay,
    ComboResult,
    LaneSpec,
    build_combos,
    load_input,
    parse_lane_spec,
    pick_taps,
)
from .report import (
    ComboStats,
    DryRunEstimate,
    Recommendation,
    compute_stats,
    cost_per_hour,
    mode_at,
    recommend,
    render_dry_run_table,
    render_markdown,
    render_table,
    stats_dict,
    topic_items,
    write_report,
)

logger = structlog.get_logger(__name__)

ProviderFactory = Callable[[BrainConfig, httpx.AsyncClient], dict[str, LLMProvider]]

CHARS_PER_TOKEN = 4
# Dry-run assumptions (docs/sidekick-plan.md §4.3): a fast round writes
# ~150 tokens; a tap costs ~2 deep calls; auto lookups add ~10 deep calls
# per hour of conversation; a deep call is ~2.5k tokens in / 300 out.
FAST_OUTPUT_TOKENS_EST = 150
DEEP_CALLS_PER_TAP = 2
AUTO_DEEP_CALLS_PER_HOUR = 10
DEEP_INPUT_TOKENS_EST = 2500
DEEP_OUTPUT_TOKENS_EST = 300


@dataclass
class BenchOptions:
    session: str | None = None
    fixture: bool = False
    fast: Sequence[str] = ()
    deep: Sequence[str] = ()
    judge: str | None = None
    no_judge: bool = False
    taps: int = 0
    speed: float = 1.0
    max_combos: int = 12
    sources: str | None = None
    goal: str | None = None
    yes_send_transcript: bool = False
    warmup: bool = True
    dry_run: bool = False
    out_dir: Path = Path("bench")
    max_judge_topics: int = 12


@dataclass
class BenchOutcome:
    stats: list[ComboStats] = field(default_factory=list)
    recommendation: Recommendation | None = None
    results: list[ComboResult] = field(default_factory=list)
    report_md: Path | None = None
    results_json: Path | None = None
    interrupted: bool = False
    dry_run: list[DryRunEstimate] = field(default_factory=list)


# ── Lane resolution ───────────────────────────────────────────────────────


async def _installed_ollama(providers: dict[str, LLMProvider]) -> list[str] | None:
    try:
        return await providers["ollama"].list_models()
    except httpx.HTTPError:
        return None


def _usable_local(models: Sequence[str]) -> list[str]:
    return [m for m in models if "embed" not in m.lower()]


async def resolve_lanes(
    cfg: Config,
    opts: BenchOptions,
    providers: dict[str, LLMProvider],
    *,
    consent: bool,
    console: Console,
) -> tuple[list[LaneSpec], list[LaneSpec]]:
    installed = await _installed_ollama(providers)
    endpoint = cfg.brain.providers.ollama.endpoint
    configured_fast = LaneSpec(cfg.brain.fast.provider, cfg.brain.fast.model)
    configured_deep = LaneSpec(cfg.brain.deep.provider, cfg.brain.deep.model)

    if opts.fast:
        fast = [parse_lane_spec(s) for s in opts.fast]
    elif opts.deep:
        fast = [configured_fast]
    else:
        fast = []
        if installed is None:
            console.print(f"[yellow]![/yellow] Ollama isn't reachable at {endpoint}; skipping local fast lanes.")
        else:
            fast = [LaneSpec("ollama", m) for m in _usable_local(installed)]
        if configured_fast.cloud and configured_fast not in fast:
            fast.append(configured_fast)
        # Cloud suggestions ride along only when a key AND consent exist.
        for pid, provider in providers.items():
            if not provider.cloud or not consent or not provider.availability()[0]:
                continue
            for model in getattr(getattr(cfg.brain.providers, pid, None), "models", []):
                spec = LaneSpec(pid, model)
                if spec not in fast:
                    fast.append(spec)
        if not fast:
            raise BenchError(
                f"No fast lanes to bench: Ollama isn't reachable at {endpoint} and no cloud lane is set up. "
                "Start Ollama, or pass --fast openrouter:<vendor/model> with OPENROUTER_API_KEY set."
            )
    deep = [parse_lane_spec(s) for s in opts.deep] if opts.deep else [configured_deep]
    for spec in dict.fromkeys([*fast, *deep]):
        _validate_spec(spec, providers, installed, endpoint, dry_run=opts.dry_run, console=console)
    return fast, deep


def _validate_spec(
    spec: LaneSpec,
    providers: dict[str, LLMProvider],
    installed: list[str] | None,
    endpoint: str,
    *,
    dry_run: bool,
    console: Console,
) -> None:
    provider = providers.get(spec.provider)
    if provider is None:
        raise BenchError(f"{spec}: unknown provider; use one of: {', '.join(providers)}.")
    if spec.provider == "ollama":
        if installed is None:
            if dry_run:
                return
            raise BenchError(f"{spec} needs Ollama, but it isn't reachable at {endpoint}. Start Ollama and try again.")
        if spec.model not in installed:
            msg = f"{spec}: model isn't installed in Ollama. Run: ollama pull {spec.model}"
            if dry_run:
                console.print(f"[yellow]![/yellow] {msg}")
                return
            raise BenchError(msg)
        return
    ok, reason = provider.availability()
    if not ok:
        env_name = getattr(getattr(provider, "_preset", None), "api_key_env", "the API key variable")
        msg = (
            f"{spec}: {reason or 'provider unavailable'} In PowerShell: setx {env_name} \"<your key>\", "
            "then open a new terminal."
        )
        if dry_run:
            console.print(f"[yellow]![/yellow] {msg}")
            return
        raise BenchError(msg)


# ── Cadence estimate (no model calls) ─────────────────────────────────────


class _EstimatorProvider:
    """Answers every fast round instantly with an empty-but-valid reply and
    measures the prompt size. Used by --dry-run and the consent summary."""

    id = "ollama"
    label = "estimate"
    cloud = False

    def __init__(self) -> None:
        self.prompt_chars: list[int] = []

    async def complete_json(self, **kw: Any) -> CompletionResult:
        self.prompt_chars.append(len(kw["system"]) + len(kw["user"]))
        data = {
            "topic": "Estimating",
            "mode": "meeting",
            "mode_confidence": 0.9,
            "beat_break": False,
            "catchup": [],
            "triggers": [],
            "play": None,
        }
        return CompletionResult(data=data, raw="", usage=CallUsage(provider="ollama", model=str(kw["model"])))

    async def list_models(self) -> list[str]:
        return []

    def availability(self) -> tuple[bool, str | None]:
        return True, None

    async def aclose(self) -> None:
        return None


async def estimate_fast_lane(cfg: Config, inp: BenchInput) -> tuple[int, int]:
    """(rounds, fast-lane input tokens) the cadence rules produce for this
    input when every call is instant — an upper bound on rounds."""
    estimator = _EstimatorProvider()
    spec = LaneSpec("ollama", "estimate")
    replay = ComboReplay(
        cfg,
        Combo(spec, spec),
        inp,
        providers={"ollama": estimator},
        sources={},
        speed=0.0,
        real_clock=lambda: 0.0,
    )
    await replay.run()
    return len(estimator.prompt_chars), sum(estimator.prompt_chars) // CHARS_PER_TOKEN


def dry_run_estimates(
    cfg: Config, inp: BenchInput, combos: Sequence[Combo], *, rounds: int, fast_in: int, taps: int
) -> list[DryRunEstimate]:
    hours = inp.duration_seconds / 3600.0
    deep_calls = taps * DEEP_CALLS_PER_TAP + math.ceil(AUTO_DEEP_CALLS_PER_HOUR * hours)
    fast_out = rounds * FAST_OUTPUT_TOKENS_EST
    deep_in, deep_out = deep_calls * DEEP_INPUT_TOKENS_EST, deep_calls * DEEP_OUTPUT_TOKENS_EST
    rows: list[DryRunEstimate] = []
    for combo in combos:
        total: float | None = 0.0
        unpriced: list[str] = []
        for spec, tin, tout in ((combo.fast, fast_in, fast_out), (combo.deep, deep_in, deep_out)):
            if not spec.cloud:
                continue
            c = cost_for(spec.model, tin, tout, 0, cfg.brain.prices)
            if c is None:
                unpriced.append(str(spec))
                total = None
            elif total is not None:
                total += c
        rows.append(
            DryRunEstimate(
                combo=combo.label,
                fast=str(combo.fast),
                deep=str(combo.deep),
                rounds=rounds,
                fast_input_tokens=fast_in,
                fast_output_tokens=fast_out,
                deep_calls=deep_calls,
                deep_input_tokens=deep_in,
                deep_output_tokens=deep_out,
                cost_usd=total,
                cost_per_hour=None if total is None else cost_per_hour(total, inp.duration_seconds),
                unpriced=unpriced,
            )
        )
    return rows


# ── Main entry ────────────────────────────────────────────────────────────


async def run_bench(
    cfg: Config,
    opts: BenchOptions,
    *,
    console: Console,
    provider_factory: ProviderFactory | None = None,
    sources: dict[str, LookupSource] | None = None,
    real_clock: Callable[[], float] = time.perf_counter,
) -> BenchOutcome:
    inp = load_input(
        opts.session,
        fixture=opts.fixture,
        sessions_dir=Path(cfg.recording.dir),
        user_name=cfg.capture.mic_display_name,
    )
    if opts.goal is not None:
        inp.goal = opts.goal.strip()
    client = httpx.AsyncClient()
    providers = (provider_factory or _default_factory)(cfg.brain, client)
    built_sources: dict[str, LookupSource] = {}
    try:
        return await _run(cfg, opts, inp, providers, console, sources, built_sources, real_clock)
    finally:
        for provider in providers.values():
            with contextlib.suppress(Exception):
                await provider.aclose()
        for src in built_sources.values():
            aclose = getattr(src, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(Exception):
                    await aclose()
        await client.aclose()


def _default_factory(brain: BrainConfig, client: httpx.AsyncClient) -> dict[str, LLMProvider]:
    return build_providers(brain, client=client)


async def _run(
    cfg: Config,
    opts: BenchOptions,
    inp: BenchInput,
    providers: dict[str, LLMProvider],
    console: Console,
    sources: dict[str, LookupSource] | None,
    built_sources: dict[str, LookupSource],
    real_clock: Callable[[], float],
) -> BenchOutcome:
    outcome = BenchOutcome()
    consent = cfg.brain.cloud_transcript_consent or opts.yes_send_transcript
    fast, deep = await resolve_lanes(cfg, opts, providers, consent=consent, console=console)
    combos, dropped = build_combos(fast, deep, opts.max_combos)
    if dropped:
        console.print(
            f"[yellow]![/yellow] {len(fast)} fast × {len(deep)} deep = {len(combos) + len(dropped)} combos; "
            f"running the first {len(combos)}. Skipped: {', '.join(c.label for c in dropped)}. "
            f"Raise the cap with --max-combos {len(combos) + len(dropped)} or pass fewer --fast/--deep."
        )

    judge_spec: LaneSpec | None = None
    if not opts.no_judge and not opts.dry_run:
        judge_spec = parse_lane_spec(opts.judge) if opts.judge else LaneSpec(cfg.brain.deep.provider, cfg.brain.deep.model)
        installed = await _installed_ollama(providers)
        _validate_spec(judge_spec, providers, installed, cfg.brain.providers.ollama.endpoint, dry_run=False, console=console)

    minutes = inp.duration_seconds / 60.0
    console.print(
        f"[bold]Input:[/bold] {inp.label} · {len(inp.utterances)} lines · {minutes:.1f} min · "
        f"speakers {', '.join(inp.speakers)}"
    )
    if inp.goal:
        console.print(f"[bold]Goal:[/bold] {inp.goal}")

    cloud_lanes = sorted({str(s) for c in combos for s in (c.fast, c.deep) if s.cloud})
    if judge_spec is not None and judge_spec.cloud:
        cloud_lanes = sorted({*cloud_lanes, f"{judge_spec} (judge)"})
    rounds, fast_in = (0, 0)
    if cloud_lanes or opts.dry_run:
        rounds, fast_in = await estimate_fast_lane(cfg, inp)
    if cloud_lanes:
        summary = (
            f"Cloud lanes {', '.join(cloud_lanes)} would receive transcript TEXT (never audio): "
            f"{len(inp.utterances)} lines, ~{inp.transcript_chars // CHARS_PER_TOKEN:,} tokens of conversation. "
            f"Each fast round resends up to {cfg.brain.fast.buffer_lines} recent lines: up to {rounds} rounds, "
            f"~{fast_in:,} input tokens per combo."
        )
        console.print(f"[yellow]![/yellow] {summary}")
        if not consent and not opts.dry_run:
            raise BenchError(
                "Refusing to send transcript text to a cloud model without consent. "
                "Re-run with --yes-send-transcript, or set brain.cloud_transcript_consent: true in "
                "config/config.yaml, or bench local ollama:<model> lanes only."
            )

    if opts.dry_run:
        outcome.dry_run = dry_run_estimates(cfg, inp, combos, rounds=rounds, fast_in=fast_in, taps=opts.taps)
        console.print(render_dry_run_table(outcome.dry_run))
        console.print(
            f"[dim]Estimates: fast rounds from the cadence rules with instant replies (an upper bound); "
            f"~{FAST_OUTPUT_TOKENS_EST} output tokens per round; deep = {DEEP_CALLS_PER_TAP} calls per tap + "
            f"~{AUTO_DEEP_CALLS_PER_HOUR} auto calls per hour at ~{DEEP_INPUT_TOKENS_EST} in / {DEEP_OUTPUT_TOKENS_EST} out. "
            "Local lanes cost $0. Prices come from brain.prices; the judge isn't included.[/dim]"
        )
        unpriced = sorted({u for r in outcome.dry_run for u in r.unpriced})
        if unpriced:
            console.print(
                f"[yellow]![/yellow] No price for {', '.join(unpriced)}. Add it under brain.prices in "
                "config/config.yaml (USD per 1M tokens: in / out)."
            )
        return outcome

    # Retrieval: one shared, cached registry so every combo sees the same passages.
    if sources is None:
        names: list[str] = list(cfg.collab.sources)
        if opts.sources is not None:
            wanted = [s.strip() for s in opts.sources.split(",") if s.strip()]
            names = [] if wanted in (["none"], []) else wanted
            bad = [n for n in names if n not in ("notes", "web", "wikipedia")]
            if bad:
                raise BenchError(f"--sources: unknown source(s) {', '.join(bad)}; use notes, wikipedia, web or none.")
        built_sources.update(build_sources(cfg.collab.model_copy(update={"sources": names})))
        sources = built_sources
    shared_sources: dict[str, LookupSource] = {name: CachedSource(src) for name, src in sources.items()}

    taps = pick_taps(inp.utterances, opts.taps)
    console.print(
        f"[bold]Plan:[/bold] {len(combos)} combo(s) · speed {opts.speed:g} · taps {len(taps)} · "
        f"sources {', '.join(shared_sources) or 'none'} · judge {judge_spec or 'off'}"
    )
    if "web" in shared_sources or "wikipedia" in shared_sources:
        console.print("[dim]Lookups hit the internet once per query; results are shared across combos.[/dim]")

    started_at = datetime.now().astimezone()
    judge: Judge | None = None
    play_scores: dict[int, dict[str, dict[str, int]]] = {}
    topic_scores: dict[int, dict[str, dict[str, int]]] = {}
    judge_vs_votes: str | None = None

    progress = Progress(
        SpinnerColumn(),
        TextColumn("{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TextColumn("{task.fields[status]}"),
        TimeElapsedColumn(),
        console=console,
    )
    try:
        with progress:
            task_ids = [
                progress.add_task(c.label, total=len(inp.utterances), status="[dim]queued[/dim]") for c in combos
            ]
            warmed: set[LaneSpec] = set()
            for combo, task_id in zip(combos, task_ids, strict=True):
                warmup_error = None
                if opts.warmup:
                    for spec in (combo.fast, combo.deep):
                        if spec.provider == "ollama" and spec not in warmed:
                            progress.update(task_id, status=f"warming up {spec.model}")
                            warmup_error = await _warm_up(providers["ollama"], spec.model) or warmup_error
                            warmed.add(spec)
                replay = ComboReplay(
                    cfg,
                    combo,
                    inp,
                    providers=providers,
                    sources=shared_sources,
                    speed=opts.speed,
                    taps=taps,
                    consent=consent,
                    real_clock=real_clock,
                )

                def _on_progress(done: int, total: int, rounds: int, _r: ComboReplay = replay, _t: Any = task_id) -> None:
                    n_plays = sum(1 for e in _r.bus.events if e.topic == Topics.COLLAB_PLAY)
                    progress.update(_t, completed=done, status=f"{rounds} rounds · {n_plays} plays")

                replay._on_progress = _on_progress
                replay.result.warmup_error = warmup_error
                outcome.results.append(replay.result)
                progress.update(task_id, status="replaying")
                await replay.run()
                progress.update(task_id, completed=len(inp.utterances), status=_done_status(replay.result))

            if judge_spec is not None and outcome.results:
                judge = Judge(providers[judge_spec.provider], judge_spec.model)
                lines = [TranscriptLine(u.id, u.speaker, u.text) for u in inp.utterances]
                prepared = [_judge_items(r, lines, opts.max_judge_topics) for r in outcome.results]
                total = sum(len(p) + len(t) for p, t in prepared)
                voted = _vote_items(inp, lines)
                jt = progress.add_task(f"judging with {judge.label}", total=total + len(voted), status="")
                for i, (p_items, t_items) in enumerate(prepared):
                    progress.update(jt, status=outcome.results[i].combo.label)
                    adv = lambda n, _jt=jt: progress.advance(_jt, n)  # noqa: E731
                    play_scores[i] = await judge.score_plays(p_items, goal=inp.goal, on_batch=adv)
                    topic_scores[i] = await judge.score_topics(t_items, on_batch=adv)
                if voted:
                    progress.update(jt, status="your recorded votes")
                    scores = await judge.score_plays(voted, goal=inp.goal, on_batch=lambda n: progress.advance(jt, n))
                    judge_vs_votes = _judge_vs_votes(inp, scores)
    except asyncio.CancelledError:
        outcome.interrupted = True
        task = asyncio.current_task()
        if task is not None:
            task.uncancel()
        console.print("\n[yellow]Interrupted: showing what finished.[/yellow]")

    if not outcome.results:
        return outcome

    stats = [
        compute_stats(
            r,
            duration_s=inp.duration_seconds,
            play_scores=play_scores.get(i),
            topic_scores={tid: s for tid, s in topic_scores.get(i, {}).items()},
            votes=inp.votes,
        )
        for i, r in enumerate(outcome.results)
    ]
    rec = recommend(stats)
    outcome.stats, outcome.recommendation = stats, rec

    console.print()
    console.print(render_table(stats, title=f"sophist bench · {inp.label}"))
    console.print(f"[bold green]{rec.line}[/bold green]")
    for note in rec.notes:
        console.print(f"[dim]{note}[/dim]")
    if judge_vs_votes:
        console.print(judge_vs_votes)
    if judge is not None and (judge.stats.failed_calls or judge.stats.unscored):
        console.print(
            f"[yellow]![/yellow] Judge: {judge.stats.failed_calls} failed call(s), {judge.stats.unscored} item(s) unscored "
            "(shown as —). Try a stronger --judge model."
        )

    meta = {
        "started_at": started_at.isoformat(timespec="seconds"),
        "input": inp.label,
        "utterances": len(inp.utterances),
        "duration_s": inp.duration_seconds,
        "speakers": inp.speakers,
        "goal": inp.goal,
        "speed": opts.speed,
        "taps": len(taps),
        "sources": list(shared_sources),
        "judge": str(judge_spec) if judge_spec else None,
        "judge_stats": vars(judge.stats) if judge else None,
        "judge_vs_votes": judge_vs_votes,
        "interrupted": outcome.interrupted,
    }
    details = [
        _details(r, play_scores.get(i, {}), topic_scores.get(i, {}), opts.max_judge_topics)
        for i, r in enumerate(outcome.results)
    ]
    markdown = render_markdown(meta=meta, stats=stats, rec=rec, details=details)
    results = {
        "meta": meta,
        "recommendation": vars(rec),
        "combos": [
            {
                "stats": stats_dict(s),
                **d,
                "calls": [e.payload for e in r.of(Topics.BRAIN_CALL)],
                "act_states": [e.payload for e in r.of(Topics.BRAIN_ACT_STATE)],
                "taps": r.taps,
                "rounds_skipped_busy": r.rounds_skipped_busy,
                "warmup_error": r.warmup_error,
            }
            for s, d, r in zip(stats, details, outcome.results, strict=True)
        ],
    }
    out_dir = opts.out_dir / started_at.strftime("%Y-%m-%dT%H-%M-%S")
    outcome.report_md, outcome.results_json = write_report(out_dir, markdown, results)
    console.print(f"[green]✓[/green] Wrote {outcome.report_md} and {outcome.results_json}")
    return outcome


async def _warm_up(provider: LLMProvider, model: str) -> str | None:
    """Load a local model before timing it, so load time isn't billed as latency."""
    result = await provider.complete_json(
        model=model,
        system="Reply with JSON.",
        user='Reply {"ok": true}',
        schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
        schema_name="warmup",
        max_tokens=16,
        temperature=0.0,
    )
    return None if result.usage.ok else result.usage.error


def _done_status(r: ComboResult) -> str:
    plays = len(r.of(Topics.COLLAB_PLAY))
    failed = sum(1 for e in r.of(Topics.BRAIN_CALL) if not e.payload.get("ok"))
    tail = f" · [red]{failed} failed[/red]" if failed else ""
    return f"[green]done[/green] {r.rounds_run} rounds · {plays} plays{tail}"


def _tap_actions(r: ComboResult) -> dict[str, str]:
    return {str(t["request_id"]): str(t["action"]) for t in r.taps}


def _judge_items(
    r: ComboResult, lines: Sequence[TranscriptLine], max_topics: int
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    actions = _tap_actions(r)
    plays: list[tuple[str, str]] = []
    titles: list[str] = []
    for ev in r.of(Topics.COLLAB_PLAY):
        p = ev.payload
        plays.append(
            (
                str(p["id"]),
                render_play_item(
                    p,
                    lines,
                    mode=mode_at(r, ev.t),
                    earlier_titles=titles,
                    tap_action=actions.get(str(p.get("request_id"))),
                ),
            )
        )
        titles.append(str(p.get("title") or ""))
    topics = [(tid, render_topic_item(tid, ev.payload, lines)) for tid, ev in topic_items(r, max_topics)]
    return plays, topics


def _vote_items(inp: BenchInput, lines: Sequence[TranscriptLine]) -> list[tuple[str, str]]:
    items = []
    for pid, v in inp.votes.items():
        snap = v.get("play")
        if isinstance(snap, dict) and snap.get("title"):
            items.append((pid, render_play_item({**snap, "id": pid}, lines, mode="unknown", earlier_titles=[])))
    return items


def _judge_vs_votes(inp: BenchInput, scores: dict[str, dict[str, int]]) -> str | None:
    pairs = [(scores[pid]["useful"], v["vote"]) for pid, v in inp.votes.items() if "useful" in scores.get(pid, {})]
    if not pairs:
        return None
    agree = sum(1 for useful, vote in pairs if (useful >= 3) == (vote == "up"))
    return (
        f"Judge agreed with your recorded up/down votes on {agree}/{len(pairs)} plays "
        f"({100 * agree / len(pairs):.0f}%)."
    )


def _details(
    r: ComboResult,
    play_scores: dict[str, dict[str, int]],
    topic_scores: dict[str, dict[str, int]],
    max_topics: int,
) -> dict[str, Any]:
    judged_topics = {id(ev): tid for tid, ev in topic_items(r, max_topics)}
    topics = []
    for ev in r.of(Topics.COLLAB_TOPIC):
        tid = judged_topics.get(id(ev))
        topics.append(
            {
                "t": round(ev.t, 2),
                "topic": ev.payload.get("topic"),
                "mode": ev.payload.get("mode"),
                "beat_break": ev.payload.get("beat_break"),
                "accuracy": topic_scores.get(tid, {}).get("accuracy") if tid else None,
            }
        )
    plays = []
    for ev in r.of(Topics.COLLAB_PLAY):
        p = ev.payload
        plays.append(
            {
                "t": round(ev.t, 2),
                **{k: p.get(k) for k in ("id", "kind", "lane", "origin", "title", "body", "quote", "source", "url", "verdict", "latency_ms", "cost_usd")},
                "scores": play_scores.get(str(p.get("id")), {}),
            }
        )
    tap_errors = [
        f"{e.payload.get('action')}: {e.payload.get('message')}"
        for e in r.of(Topics.BRAIN_ACT_STATE)
        if e.payload.get("state") == "error"
    ]
    return {"combo": r.combo.label, "topics": topics, "plays": plays, "tap_errors": tap_errors}
