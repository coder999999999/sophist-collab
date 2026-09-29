"""Web search LookupSource — DuckDuckGo HTML.

DDG's html.duckduckgo.com endpoint is the lowest-friction zero-config
search backend. It's a scrape, which means it's fragile by design, so
this source fails soft: any parse/network issue returns [] and logs.

Flow:
1. GET https://html.duckduckgo.com/html/?q=<query>
2. Parse SERP rows (BeautifulSoup) — each row has a result title + URL.
3. For up to k results, GET the target URL and extract main-body text.
4. Truncate body to ~600 chars.

Phase 2 keeps the extractor simple: pull all <p> text, strip nav/script,
join with spaces. Good enough for Wikipedia/blog-shaped pages; weak on
SPAs that hide content behind JS. A future swap for trafilatura or
readability-lxml would be worth it if the body quality bites.
"""

from __future__ import annotations

from urllib.parse import urlparse

import httpx
import structlog
from bs4 import BeautifulSoup

from .base import LookupSource, Passage

logger = structlog.get_logger(__name__)

_SERP = "https://html.duckduckgo.com/html/"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)


class WebSource(LookupSource):
    name = "web"

    def __init__(self) -> None:
        self._client = httpx.AsyncClient(
            timeout=10.0,
            headers={"User-Agent": _UA},
            follow_redirects=True,
        )

    async def query(self, text: str, k: int = 3) -> list[Passage]:
        text = text.strip()
        if not text:
            return []
        hits = await self._serp(text, limit=max(k, 3))
        if not hits:
            return []
        out: list[Passage] = []
        for title, url in hits[:k]:
            body = await self._fetch_body(url)
            if not body:
                # SERP-only fallback: card still useful with title + URL.
                body = title
            out.append(
                Passage(
                    title=title,
                    body=body[:600],
                    url_or_path=url,
                    source=self.name,
                )
            )
        return out

    async def _serp(self, q: str, limit: int) -> list[tuple[str, str]]:
        try:
            r = await self._client.post(_SERP, data={"q": q, "kl": "us-en"})
            r.raise_for_status()
        except httpx.HTTPError:
            logger.warning("collab.web.serp_failed", query=q)
            return []
        if r.status_code == 202 or "anomaly" in r.text[:5000].lower():
            # DDG answers bot-looking traffic with a 202 challenge page and
            # no results; say so instead of looking like "nothing found".
            logger.warning("collab.web.serp_blocked", query=q, status=r.status_code)
            return []
        soup = BeautifulSoup(r.text, "html.parser")
        results: list[tuple[str, str]] = []
        for row in soup.select("div.result"):
            link = row.select_one("a.result__a")
            if link is None:
                continue
            href = (link.get("href") or "").strip()
            title = link.get_text(strip=True)
            if not href or not title:
                continue
            # DDG sometimes wraps the destination in their redirect — extract.
            href = _unwrap_redirect(href)
            results.append((title, href))
            if len(results) >= limit:
                break
        return results

    async def _fetch_body(self, url: str) -> str | None:
        try:
            r = await self._client.get(url)
            r.raise_for_status()
        except httpx.HTTPError:
            logger.info("collab.web.fetch_failed", url=url)
            return None
        ctype = r.headers.get("content-type", "")
        if "html" not in ctype:
            return None
        soup = BeautifulSoup(r.text, "html.parser")
        for bad in soup(["script", "style", "nav", "header", "footer", "aside"]):
            bad.decompose()
        paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
        body = " ".join(p for p in paragraphs if p)
        return body or None

    async def aclose(self) -> None:
        await self._client.aclose()


def _unwrap_redirect(href: str) -> str:
    """DDG SERPs sometimes use /l/?uddg=<encoded>; unwrap if so."""
    parsed = urlparse(href)
    if parsed.netloc.endswith("duckduckgo.com") and parsed.path == "/l/":
        from urllib.parse import parse_qs, unquote
        qs = parse_qs(parsed.query)
        target = qs.get("uddg") or qs.get("u") or []
        if target:
            return unquote(target[0])
    if href.startswith("//"):
        return f"https:{href}"
    return href
