"""Search backends reuse one HTTP client across queries instead of a new connection per search."""

from __future__ import annotations

import asyncio

import httpx

from k3code.research.tools import DuckDuckGoSearch, SearxngSearch


def _count_clients(monkeypatch) -> list[httpx.AsyncClient]:
    made: list[httpx.AsyncClient] = []
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(lambda req: httpx.Response(200, json={"results": []}, text="x"))
        c = real(*a, **kw)
        made.append(c)
        return c

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return made


def test_searxng_reuses_one_client_across_queries(monkeypatch):
    made = _count_clients(monkeypatch)
    s = SearxngSearch("http://searx.invalid")

    async def go():
        for _ in range(3):
            await s._get({"q": "x", "format": "json"})

    asyncio.run(go())
    assert len(made) == 1


def test_ddg_reuses_one_client_across_queries(monkeypatch):
    made = _count_clients(monkeypatch)
    d = DuckDuckGoSearch()

    async def go():
        for _ in range(3):
            await d.search("x")

    asyncio.run(go())
    assert len(made) == 1


def test_searxng_outage_is_retried_after_the_backoff(monkeypatch):
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(500) if calls["n"] == 1 else httpx.Response(200, json={"results": []})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda *a, **kw: real(*a, **{**kw, "transport": httpx.MockTransport(handler)})
    )
    s = SearxngSearch("http://searx.invalid")

    async def go():
        first = await s.available()
        again = await s.available()  # inside the backoff: no new probe
        s._failed_at -= s.RETRY_AFTER + 1
        later = await s.available()
        return first, again, later

    assert asyncio.run(go()) == (False, False, True)
    assert calls["n"] == 2
