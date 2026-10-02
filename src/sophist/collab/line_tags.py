"""Line tags: a small optional label on transcript lines that are clearly
a joke, sarcastic, or (at level `all`) clearly carry a feeling.

Spec: docs/superpowers/specs/2026-10-02-line-tags-design.md.

Two switches. `collab.line_tags.enabled` (config.yaml) decides whether the
pipeline builds a LineTagger at all; when it doesn't, nothing here runs.
`level` (off | fun | all) is the user's choice from Settings and is saved
to settings.yaml. At `off` the tagger makes no calls.

The tagger makes its own small call rather than riding on the fast-lane
round: the Jev gate skips most fast-lane text calls, and keeping it apart
means `off` costs nothing and a tagging failure can't touch topics or
plays. It uses the fast lane's provider and model (and cloud consent), and
its calls show up in the ledger as lane "fast", action "tags".
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, get_args

import structlog

from ..config import LineTagLevel, LineTagsConfig
from ..event_bus import EventBus, Topics
from .plays import BufferedLine, find_quote
from .providers import SettingsError

if TYPE_CHECKING:
    from ..user_settings import UserSettingsFile
    from .ledger import BrainLedger
    from .providers import BrainSettings
    from .state import BrainState

logger = structlog.get_logger(__name__)

LEVELS: tuple[str, ...] = get_args(LineTagLevel)
FUN_TAGS: tuple[str, ...] = ("joking", "sarcastic")
FEELING_TAGS: tuple[str, ...] = ("excited", "worried", "frustrated", "unsure")

_TAG_HELP = {
    "joking": "a joke, a tease, or playful exaggeration meant to get a laugh",
    "sarcastic": "says the opposite of what they mean, or deadpan mock praise (\"great, another Friday deploy\")",
    "excited": "clearly thrilled or eager",
    "worried": "clearly anxious that something will go wrong",
    "frustrated": "clearly annoyed or fed up",
    "unsure": "clearly hesitant or doesn't know",
}

_TICK_SECONDS = 0.5
# Tags kept for reconnects; one capture session rarely tags more.
_TAG_RING = 500


class LineTagsError(ValueError):
    """A change that must be rejected; `str(e)` is the 400 detail."""


def allowed_tags(level: str) -> tuple[str, ...]:
    if level == "fun":
        return FUN_TAGS
    if level == "all":
        return FUN_TAGS + FEELING_TAGS
    return ()


def disabled_snapshot() -> dict[str, Any]:
    """What GET /api/collab/line_tags says when the feature is switched off."""
    return {"enabled": False, "level": "off", "levels": list(LEVELS), "tags": []}


def line_tags_system(level: str, *, tag_user: bool) -> str:
    tags = allowed_tags(level)
    meanings = "\n".join(f"{t} = {_TAG_HELP[t]}" for t in tags)
    user_rule = "" if tag_user else " Never tag lines marked [user]."
    return (
        "You read a live conversation transcript and mark the few lines whose tone is unmistakable. "
        "Reply with ONE JSON object: {\"tags\": [...]}.\n"
        f"Tags you may use:\n{meanings}\n"
        "Most lines get no tag, and [] is the normal answer. Tag only lines marked <NEW, at most one tag per line, "
        "and only when anyone reading the line would agree. Read it from how the person speaks, not from the subject: "
        f"a line about a failed deploy is not worried unless the speaker sounds worried.{user_rule}\n"
        "id = the line's id, like u12. quote = the words in that line that show it, 2-12 words copied exactly. "
        "confidence = 0 to 1."
    )


def build_line_tags_prompt(lines: Sequence[BufferedLine], new_ids: set[str]) -> str:
    out = []
    for line in lines:
        mark = " [user]" if line.is_user else ""
        new = " <NEW" if line.id in new_ids else ""
        out.append(f"[{line.id}] {line.speaker}{mark}: {line.text}{new}")
    return "TRANSCRIPT (oldest first; only lines marked <NEW may be tagged):\n" + "\n".join(out)


def line_tags_schema(level: str) -> dict[str, Any]:
    item = {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "tag": {"type": "string", "enum": list(allowed_tags(level)) or list(FUN_TAGS)},
            "quote": {"type": "string"},
            "confidence": {"type": "number"},
        },
        "required": ["id", "tag", "quote", "confidence"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {"tags": {"type": "array", "items": item}},
        "required": ["tags"],
        "additionalProperties": False,
    }


def parse_tags(
    data: Any,
    lines: Sequence[BufferedLine],
    *,
    new_ids: set[str],
    level: str,
    config: LineTagsConfig,
    already: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], list[str]]:
    """Keep only tags the spec allows: a known tag allowed at `level`, on a
    new line that isn't the user's (unless tag_user), with a quote copied
    from that line, confident enough, one per line, capped per round.
    Returns (tags as `collab.line_tags` items, rejection reasons)."""
    kept: list[dict[str, Any]] = []
    rejected: list[str] = []
    raw = data.get("tags") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return kept, rejected
    allowed = allowed_tags(level)
    known = FUN_TAGS + FEELING_TAGS
    by_id = {line.id: line for line in lines}
    tagged = set(already)
    for item in raw:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("id") or "").strip()
        tag = str(item.get("tag") or "").strip().lower()
        if tag not in known:
            rejected.append(f"tag:unknown:{tag[:20]}")
            continue
        if tag not in allowed:
            rejected.append(f"tag:level:{tag}")
            continue
        line = by_id.get(uid)
        if line is None:
            rejected.append(f"tag:line:{uid[:20]}")
            continue
        if uid not in new_ids:
            rejected.append(f"tag:old_line:{uid}")
            continue
        if line.is_user and not config.tag_user:
            rejected.append(f"tag:user:{uid}")
            continue
        try:
            confidence = float(item.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < config.min_confidence:
            rejected.append(f"tag:confidence:{uid}")
            continue
        found = find_quote(str(item.get("quote") or ""), [line])
        if found is None:
            rejected.append(f"tag:quote:{uid}")
            continue
        if uid in tagged:
            rejected.append(f"tag:duplicate:{uid}")
            continue
        if len(kept) >= config.max_per_round:
            rejected.append(f"tag:cap:{uid}")
            continue
        tagged.add(uid)
        kept.append({"utterance_id": uid, "tag": tag, "quote": found[1]})
    return kept, rejected


class LineTagger:
    def __init__(
        self,
        *,
        config: LineTagsConfig,
        settings: BrainSettings,
        ledger: BrainLedger,
        state: BrainState,
        bus: EventBus,
        persist: UserSettingsFile | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = config
        self._settings = settings
        self._ledger = ledger
        self._state = state
        self._bus = bus
        self._persist = persist
        self._clock = clock
        self._level: str = config.level
        self._tags: dict[str, dict[str, Any]] = {}
        self._pending: list[str] = []
        self._pending_since: float | None = None
        self._lock = asyncio.Lock()
        self._level_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self.rounds_run = 0

    # ── Reads ──────────────────────────────────────────────────────────────

    @property
    def level(self) -> str:
        return self._level

    def snapshot(self) -> dict[str, Any]:
        return {"enabled": True, "level": self._level, "levels": list(LEVELS), "tags": list(self._tags.values())}

    # ── Lifecycle ──────────────────────────────────────────────────────────

    def reset(self) -> None:
        """New capture session: forget tags and pending lines, keep the level."""
        self._tags.clear()
        self._pending = []
        self._pending_since = None

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(_TICK_SECONDS)
            try:
                await self.maybe_run()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("brain.tags.round_crashed")

    # ── Changing the level ─────────────────────────────────────────────────

    async def set_level(self, level: Any) -> dict[str, Any]:
        if level not in LEVELS:
            raise LineTagsError(f"Line tags level must be one of: {', '.join(LEVELS)}.")
        async with self._level_lock:
            if level == self._level:
                return self.snapshot()
            was = self._level
            self._level = level
            if was == "off":
                self._look_back()
            elif level == "off":
                self._pending = []
                self._pending_since = None
            logger.info("collab.line_tags.level_changed", level=level)
            if self._persist is not None:
                await self._persist.save({"collab": {"line_tags": {"level": level}}})
            await self._bus.publish(Topics.COLLAB_LINE_TAGS, {"level": level, "tags": []})
            return self.snapshot()

    def _look_back(self) -> None:
        """Just turned on: treat the last few untagged lines as new and run
        on the next tick, so the user sees it work without waiting."""
        n = self._cfg.lookback_lines
        recent = [x for x in self._state.recent_lines(n) if self._eligible(x) and x.id not in self._tags]
        if not recent:
            return
        self._pending = [x.id for x in recent]
        self._pending_since = self._clock() - self._cfg.max_interval_seconds

    # ── Cadence ────────────────────────────────────────────────────────────

    def _eligible(self, line: BufferedLine) -> bool:
        return self._cfg.tag_user or not line.is_user

    def note_utterance(self, line: BufferedLine) -> None:
        if self._level == "off" or not self._eligible(line):
            return
        if self._pending_since is None:
            self._pending_since = self._clock()
        self._pending.append(line.id)

    def should_run(self) -> bool:
        if self._level == "off" or not self._pending or self._pending_since is None:
            return False
        if len(self._pending) >= self._cfg.min_new_lines:
            return True
        return self._clock() - self._pending_since >= self._cfg.max_interval_seconds

    async def maybe_run(self) -> list[dict[str, Any]] | None:
        if self._lock.locked() or not self.should_run():
            return None
        return await self.run_round()

    # ── One round ──────────────────────────────────────────────────────────

    async def run_round(self) -> list[dict[str, Any]] | None:
        """Tag the pending lines now. None when there was nothing to do or
        the call failed; otherwise the tags published (maybe [])."""
        if self._lock.locked():
            return None
        async with self._lock:
            return await self._run_locked()

    async def _run_locked(self) -> list[dict[str, Any]] | None:
        level = self._level
        if level == "off" or not self._pending:
            return None
        new_ids = set(self._pending)
        self._pending = []
        self._pending_since = None
        buffered = list(self._state.lines)
        first_new = next((i for i, line in enumerate(buffered) if line.id in new_ids), None)
        if first_new is None:
            return None
        # The last context_lines, reaching further back (plus two lines of
        # lead-in) when a lookback's first new line is older than that.
        start = max(0, min(len(buffered) - self._cfg.context_lines, first_new - 2))
        lines = buffered[start:]

        try:
            provider, sel = self._settings.resolve("fast")
        except SettingsError as e:
            logger.warning("brain.tags.lane_unavailable", error=str(e))
            return None
        system = line_tags_system(level, tag_user=self._cfg.tag_user)
        user = build_line_tags_prompt(lines, new_ids)
        result = await provider.complete_json(
            model=sel.model,
            system=system,
            user=user,
            schema=line_tags_schema(level),
            schema_name="line_tags",
            max_tokens=300,
            temperature=0.0,
        )
        await self._ledger.record(lane="fast", action="tags", result=result, system=system, user=user)
        self.rounds_run += 1
        if result.data is None:
            return None
        tags, rejected = parse_tags(
            result.data, lines, new_ids=new_ids, level=level, config=self._cfg, already=set(self._tags)
        )
        if rejected:
            logger.info("brain.tags.rejected", items=rejected)
        # The user may have stepped the level down while the call ran.
        allowed = allowed_tags(self._level)
        tags = [t for t in tags if t["tag"] in allowed]
        if not tags:
            return []
        for t in tags:
            self._tags[t["utterance_id"]] = t
        while len(self._tags) > _TAG_RING:
            self._tags.pop(next(iter(self._tags)))
        await self._bus.publish(Topics.COLLAB_LINE_TAGS, {"level": self._level, "tags": tags})
        return tags
