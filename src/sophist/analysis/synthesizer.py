"""Legacy v1 synthesizer stub.

The rolling-summary loop that lived here is being lifted into
`collab/summarizer.py` in Phase 1 (see CLAUDE.md). Until then, this file
exists only so `from .analysis.synthesizer import ConversationSynthesizer`
in [context.py](../context.py)'s TYPE_CHECKING block resolves. The class
is never instantiated in v2 — `ctx.synthesizer` stays None and the
orchestrator's `if ctx.synthesizer is not None` guards skip the calls.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ConversationSynthesizer:
    async def start(self) -> None:
        raise NotImplementedError(
            "v1 ConversationSynthesizer is a stub. The v2 brain lives in "
            "sophist.collab.summarizer (Phase 1, not yet built)."
        )

    async def stop(self) -> None:
        return None
