"""Web (Brave / DDG) and Wikipedia lookup sources, against httpx.MockTransport."""

from __future__ import annotations

import httpx
import pytest

from sophist.collab.retrieval.web import WebSource
from sophist.collab.retrieval.wikipedia import WikipediaSource

_BRAVE_REPLY = {
    "web": {
        "results": [
            {
                "title": "Operator <strong>pattern</strong> | Kubernetes",
                "url": "https://kubernetes.io/docs/concepts/extend-kubernetes/operator/",
                "description": "Operators are software extensions &amp; controllers.",
                "extra_snippets": ["They manage applications and their components."],
            },
            {"title": "", "url": "https://skipped.example"},
            {"title": "Second", "url": "https://second.example", "description": ""},
        ]
    }
}


@pytest.mark.asyncio
async def test_brave_used_when_key_set() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_BRAVE_REPLY)

    src = WebSource(env={"BRAVE_SEARCH_API_KEY": "k"}, transport=httpx.MockTransport(handler))
    out = await src.query("kubernetes operator pattern", k=2)

    assert len(seen) == 1
    assert seen[0].url.host == "api.search.brave.com"
    assert seen[0].headers["X-Subscription-Token"] == "k"
    assert [p.title for p in out] == ["Operator pattern | Kubernetes", "Second"]
    assert out[0].body == "Operators are software extensions & controllers. They manage applications and their components."
    assert out[1].body == "Second"  # no snippets: title stands in
    assert all(p.source == "web" for p in out)


@pytest.mark.asyncio
async def test_brave_bad_key_fails_soft() -> None:
    src = WebSource(
        env={"BRAVE_SEARCH_API_KEY": "bad"},
        transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"error": "nope"})),
    )
    assert await src.query("anything") == []


@pytest.mark.asyncio
async def test_no_key_uses_ddg_and_detects_block() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(202, text="<html>anomaly detected</html>")

    src = WebSource(env={}, transport=httpx.MockTransport(handler))
    assert await src.query("anything") == []
    assert hosts == ["html.duckduckgo.com"]


@pytest.mark.asyncio
async def test_wikipedia_falls_back_to_fulltext() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if params.get("action") == "opensearch":
            return httpx.Response(200, json=["kubernetes operator pattern", [], [], []])
        if params.get("list") == "search":
            return httpx.Response(200, json={"query": {"search": [{"title": "Kubernetes"}]}})
        assert request.url.path.endswith("/page/summary/Kubernetes")
        return httpx.Response(200, json={"title": "Kubernetes", "extract": "An orchestration system."})

    src = WikipediaSource()
    src._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    out = await src.query("kubernetes operator pattern", k=1)
    assert [p.title for p in out] == ["Kubernetes"]
    assert out[0].body == "An orchestration system."
