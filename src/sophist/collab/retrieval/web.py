"""Web search LookupSource — Brave Search API, else DuckDuckGo HTML.

When BRAVE_SEARCH_API_KEY is set (process env or `setx`), searches go to
the Brave Search API and each result's snippets become the passage body;
no page fetch, so it's fast. Free tier: https://brave.com/search/api/.

Without a key it falls back to the DDG scrape below. DDG's html.duckduckgo.com endpoint is the lowest-friction zero-config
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

import asyncio
import html
import ipaddress
import re
from collections.abc import Awaitable, Callable
from urllib.parse import urlparse

import httpx
import structlog
from bs4 import BeautifulSoup

from .base import LookupSource, Passage

logger = structlog.get_logger(__name__)

_SERP = "https://html.duckduckgo.com/html/"
_BRAVE = "https://api.search.brave.com/res/v1/web/search"
BRAVE_KEY_ENV = "BRAVE_SEARCH_API_KEY"
_TAG = re.compile(r"<[^>]+>")
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
# Result pages are fetched with these limits; search results and their
# redirects are attacker-influenced, so none may point at this machine or
# the LAN (see _public_url).
_MAX_BODY_BYTES = 2_000_000
_MAX_REDIRECTS = 5

Resolver = Callable[[str, int], Awaitable[list[str]]]


async def _resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port)
    return [str(info[4][0]) for info in infos]


class WebSource(LookupSource):
    name = "web"

    def __init__(
        self,
        *,
        env: dict[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Resolver = _resolve,
    ) -> None:
        self._env = env
        self._resolve = resolve
        self._client = httpx.AsyncClient(
            timeout=10.0,
            headers={"User-Agent": _UA},
            follow_redirects=True,
            transport=transport,
        )

    def _brave_key(self) -> str:
        if self._env is not None:  # tests inject an explicit env
            return self._env.get(BRAVE_KEY_ENV, "").strip()
        from ..._winenv import getenv_fresh

        return getenv_fresh(BRAVE_KEY_ENV)

    async def query(self, text: str, k: int = 3) -> list[Passage]:
        text = text.strip()
        if not text:
            return []
        key = self._brave_key()
        if key:
            return await self._brave(text, k, key)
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

    async def _brave(self, q: str, k: int, key: str) -> list[Passage]:
        try:
            r = await self._client.get(
                _BRAVE,
                params={"q": q, "count": str(max(k, 3)), "country": "us", "search_lang": "en"},
                headers={"Accept": "application/json", "X-Subscription-Token": key},
            )
            r.raise_for_status()
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            hint = f"check {BRAVE_KEY_ENV}" if code in (401, 403) else "rate limited" if code == 429 else "HTTP error"
            logger.warning("collab.web.brave_failed", query=q, status=code, hint=hint)
            return []
        except httpx.HTTPError:
            logger.warning("collab.web.brave_failed", query=q)
            return []
        results = ((r.json().get("web") or {}).get("results")) or []
        out: list[Passage] = []
        for row in results:
            url = str(row.get("url") or "").strip()
            title = _plain(str(row.get("title") or ""))
            if not url or not title:
                continue
            snippets = [str(row.get("description") or "")] + [str(x) for x in row.get("extra_snippets") or []]
            body = " ".join(_plain(x) for x in snippets if x.strip()) or title
            out.append(Passage(title=title, body=body[:600], url_or_path=url, source=self.name))
            if len(out) >= k:
                break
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

    async def _public_url(self, url: str) -> bool:
        """http(s) and every address the host resolves to is public."""
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            addrs = await self._resolve(parsed.hostname, port)
        except OSError:
            return False
        try:
            return bool(addrs) and all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addrs)
        except ValueError:
            return False

    async def _fetch_body(self, url: str) -> str | None:
        text: str | None = None
        for _ in range(_MAX_REDIRECTS + 1):
            if not await self._public_url(url):
                logger.info("collab.web.fetch_blocked", url=url)
                return None
            try:
                async with self._client.stream("GET", url, follow_redirects=False) as r:
                    if r.is_redirect:
                        url = str(r.url.join(r.headers.get("location", "")))
                        continue
                    r.raise_for_status()
                    if "html" not in r.headers.get("content-type", ""):
                        return None
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in r.aiter_bytes():
                        chunks.append(chunk)
                        size += len(chunk)
                        if size >= _MAX_BODY_BYTES:
                            break
                    text = b"".join(chunks)[:_MAX_BODY_BYTES].decode(r.charset_encoding or "utf-8", errors="replace")
            except httpx.HTTPError:
                logger.info("collab.web.fetch_failed", url=url)
                return None
            break
        if text is None:
            return None
        soup = BeautifulSoup(text, "html.parser")
        for bad in soup(["script", "style", "nav", "header", "footer", "aside"]):
            bad.decompose()
        paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
        body = " ".join(p for p in paragraphs if p)
        return body or None

    async def aclose(self) -> None:
        await self._client.aclose()


def _plain(text: str) -> str:
    """Brave wraps matches in <strong> and escapes entities; flatten both."""
    return " ".join(html.unescape(_TAG.sub("", text)).split())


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
