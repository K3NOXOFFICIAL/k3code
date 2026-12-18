"""The opt-in span trace: off by default, one JSON line per span when on, never a broken turn."""

from __future__ import annotations

import json
import tempfile
import threading
from pathlib import Path

import pytest

from k3code import spans
from k3code.agent.loop import AgentLoop
from k3code.providers.types import Message, StreamEvent, ToolCall, Usage
from k3code.router import Router, build_chain


@pytest.fixture(autouse=True)
def _fresh_spans(monkeypatch):
    monkeypatch.delenv(spans.SPAN_ENV, raising=False)
    spans.reset()
    yield
    spans.reset()


class _Provider:
    """One scripted event list per stream() call."""

    def __init__(self, turns: list[list[StreamEvent]]) -> None:
        self.turns = turns
        self.calls = 0
        self.name = "fake"
        self.base_url = "https://fake.test"

    async def stream(self, messages, tools, model, *, max_tokens=8192, temperature=None):
        events = self.turns[self.calls] if self.calls < len(self.turns) else []
        self.calls += 1
        for event in events:
            yield event

    async def aclose(self) -> None:
        pass


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_off_by_default(tmp_path):
    spans.mark("key_enter")
    assert not spans.enabled()
    assert list(tmp_path.iterdir()) == []


def test_marks_are_jsonl_with_fields(tmp_path):
    path = tmp_path / "spans.jsonl"
    spans.configure(str(path))
    spans.mark("key_enter", session="s1", chars=3)
    spans.mark("request_sent", turn=0)
    rows = _rows(path)
    assert [r["span"] for r in rows] == ["key_enter", "request_sent"]
    assert rows[0]["session"] == "s1" and rows[0]["chars"] == 3
    assert rows[0]["mono"] <= rows[1]["mono"]
    assert path.stat().st_mode & 0o077 == 0  # private file


def test_environment_variable_enables_tracing(monkeypatch, tmp_path):
    path = tmp_path / "env.jsonl"
    monkeypatch.setenv(spans.SPAN_ENV, str(path))
    spans.reset()
    assert spans.enabled()
    spans.mark("turn_done")
    assert _rows(path)[0]["span"] == "turn_done"


def test_an_unwritable_path_disables_tracing(tmp_path):
    spans.configure(str(tmp_path / "missing-dir" / "spans.jsonl"))
    spans.mark("first")  # must not raise
    assert not spans.enabled()
    spans.mark("second")  # still no raise


def test_non_json_fields_are_stringified(tmp_path):
    path = tmp_path / "spans.jsonl"
    spans.configure(str(path))
    spans.mark("tool_start", obj=object())
    assert _rows(path)[0]["obj"].startswith("<object object at")


def test_concurrent_marks_lose_nothing(tmp_path):
    path = tmp_path / "threads.jsonl"
    spans.configure(str(path))

    def work(n: int) -> None:
        for i in range(50):
            spans.mark("t", thread=n, i=i)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    rows = _rows(path)  # every line parses: no interleaved or truncated write
    assert len(rows) == 400
    assert {(r["thread"], r["i"]) for r in rows} == {(n, i) for n in range(8) for i in range(50)}


def test_a_symlink_at_the_path_is_refused(tmp_path):
    real = tmp_path / "real.jsonl"
    real.write_text("")
    link = tmp_path / "link.jsonl"
    link.symlink_to(real)
    spans.configure(str(link))
    spans.mark("x")  # O_NOFOLLOW: must not write through the link, must not raise
    assert not spans.enabled()
    assert real.read_text() == ""


@pytest.mark.asyncio
async def test_agent_loop_writes_the_turn_spans(tmp_path):
    path = tmp_path / "loop.jsonl"
    spans.configure(str(path))
    with tempfile.TemporaryDirectory() as d:
        cwd = Path(d)
        call = ToolCall(id="call_1", name="bash", arguments={"command": "echo hi"})
        first = Message(role="assistant", content=None, tool_calls=[call])
        second = Message(role="assistant", content="done", tool_calls=[])
        provider = _Provider(
            [
                [StreamEvent(type="tool_call", tool_call=call), StreamEvent(type="done", message=first, usage=Usage())],
                [StreamEvent(type="text_delta", text="done"), StreamEvent(type="done", message=second, usage=Usage())],
            ]
        )
        router = Router(build_chain([provider], [["fake-model"]]), max_retries=0)
        loop = AgentLoop(router, system_prompt="test", max_turns=5, permission_mode="yolo", cwd=cwd)
        async for _ in loop.run("run echo hi"):
            pass

    names = [row["span"] for row in _rows(path)]
    assert names.count("context_built") == 2
    assert names.index("request_sent") < names.index("first_byte") < names.index("first_token_rendered")
    assert "tool_start" in names and "tool_end" in names
    assert "next_request_sent" in names
    assert all(row["session"] for row in _rows(path))
