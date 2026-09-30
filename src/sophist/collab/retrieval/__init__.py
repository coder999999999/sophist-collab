"""Retrieval registry.

Each enabled source is instantiated once at startup and dispatched by
name from the pipeline. Sources fail soft: if notes_path is None the
notes source isn't built; if the web fetch errors the source returns [].
"""

from __future__ import annotations

import structlog

from ...config import CollabConfig
from .base import LookupSource, Passage

logger = structlog.get_logger(__name__)


def build_sources(cfg: CollabConfig) -> dict[str, LookupSource]:
    """Build the active source registry from CollabConfig.sources.

    Lazy-imports each backend so test environments without
    sentence-transformers (or with a missing notes_path) don't pay the
    import cost.
    """
    out: dict[str, LookupSource] = {}
    for name in cfg.sources:
        try:
            source = build_one(name, cfg)
        except Exception:
            logger.exception("collab.retrieval.build_failed", source=name)
            continue
        if source is not None:
            out[name] = source
    logger.info("collab.retrieval.built", names=list(out.keys()))
    return out


def build_one(name: str, cfg: CollabConfig) -> LookupSource | None:
    if name == "notes":
        if cfg.notes_path is None:
            logger.info("collab.retrieval.notes_skipped", reason="no notes_path")
            return None
        from .notes import NotesSource
        return NotesSource(notes_path=cfg.notes_path)
    if name == "web":
        from .web import WebSource
        return WebSource()
    if name == "wikipedia":
        from .wikipedia import WikipediaSource
        return WikipediaSource()
    logger.warning("collab.retrieval.unknown_source", name=name)
    return None


__all__ = ["LookupSource", "Passage", "build_one", "build_sources"]
