"""Sophist Collab brain — the sidekick (v3, docs/sidekick-plan.md).

- fastlane.py  — one structured call per round: topic, mode, triggers, ≤1 play
- deeplane.py  — lookups, fact-checks and tap actions on a bigger model
- plays.py     — play/trigger dataclasses + quote/anchor verification
- modes.py     — conversation modes, per-mode emphasis and cooldowns
- providers/   — ollama (default) and OpenAI-compatible cloud backends
- ledger.py    — per-call tokens / latency / dollars
- goal.py      — {text, mode_override, chattiness}
- state.py     — ring buffers for reconnecting clients
- triggers.py  — lookup budget + dedup
- retrieval/   — notes, web, wikipedia sources
- pipeline.py  — wiring + lifecycle
"""

from __future__ import annotations

from .pipeline import CollabPipeline

__all__ = ["CollabPipeline"]
