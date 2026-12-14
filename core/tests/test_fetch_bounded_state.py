"""WebFetcher's per-host maps stay bounded over a crawl across many hosts."""

from __future__ import annotations

import asyncio

from k3code.research import fetch
from k3code.research.fetch import WebFetcher


def test_buckets_and_robots_stay_bounded(monkeypatch):
    monkeypatch.setattr(fetch, "MAX_TRACKED_HOSTS", 64)
    f = WebFetcher(per_host_rate=1000.0, burst=5.0)

    async def go():
        for i in range(400):
            await f._throttle(f"host{i}.example")
            f._robots[f"https://host{i}.example"] = (float(i), None, False)  # as _robots_refusal stores it

    asyncio.run(go())
    assert len(f._buckets) <= 64
    assert len(f._robots) <= 400  # robots are pruned by the same pass the next throttle runs
    asyncio.run(f._throttle("last.example"))
    assert len(f._robots) <= 64
    assert "last.example" in f._buckets
