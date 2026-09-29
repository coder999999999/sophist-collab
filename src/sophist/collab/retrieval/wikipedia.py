"""Wikipedia LookupSource.

Direct REST API. Three endpoints:
- `/w/api.php?action=opensearch` for fuzzy autocomplete on the query
  string (handles "stripe" → "Stripe (company)"-style disambiguation)
- `/w/api.php?action=query&list=search` full-text search, the fallback
  when opensearch finds no title (it only matches title prefixes, so a
  phrase like "kubernetes operator pattern" gets nothing from it)
- `/api/rest_v1/page/summary/{title}` for the cleaned extract

Free, no key. Fails soft — any HTTP error returns an empty list.
"""

from __future__ import annotations

import httpx
import structlog

from .base import LookupSource, Passage

logger = structlog.get_logger(__name__)

_OPENSEARCH = "https://en.wikipedia.org/w/api.php"
_SUMMARY = "https://en.wikipedia.org/api/rest_v1/page/summary"
_UA = "sophist-collab/0.1 (+https://github.com/coder999999999/sophist-collab)"


class WikipediaSource(LookupSource):
    name = "wikipedia"

    def __init__(self) -> None:
        self._client = httpx.AsyncClient(
            timeout=8.0,
            headers={"User-Agent": _UA, "accept": "application/json"},
        )

    async def query(self, text: str, k: int = 3) -> list[Passage]:
        text = text.strip()
        if not text:
            return []
        titles = await self._opensearch(text, limit=max(k, 3))
        if not titles:
            titles = await self._fulltext(text, limit=max(k, 3))
        if not titles:
            return []
        out: list[Passage] = []
        for title in titles[:k]:
            passage = await self._summary(title)
            if passage is not None:
                out.append(passage)
        return out

    async def _opensearch(self, q: str, limit: int) -> list[str]:
        try:
            r = await self._client.get(
                _OPENSEARCH,
                params={
                    "action": "opensearch",
                    "search": q,
                    "limit": str(limit),
                    "namespace": "0",
                    "format": "json",
                },
            )
            r.raise_for_status()
        except httpx.HTTPError:
            logger.warning("collab.wikipedia.opensearch_failed", query=q)
            return []
        # opensearch returns [query, [titles], [descriptions], [urls]]
        data = r.json()
        if not isinstance(data, list) or len(data) < 2:
            return []
        titles = data[1]
        return [str(t) for t in titles if t]

    async def _fulltext(self, q: str, limit: int) -> list[str]:
        try:
            r = await self._client.get(
                _OPENSEARCH,
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": q,
                    "srlimit": str(limit),
                    "srnamespace": "0",
                    "format": "json",
                },
            )
            r.raise_for_status()
        except httpx.HTTPError:
            logger.warning("collab.wikipedia.search_failed", query=q)
            return []
        hits = (r.json().get("query") or {}).get("search") or []
        return [str(h["title"]) for h in hits if h.get("title")]

    async def _summary(self, title: str) -> Passage | None:
        try:
            r = await self._client.get(f"{_SUMMARY}/{title.replace(' ', '_')}")
            r.raise_for_status()
        except httpx.HTTPError:
            logger.warning("collab.wikipedia.summary_failed", title=title)
            return None
        data = r.json()
        extract = (data.get("extract") or "").strip()
        if not extract:
            return None
        url = (
            data.get("content_urls", {}).get("desktop", {}).get("page")
            or f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}"
        )
        return Passage(
            title=str(data.get("title") or title),
            body=extract[:600],
            url_or_path=url,
            source=self.name,
        )

    async def aclose(self) -> None:
        await self._client.aclose()
