"""LookupSource ABC + Passage payload type.

Each source is asked `query(text, k)` and returns 0+ passages. The
pipeline wraps these into COLLAB_LOOKUP events keyed to the anchor
utterance. Sources are responsible for their own timeouts and error
isolation — a failing source returns an empty list and logs; it does not
raise upward.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Passage:
    title: str
    body: str
    # External URL for web/wikipedia results; absolute file path for
    # local-notes results. The UI distinguishes display by `source`.
    url_or_path: str
    # Which backend produced this. Mirrors the SourceName literal in
    # config.py so the UI can style/icon by origin.
    source: str

    def to_payload(self) -> dict:
        return {
            "title": self.title,
            "body": self.body,
            "url_or_path": self.url_or_path,
            "source": self.source,
        }


class LookupSource(ABC):
    """Anything that turns a free-text query into 0+ Passages."""

    name: str = ""

    @abstractmethod
    async def query(self, text: str, k: int = 3) -> list[Passage]:
        """Return up to k passages relevant to `text`. Empty list on no
        match or on failure — never raise. The pipeline relies on this
        to fail soft, since one wonky backend shouldn't take down the
        right pane."""
