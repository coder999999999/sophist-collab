"""Lookup settings, changed live from Settings → Lookups.

Which sources the brain may consult (notes / wikipedia / web), the notes
folder, the auto look-up budget, and the glossary (names and terms the
room uses). Changes apply to the running pipeline at once and are saved to
config/settings.yaml like the other Settings.

The pipeline, deep lane and this class share one `sources` dict, so adding
or removing a source here is seen everywhere; the fast lane keeps its own
list of names and is told about changes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from ..config import CollabConfig
from .retrieval import LookupSource, build_one

if TYPE_CHECKING:
    from ..user_settings import UserSettingsFile
    from .fastlane import FastLane
    from .lexicon import RoomLexicon
    from .triggers import LookupBudget

logger = structlog.get_logger(__name__)

ORDER = ("notes", "wikipedia", "web")

_SOURCE_INFO = {
    "notes": ("Your notes", "Markdown files in a folder on this PC. Searched locally; nothing leaves the PC."),
    "wikipedia": ("Wikipedia", "Looks up names and terms on Wikipedia."),
    "web": ("Web", "Web search: Brave Search with a key (Settings → Keys), else a DuckDuckGo scrape."),
}

GLOSSARY_MAX = 200
GLOSSARY_TERM_MAX = 60


class LookupSettingsError(ValueError):
    """A change that must be rejected; `str(e)` is the 400 detail."""


class LookupSettings:
    def __init__(
        self,
        cfg: CollabConfig,
        sources: dict[str, LookupSource],
        *,
        budget: LookupBudget,
        lexicon: RoomLexicon,
        fast: FastLane,
        persist: UserSettingsFile | None = None,
        build: Callable[[str, CollabConfig], LookupSource | None] = build_one,
    ) -> None:
        self._cfg = cfg.model_copy()
        self._sources = sources
        self._budget = budget
        self._lexicon = lexicon
        self._fast = fast
        self._persist = persist
        self._build = build
        self._lock = asyncio.Lock()
        self._warm: asyncio.Task[None] | None = None

    # ── Reads ──────────────────────────────────────────────────────────────

    def snapshot(self) -> dict[str, Any]:
        wanted = set(self._cfg.sources)
        out = []
        for sid in ORDER:
            label, hint = _SOURCE_INFO[sid]
            available, reason = True, None
            if sid == "notes" and self._cfg.notes_path is None:
                available, reason = False, "Pick a notes folder first."
            out.append({
                "id": sid,
                "label": label,
                "hint": hint,
                "enabled": sid in wanted and sid in self._sources,
                "available": available,
                "reason": reason,
            })
        notes = self._sources.get("notes")
        status = getattr(notes, "status", None)
        return {
            "sources": out,
            "notes": {
                "path": str(self._cfg.notes_path) if self._cfg.notes_path else None,
                **(status() if callable(status) else {"state": "off", "files": 0, "passages": 0, "error": None}),
            },
            "lookup_budget_per_minute": self._cfg.lookup_budget_per_minute,
            "glossary": list(self._cfg.glossary),
        }

    # ── Writes ─────────────────────────────────────────────────────────────

    async def update(self, body: dict[str, Any]) -> dict[str, Any]:
        """Validate everything first, then apply. Any subset of
        {sources, notes_path, lookup_budget_per_minute, glossary}."""
        async with self._lock:
            saved: dict[str, Any] = {}
            notes_path = self._cfg.notes_path
            if "notes_path" in body:
                notes_path = _notes_path(body["notes_path"])
                if notes_path != self._cfg.notes_path:
                    saved["notes_path"] = str(notes_path) if notes_path else None

            sources: list[str] = list(self._cfg.sources)
            if "sources" in body:
                sources = _sources(body["sources"])
                if "notes" in sources and notes_path is None and "notes" not in self._cfg.sources:
                    raise LookupSettingsError("Pick a notes folder before turning on your notes.")
            elif "notes_path" in body:
                # Picking a folder means "use my notes"; clearing it, the opposite.
                if notes_path is not None and self._cfg.notes_path is None and "notes" not in sources:
                    sources = [s for s in ORDER if s in {*sources, "notes"}]
                elif notes_path is None and "notes" in sources:
                    sources = [s for s in sources if s != "notes"]
            if sources != list(self._cfg.sources):
                saved["sources"] = sources

            budget = self._cfg.lookup_budget_per_minute
            if "lookup_budget_per_minute" in body:
                budget = body["lookup_budget_per_minute"]
                if not isinstance(budget, int) or isinstance(budget, bool) or not 1 <= budget <= 60:
                    raise LookupSettingsError("Look-ups per minute must be a whole number from 1 to 60.")
                if budget != self._cfg.lookup_budget_per_minute:
                    saved["lookup_budget_per_minute"] = budget

            glossary = list(self._cfg.glossary)
            if "glossary" in body:
                glossary = _glossary(body["glossary"])
                if glossary != list(self._cfg.glossary):
                    saved["glossary"] = glossary

            if not saved:
                return self.snapshot()

            notes_moved = notes_path != self._cfg.notes_path
            self._cfg = self._cfg.model_copy(update={
                "sources": sources,
                "notes_path": notes_path,
                "lookup_budget_per_minute": budget,
                "glossary": glossary,
            })
            await self._apply_sources(rebuild_notes=notes_moved)
            self._budget.per_minute = budget
            self._lexicon.set_source("glossary", glossary)
            logger.info("collab.lookups_changed", keys=sorted(saved), sources=list(self._sources))
            if self._persist is not None:
                await self._persist.save({"collab": saved})
            return self.snapshot()

    async def _apply_sources(self, *, rebuild_notes: bool) -> None:
        wanted = [s for s in ORDER if s in self._cfg.sources]
        for sid in list(self._sources):
            if sid not in wanted or (sid == "notes" and rebuild_notes):
                await _close(self._sources.pop(sid))
        for sid in wanted:
            if sid in self._sources:
                continue
            try:
                source = self._build(sid, self._cfg)
            except Exception:
                logger.exception("collab.retrieval.build_failed", source=sid)
                continue
            if source is not None:
                self._sources[sid] = source
                if sid == "notes":
                    self._start_indexing(source)
        # Keep the canonical order; the deep lane walks it for fallbacks.
        ordered = {sid: self._sources[sid] for sid in ORDER if sid in self._sources}
        self._sources.clear()
        self._sources.update(ordered)
        self._fast.set_sources(list(self._sources))

    def _start_indexing(self, source: LookupSource) -> None:
        # Index now so Settings can show the result, instead of on the first
        # look-up in the middle of a call.
        warm = getattr(source, "warm", None)
        if callable(warm):
            self._warm = asyncio.create_task(warm())


async def _close(source: LookupSource) -> None:
    aclose = getattr(source, "aclose", None)
    if aclose is not None:
        try:
            await aclose()
        except Exception:
            logger.warning("collab.lookups.source_close_failed", source=source.name)


def _notes_path(value: Any) -> Path | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        raise LookupSettingsError("notes_path must be a folder path or null.")
    path = Path(value.strip().strip('"')).expanduser()
    if not path.is_absolute():
        raise LookupSettingsError(r"Use the full folder path, like C:\Users\you\Documents\Notes.")
    if not path.is_dir():
        raise LookupSettingsError(f"{path} isn't a folder on this PC. Copy the path from File Explorer's address bar.")
    return path


def _sources(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(s, str) for s in value):
        raise LookupSettingsError(f"sources must be a list drawn from: {', '.join(ORDER)}.")
    unknown = [s for s in value if s not in ORDER]
    if unknown:
        raise LookupSettingsError(f"Unknown source {unknown[0]!r}; use: {', '.join(ORDER)}.")
    return [s for s in ORDER if s in value]


def _glossary(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(t, str) for t in value):
        raise LookupSettingsError("glossary must be a list of names and terms.")
    out: list[str] = []
    seen: set[str] = set()
    for raw in value:
        term = " ".join(raw.split())
        if not term or term.casefold() in seen:
            continue
        if len(term) > GLOSSARY_TERM_MAX:
            raise LookupSettingsError(f"Keep each name or term under {GLOSSARY_TERM_MAX} characters: {term[:30]}…")
        seen.add(term.casefold())
        out.append(term)
    if len(out) > GLOSSARY_MAX:
        raise LookupSettingsError(f"That's more than {GLOSSARY_MAX} names and terms; keep the ones people actually say.")
    return out
