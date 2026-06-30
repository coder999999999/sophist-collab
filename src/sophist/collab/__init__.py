"""Sophist Collab brain (v2).

The quiet-co-pilot brain. Subscribes to transcript.utterance, maintains a
rolling summary of what's being discussed, surfaces lookup cards on
triggered references, and emits soft "you could ask / mention" suggestions
(verbosity-gated).

Layout (built phase by phase per CLAUDE.md):

- goal.py       — goal/context model + in-process store
- summarizer.py — rolling summary loop (Phase 1)
- llm.py        — Ollama wrapper, tool-use for lookups (Phase 1 → 2)
- pipeline.py   — orchestrates utterance → summary + lookups + suggestions
- retrieval/    — LookupSource backends (Phase 2)
- triggers.py   — rate-limit / dedup helpers (Phase 2)
- suggestions.py — additive layer (Phase 3)
- argue.py      — v0.2 argue-mode generator (Phase 4)
"""

from __future__ import annotations

from .pipeline import CollabPipeline

__all__ = ["CollabPipeline"]
