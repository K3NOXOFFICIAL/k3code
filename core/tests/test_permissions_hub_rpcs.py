"""The permissions hub's gateway side: recent asks, permissions.snapshot/set/remove and the mcp.* RPCs."""

from __future__ import annotations

from types import SimpleNamespace

from k3code.gateway.asks import AskRing


def test_recent_asks_is_the_ring_newest_first_and_capped():
    from k3code.gateway.server import recent_asks

    ring = AskRing()
    for tool in ("bash", "write", "edit"):
        ring.add(tool, {})
    session = SimpleNamespace(asks=ring)
    assert [r["tool"] for r in recent_asks(session)] == ["edit", "write", "bash"]
    assert [r["tool"] for r in recent_asks(session, limit=2)] == ["edit", "write"]
