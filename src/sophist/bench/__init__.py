"""`sophist bench`: which model setup is fastest, cheapest and best for
your conversations (docs/bench.md, docs/sidekick-plan.md §4.5).

- replay.py  — inputs (recorded session or `Name: line` script), combos,
               virtual-clock replay through a real CollabPipeline
- judge.py   — batched LLM judge (grounded / useful / non-redundant, topic accuracy)
- report.py  — percentiles, $/hour, recommendation, table, report.md + results.json
- runner.py  — orchestration, consent gate, progress, Ctrl+C, --dry-run
"""

from __future__ import annotations

from .replay import (
    BenchError,
    BenchInput,
    Combo,
    ComboReplay,
    LaneSpec,
    load_input,
    parse_lane_spec,
    parse_script,
)
from .runner import BenchOptions, BenchOutcome, run_bench

__all__ = [
    "BenchError",
    "BenchInput",
    "BenchOptions",
    "BenchOutcome",
    "Combo",
    "ComboReplay",
    "LaneSpec",
    "load_input",
    "parse_lane_spec",
    "parse_script",
    "run_bench",
]
