"""Router.stream closes its walk at once; base_prompt re-reads its file only when it changes."""

from __future__ import annotations

import asyncio
from pathlib import Path

from k3code import prompting
from k3code.router import router as router_mod


def test_router_stream_closes_walk_after_done(monkeypatch):
    closed: list[bool] = []

    class Ev:
        def __init__(self, type_: str) -> None:
            self.type, self.message = type_, None

    async def fake_walk(self, *a, **kw):
        try:
            yield Ev("text")
            yield Ev("done")
            yield Ev("never")
        finally:
            closed.append(True)

    monkeypatch.setattr(router_mod.Router, "_walk", fake_walk)
    r = router_mod.Router.__new__(router_mod.Router)

    async def go():
        async for _ in r.stream([], [], model=None):
            pass
        return list(closed)  # no GC pass in between: the walk must already be closed

    assert asyncio.run(go()) == [True]


def test_base_prompt_rereads_only_on_change(tmp_path: Path, monkeypatch):
    f = tmp_path / "system.md"
    f.write_text("one", encoding="utf-8")
    monkeypatch.setattr(prompting, "_BASE_PATH", f)
    prompting._PROMPT_CACHE.clear()
    reads = []
    real = Path.read_text

    def counting(self, *a, **kw):
        reads.append(self)
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", counting)
    assert prompting.base_prompt() == "one"
    assert prompting.base_prompt() == "one"
    assert len(reads) == 1
    f.write_text("two!", encoding="utf-8")
    assert prompting.base_prompt() == "two!"
    assert len(reads) == 2
