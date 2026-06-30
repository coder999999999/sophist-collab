"""Utterance — the unit of work flowing through capture → STT → diarize → brain.

Restored after the v1 teardown left six call sites importing it. The type
itself was never v1-brain-specific (no fallacy/persona/pattern fields); it
just carries enough to render a transcript card and route to whatever
analyzer is wired up downstream.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID, uuid4


@dataclass(kw_only=True, slots=True)
class Utterance:
    id: UUID = field(default_factory=uuid4)
    speaker_label: str
    display_name: str = ""
    text: str = ""
    duration_seconds: float = 0.0
    source: str = "loopback"
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
