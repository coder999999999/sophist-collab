"""Bench replay: inputs, provider combos, and a virtual-clock replay of one
conversation through a real CollabPipeline.

Inputs
- a recorded session directory (`sessions/<ts>/transcript.jsonl`, plus
  `events.jsonl` / `feedback.jsonl` when present), or
- a plain text / markdown script, one `Name: line` per utterance
  (optional `[mm:ss]` prefix, `# goal: …` header). Timestamps are
  synthesized from word counts when the script has none.

Virtual clock
The pipeline's cadence rules (min new words, turn close, max interval),
play cooldowns and lookup budget all read an injected clock. The replay
drives that clock itself:
- silence is skipped: when the brain is idle the clock jumps straight to
  the next utterance (checking the cadence every fast-lane tick on the way,
  so interval rounds still fire where they would live);
- brain time is charged: while a fast-lane call is in flight the clock runs
  at `speed` × real time, so text that arrives during a slow call is
  coalesced into the next round exactly as in a live call. `speed=0` charges
  nothing (identical round boundaries for every model).
No wall-clock sleeps: a 5-minute conversation takes as long as its LLM
calls, not 5 minutes.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import structlog

from ..collab.fastlane import _TICK_SECONDS
from ..collab.pipeline import CollabPipeline
from ..collab.providers import LLMProvider
from ..collab.retrieval import LookupSource, Passage
from ..config import CLOUD_PROVIDERS, Config
from ..event_bus import EventBus, Topics

logger = structlog.get_logger(__name__)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "atlas_meeting.txt"

# Synthesized timing for scripts without timestamps: a normal meeting pace
# (~170 wpm) plus a short pause between turns.
WORDS_PER_SECOND = 2.8
TURN_GAP_SECONDS = 0.5

TICK_SECONDS = _TICK_SECONDS
PROVIDER_IDS: tuple[str, ...] = ("ollama", "openai", "openrouter")
RECORDED_TOPICS = (Topics.COLLAB_TOPIC, Topics.COLLAB_PLAY, Topics.BRAIN_CALL, Topics.BRAIN_ACT_STATE)
TAP_ACTIONS: tuple[str, ...] = ("respond", "fact_check", "explain")


class BenchError(Exception):
    """A problem the user must fix; `str(e)` says exactly what to do."""


# ── Inputs ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ReplayUtterance:
    id: str
    speaker: str
    text: str
    t: float  # seconds from the start of the conversation
    is_user: bool = False
    speaker_label: str = ""

    @property
    def words(self) -> int:
        return len(self.text.split())

    def payload(self) -> dict[str, Any]:
        """A `transcript.utterance` payload (docs/sidekick-contract.md)."""
        return {
            "id": self.id,
            "speaker_label": self.speaker_label or self.speaker,
            "display_name": self.speaker,
            "text": self.text,
            "timestamp": f"+{self.t:.2f}s",
            "source": "mic" if self.is_user else "loopback",
            "is_user": self.is_user,
        }


@dataclass
class BenchInput:
    label: str
    path: Path
    kind: Literal["session", "script"]
    utterances: list[ReplayUtterance]
    goal: str = ""
    # play_id -> {"vote": "up"|"down", "play": snapshot or None}
    votes: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def duration_seconds(self) -> float:
        if not self.utterances:
            return 0.0
        last = self.utterances[-1]
        return max(0.0, last.t - self.utterances[0].t) + last.words / WORDS_PER_SECOND

    @property
    def speakers(self) -> list[str]:
        seen: dict[str, None] = {}
        for u in self.utterances:
            seen.setdefault(u.speaker, None)
        return list(seen)

    @property
    def transcript_chars(self) -> int:
        return sum(len(u.speaker) + len(u.text) + 8 for u in self.utterances)


_SCRIPT_LINE = re.compile(
    r"^\s*(?:[-*]\s+)?"
    r"(?:\[(?P<ts>\d{1,2}:\d{2}(?::\d{2})?)\]\s*)?"
    r"(?:\*\*)?(?P<name>[A-Za-z][\w .'\-]{0,39}?)(?:\*\*)?\s*:(?:\*\*)?\s+(?P<text>\S.*)$"
)
_GOAL_LINE = re.compile(r"^\s*#+\s*goal\s*:\s*(?P<goal>.+)$", re.IGNORECASE)


def _clock_seconds(ts: str) -> float:
    parts = [int(p) for p in ts.split(":")]
    seconds = 0
    for p in parts:
        seconds = seconds * 60 + p
    return float(seconds)


def parse_script(text: str, *, user_name: str = "You") -> tuple[list[ReplayUtterance], str]:
    """Parse a `Name: line` script. Returns (utterances, goal).

    `# goal: …` sets the goal; other `#` lines are comments. A line without
    a `Name:` prefix continues the previous utterance. `[mm:ss]` prefixes
    set timestamps; otherwise they're synthesized from word counts.
    """
    goal = ""
    rows: list[dict[str, Any]] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        g = _GOAL_LINE.match(line)
        if g:
            goal = g.group("goal").strip()
            continue
        if line.startswith("#"):
            continue
        m = _SCRIPT_LINE.match(line)
        if m and len(m.group("name").split()) <= 4:
            rows.append(
                {
                    "name": m.group("name").strip(),
                    "text": m.group("text").strip(),
                    "ts": _clock_seconds(m.group("ts")) if m.group("ts") else None,
                }
            )
        elif rows:
            rows[-1]["text"] = f"{rows[-1]['text']} {line}"
        else:
            raise BenchError(
                f"Line {lineno} of the script isn't 'Name: what they said': {line[:60]!r}. "
                "Start every utterance with the speaker's name and a colon."
            )
    if not rows:
        raise BenchError("The script has no utterances. Write one 'Name: what they said' per line.")

    user_names = {user_name.lower(), "you", "me"}
    out: list[ReplayUtterance] = []
    t = 0.0
    for i, row in enumerate(rows):
        if row["ts"] is not None:
            t = max(t, float(row["ts"]))
        out.append(
            ReplayUtterance(
                id=f"u{i + 1}",
                speaker=row["name"],
                text=row["text"],
                t=t,
                is_user=row["name"].lower() in user_names,
                speaker_label=f"S_{row['name']}",
            )
        )
        t += len(row["text"].split()) / WORDS_PER_SECOND + TURN_GAP_SECONDS
    return out, goal


def _parse_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def load_session_transcript(path: Path, *, user_name: str = "You") -> list[ReplayUtterance]:
    """transcript.jsonl → utterances with times relative to the first one."""
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                row = json.loads(raw)
            except json.JSONDecodeError as e:
                raise BenchError(f"{path}:{lineno} is not valid JSON ({e.msg}); the recording may be truncated.") from e
            if isinstance(row, dict) and str(row.get("text") or "").strip():
                rows.append(row)
    if not rows:
        raise BenchError(
            f"{path} has no utterances. Record a conversation first (sophist start → Start), "
            "or bench a script with --session path\\to\\script.txt, or use --fixture."
        )
    out: list[ReplayUtterance] = []
    first_abs: float | None = None
    t = 0.0
    for i, row in enumerate(rows):
        text = " ".join(str(row["text"]).split())
        speaker = str(row.get("display_name") or row.get("speaker_label") or "?")
        abs_ts = _parse_ts(row.get("timestamp") or row.get("ts"))
        if abs_ts is not None:
            if first_abs is None:
                first_abs = abs_ts
            t = max(t, abs_ts - first_abs)
        if "is_user" in row:
            is_user = bool(row["is_user"])
        else:
            is_user = row.get("source") == "mic" or speaker == user_name
        out.append(
            ReplayUtterance(
                id=str(row.get("id") or f"u{i + 1}"),
                speaker=speaker,
                text=text,
                t=t,
                is_user=is_user,
                speaker_label=str(row.get("speaker_label") or speaker),
            )
        )
        if abs_ts is None:
            t += len(text.split()) / WORDS_PER_SECOND + TURN_GAP_SECONDS
    return out


def load_votes(session_dir: Path) -> dict[str, dict[str, Any]]:
    """Latest up/down vote per play from feedback.jsonl, with the play
    snapshot (from the vote itself, else from events.jsonl)."""
    feedback = session_dir / "feedback.jsonl"
    if not feedback.exists():
        return {}
    votes: dict[str, dict[str, Any]] = {}
    for raw in feedback.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        pid, vote = str(row.get("play_id") or ""), row.get("vote")
        if not pid or vote not in ("up", "down"):
            continue
        play = row.get("play") if isinstance(row.get("play"), dict) else None
        votes[pid] = {"vote": vote, "play": play}
    if not votes:
        return {}
    missing = {pid for pid, v in votes.items() if v["play"] is None}
    events = session_dir / "events.jsonl"
    if missing and events.exists():
        for raw in events.read_text(encoding="utf-8").splitlines():
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(ev, dict) and ev.get("topic") == Topics.COLLAB_PLAY:
                data = ev.get("data") or {}
                if isinstance(data, dict) and data.get("id") in missing:
                    votes[str(data["id"])]["play"] = data
    return votes


def _session_goal(session_dir: Path) -> str:
    meta = session_dir / "meta.json"
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
        return str(((data.get("config") or {}).get("collab") or {}).get("goal") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def _latest_session(sessions_dir: Path) -> Path | None:
    if not sessions_dir.is_dir():
        return None
    for d in sorted((p for p in sessions_dir.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True):
        transcript = d / "transcript.jsonl"
        if transcript.exists() and transcript.stat().st_size > 0:
            return d
    return None


def load_input(
    session: str | None,
    *,
    fixture: bool = False,
    sessions_dir: Path = Path("sessions"),
    user_name: str = "You",
) -> BenchInput:
    """Resolve what to replay: --fixture, --session PATH, else the newest
    recorded session with speech, else the bundled fixture."""
    if fixture:
        path = FIXTURE
    elif session:
        path = Path(session)
        if not path.exists():
            raise BenchError(
                f"--session {session} doesn't exist. Pass a sessions\\<timestamp> folder, a transcript.jsonl, "
                "or a 'Name: line' script (.txt / .md)."
            )
    else:
        latest = _latest_session(sessions_dir)
        path = latest if latest is not None else FIXTURE

    if path.is_dir():
        transcript = path / "transcript.jsonl"
        if not transcript.exists():
            raise BenchError(f"{path} has no transcript.jsonl. Point --session at a sessions\\<timestamp> folder.")
        return BenchInput(
            label=f"session {path}",
            path=path,
            kind="session",
            utterances=load_session_transcript(transcript, user_name=user_name),
            goal=_session_goal(path),
            votes=load_votes(path),
        )
    if path.suffix.lower() == ".jsonl":
        return BenchInput(
            label=f"session {path}",
            path=path,
            kind="session",
            utterances=load_session_transcript(path, user_name=user_name),
            goal=_session_goal(path.parent),
            votes=load_votes(path.parent),
        )
    utterances, goal = parse_script(path.read_text(encoding="utf-8"), user_name=user_name)
    label = f"fixture {path.name}" if path == FIXTURE else f"script {path}"
    return BenchInput(label=label, path=path, kind="script", utterances=utterances, goal=goal)


# ── Combos ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class LaneSpec:
    provider: str
    model: str

    def __str__(self) -> str:
        return f"{self.provider}:{self.model}"

    @property
    def cloud(self) -> bool:
        return self.provider in CLOUD_PROVIDERS

    @property
    def short(self) -> str:
        return self.model if self.provider == "ollama" else str(self)


@dataclass(frozen=True, slots=True)
class Combo:
    fast: LaneSpec
    deep: LaneSpec

    @property
    def label(self) -> str:
        return f"{self.fast.short} + {self.deep.short}"

    @property
    def cloud(self) -> bool:
        return self.fast.cloud or self.deep.cloud


def parse_lane_spec(spec: str) -> LaneSpec:
    """`ollama:<model>`, `openai:<model>` or `openrouter:<vendor/model>`."""
    provider, sep, model = spec.strip().partition(":")
    provider = provider.strip().lower()
    model = model.strip()
    if provider == "anthropic":
        raise BenchError(
            f"{spec!r}: there's no native Anthropic backend yet; use openrouter:anthropic/<model>, "
            "e.g. openrouter:anthropic/claude-haiku-4.5."
        )
    if not sep or provider not in PROVIDER_IDS:
        raise BenchError(
            f"{spec!r} isn't PROVIDER:MODEL. Use one of: ollama:<model>, openai:<model>, "
            "openrouter:<vendor/model> (e.g. ollama:qwen2.5:3b-instruct)."
        )
    if not model:
        raise BenchError(f"{spec!r} is missing the model name after '{provider}:'.")
    return LaneSpec(provider, model)


def build_combos(
    fast: Sequence[LaneSpec], deep: Sequence[LaneSpec], max_combos: int
) -> tuple[list[Combo], list[Combo]]:
    """Cross product in (fast, deep) order, de-duplicated. Returns
    (combos to run, combos dropped by the cap)."""
    seen: dict[Combo, None] = {}
    for f in fast:
        for d in deep:
            seen.setdefault(Combo(f, d), None)
    combos = list(seen)
    return combos[:max_combos], combos[max_combos:]


def config_for_combo(cfg: Config, combo: Combo, *, goal: str, consent: bool) -> Config:
    brain = cfg.brain.model_copy(
        update={
            "fast": cfg.brain.fast.model_copy(update={"provider": combo.fast.provider, "model": combo.fast.model}),
            "deep": cfg.brain.deep.model_copy(update={"provider": combo.deep.provider, "model": combo.deep.model}),
            "cloud_transcript_consent": consent,
        }
    )
    collab = cfg.collab.model_copy(update={"goal": goal})
    out = cfg.model_copy(update={"brain": brain, "collab": collab})
    # A replay must never write the user's saved Settings.
    out._user_settings_path = None
    return out


# ── Taps ──────────────────────────────────────────────────────────────────

_ACRONYM = re.compile(r"\b[A-Z][A-Z0-9]{1,6}(?:-\d+)?\b")
_PROPER = re.compile(r"(?<![.!?]\s)(?<!^)\b[A-Z][a-z]+[A-Za-z0-9]*\b")
_DIGIT = re.compile(r"\d")
_PUSHBACK = re.compile(r"\b(but|though|disagree|not sure|don't think|isn't|no\b|rather|worry)", re.IGNORECASE)


def _tap_score(u: ReplayUtterance, action: str) -> float:
    text = u.text
    proper = len(_PROPER.findall(text)) + len(_ACRONYM.findall(text))
    if action == "fact_check":
        return len(_DIGIT.findall(text)) * 2 + proper + (2 if re.search(r"\b(was|is|went|has)\b", text) else 0)
    if action == "explain":
        return len(_ACRONYM.findall(text)) * 2 + proper
    return (3 if text.rstrip().endswith("?") else 0) + len(_PUSHBACK.findall(text)) * 2 + u.words / 20


def pick_taps(utterances: Sequence[ReplayUtterance], n: int) -> list[tuple[str, str]]:
    """Deterministic tap plan: N (utterance_id, action) pairs cycling
    respond → fact_check → explain, each on the most salient not-yet-used
    line spoken by someone other than the user (skipping the first three
    lines so there's context). Same plan for every combo."""
    if n <= 0:
        return []
    candidates = [u for u in utterances[3:] if not u.is_user and u.words >= 6] or [
        u for u in utterances if u.words >= 3
    ]
    used: set[str] = set()
    plan: list[tuple[str, str]] = []
    for i in range(n):
        action = TAP_ACTIONS[i % len(TAP_ACTIONS)]
        pool = [u for u in candidates if u.id not in used]
        if not pool:
            break
        best = max(pool, key=lambda u: (_tap_score(u, action), -utterances.index(u)))
        used.add(best.id)
        plan.append((best.id, action))
    order = {u.id: i for i, u in enumerate(utterances)}
    return sorted(plan, key=lambda p: order[p[0]])


# ── Replay machinery ──────────────────────────────────────────────────────


class ReplayClock:
    """Virtual conversation clock (seconds). Advances at `speed` × real
    time on its own and can be jumped forward over silence."""

    def __init__(self, speed: float = 1.0, real: Callable[[], float] = time.perf_counter) -> None:
        self.speed = max(0.0, speed)
        self._real = real
        self._base = 0.0
        self._real0 = real()

    def __call__(self) -> float:
        return self._base + (self._real() - self._real0) * self.speed

    def reset(self) -> None:
        """Back to 0 now (the replay starts the clock when it starts)."""
        self._base = 0.0
        self._real0 = self._real()

    def jump_to(self, t: float) -> None:
        if t > self():
            self._base = t
            self._real0 = self._real()


@dataclass(slots=True)
class BenchEvent:
    topic: str
    payload: dict[str, Any]
    t: float  # virtual seconds


class RecordingBus(EventBus):
    """A fresh EventBus that also keeps every brain event with its
    virtual timestamp."""

    def __init__(self, clock: Callable[[], float]) -> None:
        super().__init__()
        self._clock = clock
        self.events: list[BenchEvent] = []

    async def publish(self, topic: str, payload: dict[str, Any]) -> None:
        if topic in RECORDED_TOPICS:
            self.events.append(BenchEvent(topic, dict(payload), self._clock()))
        await super().publish(topic, payload)


class CachedSource(LookupSource):
    """Retrieval shared across combos: every combo sees the same passages
    for the same query, and the internet is asked once."""

    def __init__(self, inner: LookupSource) -> None:
        self.inner = inner
        self.name = inner.name
        self._cache: dict[tuple[str, int], list[Passage]] = {}
        self._locks: dict[tuple[str, int], asyncio.Lock] = {}

    async def query(self, text: str, k: int = 3) -> list[Passage]:
        key = (" ".join(text.lower().split()), k)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key not in self._cache:
                self._cache[key] = list(await self.inner.query(text, k))
            return list(self._cache[key])


@dataclass
class ComboResult:
    combo: Combo
    events: list[BenchEvent] = field(default_factory=list)
    taps: list[dict[str, Any]] = field(default_factory=list)
    rounds_run: int = 0
    rounds_skipped_busy: int = 0
    utterances_fed: int = 0
    wall_seconds: float = 0.0
    virtual_seconds: float = 0.0
    interrupted: bool = False
    warmup_error: str | None = None

    def of(self, topic: str) -> list[BenchEvent]:
        return [e for e in self.events if e.topic == topic]


ProgressFn = Callable[[int, int, int], None]


class ComboReplay:
    """Replay one input through one combo. `result` holds whatever was
    collected, also when the run is cancelled (Ctrl+C)."""

    def __init__(
        self,
        cfg: Config,
        combo: Combo,
        inp: BenchInput,
        *,
        providers: dict[str, LLMProvider],
        sources: dict[str, LookupSource],
        speed: float = 1.0,
        taps: Sequence[tuple[str, str]] = (),
        consent: bool = False,
        real_clock: Callable[[], float] = time.perf_counter,
        on_progress: ProgressFn | None = None,
    ) -> None:
        self.cfg = config_for_combo(cfg, combo, goal=inp.goal or cfg.collab.goal, consent=consent)
        self.combo = combo
        self.inp = inp
        self.clock = ReplayClock(speed, real_clock)
        self.bus = RecordingBus(self.clock)
        self.pipeline = CollabPipeline(self.cfg, self.bus, providers=providers, sources=sources, clock=self.clock)
        self.taps = {uid: action for uid, action in taps}
        self.result = ComboResult(combo=combo, events=self.bus.events)
        self._on_progress = on_progress
        self._round: asyncio.Task[None] | None = None
        self._real = real_clock

    async def run(self) -> ComboResult:
        started = self._real()
        fast = self.pipeline.fast
        utterances = self.inp.utterances
        t0 = utterances[0].t if utterances else 0.0
        self.clock.reset()
        try:
            for i, u in enumerate(utterances):
                await self._advance_to(u.t - t0)
                await self.pipeline.ingest(u.payload())
                self.result.utterances_fed = i + 1
                action = self.taps.get(u.id)
                if action is not None:
                    request_id = self.pipeline.deep.act(action, u.id, None)
                    self.result.taps.append(
                        {"utterance_id": u.id, "action": action, "request_id": request_id, "t": self.clock()}
                    )
                self._maybe_start_round()
                if self._on_progress is not None:
                    self._on_progress(i + 1, len(utterances), fast.rounds_run)
                await asyncio.sleep(0)
            # Let the final interval round fire on the trailing text. If a call
            # is still in flight at the horizon, text that arrived during it
            # is still pending: wait for it and give that text its round too.
            # (A session too short for the warm-up gets its first round then.)
            fast_cfg = self.cfg.brain.fast
            wait = max(fast_cfg.max_interval_seconds, fast_cfg.warmup_seconds) + TICK_SECONDS
            horizon = (utterances[-1].t - t0 if utterances else 0.0) + wait
            while True:
                await self._advance_to(horizon)
                if self._round is None or self._round.done():
                    break
                await self._round
                horizon = self.clock() + wait
            await self.pipeline.deep.wait_idle()
        except asyncio.CancelledError:
            self.result.interrupted = True
            raise
        finally:
            if self._round is not None and not self._round.done():
                self._round.cancel()
                await asyncio.gather(self._round, return_exceptions=True)
            self.result.rounds_run = fast.rounds_run
            self.result.rounds_skipped_busy = fast.rounds_skipped_busy
            self.result.wall_seconds = self._real() - started
            self.result.virtual_seconds = self.clock()
            await self.pipeline.close()
        return self.result

    def _maybe_start_round(self) -> None:
        fast = self.pipeline.fast
        if (self._round is None or self._round.done()) and fast.should_run():
            self._round = asyncio.create_task(self._run_round())

    async def _run_round(self) -> None:
        try:
            await self.pipeline.fast.run_round()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("bench.round_crashed", combo=self.combo.label)

    async def _advance_to(self, target: float) -> None:
        """Move the virtual clock to `target`, firing rounds on the way the
        way the live 0.25 s fast-lane tick would."""
        while True:
            in_flight = self._round is not None and not self._round.done()
            if in_flight:
                assert self._round is not None
                if self.clock.speed == 0:
                    await self._round
                    continue
                remaining = (target - self.clock()) / self.clock.speed
                if remaining <= 0:
                    return
                await asyncio.wait({self._round}, timeout=remaining)
                continue
            self._maybe_start_round()
            if self._round is not None and not self._round.done():
                await asyncio.sleep(0)
                continue
            now = self.clock()
            if now >= target:
                return
            self.clock.jump_to(min(now + TICK_SECONDS, target))
            await asyncio.sleep(0)
