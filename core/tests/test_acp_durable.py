"""ACP sessions on disk: a killed ``k3code acp`` loses at most the running step, and its goal goes on."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from k3code.acp_store import AcpStore
from k3code.gateway.sessions import SessionStore, StoredSession
from k3code.goals import JUDGE_SYSTEM_PROMPT
from k3code.providers.base import ProviderError
from k3code.providers.types import Message
from test_acp import Client, _say, _set, _values
from test_acp_goal import CONTINUE, DONE, _ask, _goal, _open, _Provider

KEY, MCP_SECRET = "sk-provider-never-stored", "mcp-secret-never-stored"


def _db() -> Path:
    return Path(os.environ["K3CODE_HOME"]) / "sessions.db"


async def _ask_app(c: Client, sid: str, text: str = "go on") -> Any:
    prompt = [{"type": "text", "text": text}]
    meta = {"k3code/continues": True}
    return await c.request("session/prompt", {"sessionId": sid, "prompt": prompt, "_meta": meta}, timeout=60)


async def _reopen(c: Client, sid: str, tmp_path: Path, method: str = "session/resume") -> Any:
    """The session in a new "process": the store is closed, the server forgets its sessions."""
    await asyncio.to_thread(c.server.store.close)
    c.server.store, c.server.sessions = AcpStore(), {}
    return await c.request(method, {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": []}, timeout=60)


async def _stored_client(tmp_path: Path, monkeypatch, provider: _Provider, *verdicts: Any) -> tuple[Client, str]:
    c, sid, _ = await _open(tmp_path, monkeypatch, provider, *verdicts)
    c.server.store = AcpStore()
    return c, sid


class _Model(BaseHTTPRequestHandler):
    """An OpenAI server: judges "continue" once, and hangs on the request after the tool call until it is released."""

    def do_POST(self) -> None:
        srv: Any = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        msgs = body["messages"]
        delta: dict[str, Any]
        if JUDGE_SYSTEM_PROMPT[:60] in json.dumps(msgs[0]["content"], ensure_ascii=False):
            srv.judged += 1
            delta = {"content": json.dumps({"verdict": "done" if srv.released else "continue", "reason": "checked"})}
        else:
            srv.seen.append(msgs)
            if srv.released:
                delta = {"content": "all finished"}
            elif not srv.judged:
                delta = {"content": "STEP-ONE"}
            elif msgs[-1]["role"] != "tool":
                fn = {"name": "read", "arguments": json.dumps({"path": "note.txt"})}
                delta = {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": fn}]}
            else:
                srv.hanging.set()
                time.sleep(60)
                return
        finish = "tool_calls" if "tool_calls" in delta else "stop"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for choice in ({"delta": {"role": "assistant", **delta}}, {"delta": {}, "finish_reason": finish}):
            chunk = {"id": "x", "object": "chat.completion.chunk", "choices": [{"index": 0, **choice}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, *args: Any) -> None:
        return None


class _Process:
    """A real ``k3code acp``."""

    async def start(self, cwd: Path) -> dict[str, Any]:
        run = "from k3code.cli import cli; cli()"
        self.p = await asyncio.create_subprocess_exec(
            *(sys.executable, "-c", run, "acp"),
            cwd=cwd,
            env={**os.environ, "K3CODE_FAKE_API_KEY": KEY},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=1 << 24,
        )
        self.n = 0
        return await self.ask("initialize", {"protocolVersion": 1})

    def send(self, method: str, params: dict[str, Any]) -> int:
        self.n += 1
        msg = {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}
        self.p.stdin.write(json.dumps(msg).encode() + b"\n")  # type: ignore[union-attr]
        return self.n

    async def ask(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        wanted = self.send(method, params)
        while line := await asyncio.wait_for(self.p.stdout.readline(), 120):  # type: ignore[union-attr]
            msg = json.loads(line)
            if msg.get("id") == wanted and "method" not in msg:
                return msg
        raise AssertionError("k3code acp ended")

    async def kill(self) -> None:
        if self.p.returncode is None:
            self.p.kill()
        await self.p.wait()


async def test_a_goal_goes_on_after_a_sigkill(tmp_path: Path):
    srv: Any = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    srv.daemon_threads, srv.seen, srv.judged = True, [], 0
    srv.released, srv.hanging = False, threading.Event()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _db().parent.mkdir(parents=True, exist_ok=True)
    (_db().parent / "config.yaml").write_text(
        f"providers:\n  - name: fake\n    kind: openai\n    base_url: http://127.0.0.1:{srv.server_port}/v1\n"
        "    api_key_env: K3CODE_FAKE_API_KEY\n    models: {default: m-big}\n"
        "models:\n  m-big: {context_window: 400000}\n"
    )
    (tmp_path / "note.txt").write_text("NOTE-TEXT\n")
    env = [{"name": "TOKEN", "value": MCP_SECRET}]
    servers = [{"name": "off", "command": "/nonexistent-mcp", "args": [], "env": env}]
    proc = _Process()
    try:
        caps = (await proc.start(tmp_path))["result"]["agentCapabilities"]
        assert (caps["loadSession"], caps["sessionCapabilities"]) == (True, {"resume": {}})
        opened = {"cwd": str(tmp_path), "mcpServers": servers}
        sid = (await proc.ask("session/new", opened))["result"]["sessionId"]
        proc.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "/goal write ALPHA"}]})
        assert await asyncio.to_thread(srv.hanging.wait, 120)  # turn 2, after its first step
        await asyncio.sleep(1)  # the save of that step was queued just before the request
        await proc.kill()
        srv.released, before = True, len(srv.seen)
        await proc.start(tmp_path)
        res = await proc.ask("session/resume", {"sessionId": sid, **opened})
        assert "configOptions" in res["result"]
        prompt = [{"type": "text", "text": "APP-CONTINUES"}]
        meta = {"k3code/continues": True}
        res = await proc.ask("session/prompt", {"sessionId": sid, "prompt": prompt, "_meta": meta})
    finally:
        await proc.kill()
        srv.shutdown()
    assert res["result"]["_meta"]["k3code/goal"] == {
        "status": "done",
        "objective": "write ALPHA",
        "reason": "checked",
        "resumable": False,
    }
    sent = json.dumps(srv.seen[before])
    assert [t in sent for t in ("write ALPHA", "STEP-ONE", "NOTE-TEXT", "APP-CONTINUES")] == [True] * 4
    raw = b"".join(f.read_bytes() for f in _db().parent.glob("sessions.db*"))
    assert b"STEP-ONE" in raw and KEY.encode() not in raw and MCP_SECRET.encode() not in raw


async def test_load_replays_and_resume_does_not(tmp_path: Path, monkeypatch):
    c, sid = await _stored_client(tmp_path, monkeypatch, _Provider("the answer"))
    await _say(c, sid, "a question?")
    await _say(c, sid, "/rename Mine")
    kinds = ("user_message_chunk", "agent_message_chunk")
    for method, shown in (("session/load", ["a question?", "the answer"]), ("session/resume", [])):
        seen = len(c.updates())
        assert "configOptions" in (await _reopen(c, sid, tmp_path, method))["result"]
        new = [u for u in c.updates()[seen:] if u["sessionUpdate"] in kinds]
        assert [u["content"]["text"] for u in new] == shown
        assert c.server.sessions[sid].title == "Mine" and len(c.server.sessions[sid].history) == 2


async def test_only_an_acp_session_can_be_opened_and_no_listing_has_it(tmp_path: Path, monkeypatch):
    c, sid = await _stored_client(tmp_path, monkeypatch, _Provider("one", None), CONTINUE)
    asyncio.ensure_future(_ask(c, sid, "/goal write it"))
    await asyncio.wait_for(_waiting(c, sid), 60)
    store = SessionStore(_db())
    store.insert(
        StoredSession("tui1", messages=[{"role": "user", "content": "x"}], meta={"goal": {"status": "active"}})
    )
    for unknown in ("acp-000000000000", "tui1"):
        for method in ("session/load", "session/resume"):
            res = await c.request(method, {"sessionId": unknown, "cwd": str(tmp_path), "mcpServers": []})
            assert res["error"]["code"] == -32002
    assert store.get(sid).meta["origin"] == "acp"
    assert [s.session_id for s in store.with_goal_status("active")] == ["tui1"]  # the daemon does not run it
    assert store.most_recent().session_id == "tui1"
    assert [s.session_id for s in store.list(include_automation=False)] == ["tui1"]
    c.notify("session/cancel", {"sessionId": sid})
    await asyncio.wait([c.server.sessions[sid].task], timeout=30)
    assert store.sweep_acp(max_age=-60) == 1 and store.get(sid) is None and store.get("tui1") is not None


async def _waiting(c: Client, sid: str) -> None:
    while (c.server.sessions[sid].meta.get("goal") or {}).get("turns_used") != 1 or not _db().exists():
        await asyncio.sleep(0.02)
    await c.server.store.saved(c.server.sessions[sid])


async def test_the_options_the_client_set_come_back_and_no_others(tmp_path: Path, monkeypatch):
    c, sid = await _stored_client(tmp_path, monkeypatch, _Provider("one", "two"))
    await _say(c, sid, "hello?")
    launch = c.server._settings

    def _launched(mode: str) -> Any:
        made = launch()
        made.mode = type(made.mode)(mode)
        return made

    c.server.sessions[sid].settings = _launched("auto")  # a permissive launch, not the client's choice
    await _say(c, sid, "again?")
    c.server._settings = launch
    assert _values(await _reopen(c, sid, tmp_path))["mode"] == "default"
    await _set(c, sid, "mode", "auto")
    await _set(c, sid, "model", "cheap")
    values = _values(await _reopen(c, sid, tmp_path))
    assert (values["mode"], values["model"]) == ("auto", "cheap")


async def test_a_failed_write_does_not_fail_the_turn(tmp_path: Path, monkeypatch):
    c, sid = await _stored_client(tmp_path, monkeypatch, _Provider("fine"))
    monkeypatch.setattr(AcpStore, "_open", lambda self: (_ for _ in ()).throw(OSError("disk full")))
    assert await _say(c, sid, "hello?") == "fine"


async def test_goal_resume_works_on_an_active_goal_and_the_apps_words_are_not_typed(tmp_path: Path, monkeypatch):
    failure = ProviderError(message="nope", status_code=401, headers={}, body={})
    c, sid = await _stored_client(tmp_path, monkeypatch, _Provider("one", failure), CONTINUE)
    res = await _ask(c, sid, "/goal write it")
    goal = res["error"]["data"]["goal"]
    assert (goal["status"], goal["resumable"], goal["objective"]) == ("active", True, "write it")
    await _reopen(c, sid, tmp_path)
    assert _goal(c, sid)["status"] == "active"
    typed: list[str] = []

    async def runner(server: Any, session: Any, text: str) -> str:
        typed.append(session.typed)
        return "max_turn_requests"

    c.server._runner = runner
    for left in (True, True, False):  # the third stop for the same reason waits for the user
        goal = (await _ask_app(c, sid, "/goal resume"))["result"]["_meta"]["k3code/goal"]
        assert (goal["status"], goal["resumable"]) == ("paused", left)
    assert typed == ["write it"] * 3
    await _ask_app(c, sid, "/goal something else")
    assert _goal(c, sid)["goal"] == "write it"  # the app cannot set a goal in the user's name
    await _ask_app(c, sid, "plain")
    assert typed[-1] == ""


@pytest.mark.parametrize(
    ("reason", "resumable"),
    [
        ("judge model unreachable 5 turns in a row", True),
        ("judge returned unparseable output 20 turns in a row", True),
        ("the turn could not be judged (OSError)", True),
        ("user-paused", False),
        ("interrupted", False),
        ("turn budget exhausted (2/2)", False),
        ("plan not approved", False),
        ("needs your input: cannot be done", False),
        ("check exhausted 20 retries: $ make", False),
    ],
)
async def test_which_pauses_the_client_may_resume(tmp_path: Path, monkeypatch, reason: str, resumable: bool):
    from k3code.acp_goal import goal_info, goal_manager

    c, sid, _ = await _open(tmp_path, monkeypatch, _Provider())
    mgr = goal_manager(c.server.sessions[sid])
    mgr.set("write it")
    mgr.pause(reason)
    want = {"status": "paused", "objective": "write it", "reason": reason, "resumable": resumable}
    assert goal_info(c.server.sessions[sid], None) == want


async def test_the_goal_in_the_answers_of_budget_pause_done_and_clear(tmp_path: Path, monkeypatch):
    c, sid, _ = await _open(tmp_path, monkeypatch, _Provider("one", "two", "three"), CONTINUE, DONE)

    async def told(text: str) -> tuple[Any, ...]:
        meta = (await _ask(c, sid, text))["result"].get("_meta")
        return (meta["k3code/goal"]["status"], meta["k3code/goal"]["resumable"]) if meta else ()

    assert await told("/goal write it --turns 1") == ("paused", False)
    assert await told("/goal resume") == ("done", False)
    assert await told("thanks?") == ()  # it was done before
    assert await told("/goal clear") == ("cleared", False)


@pytest.mark.parametrize(
    ("mode", "text", "judged"),
    [("auto", "fix it", 2), ("default", "fix it", 0), ("auto", "what is it?", 0), ("auto", "/unknown fix it", 0)],
)
async def test_an_implicit_goal(tmp_path: Path, monkeypatch, mode: str, text: str, judged: int):
    c, sid, calls = await _open(tmp_path, monkeypatch, _Provider("one", "two"), CONTINUE, DONE)
    await _set(c, sid, "mode", mode)
    res = (await _ask(c, sid, text))["result"]
    assert len(calls) == judged and "goal" not in c.server.sessions[sid].meta
    if judged:
        assert res["_meta"]["k3code/goal"] == {
            "status": "done",
            "objective": "fix it",
            "reason": "all of it is there",
            "resumable": False,
        }
        said = "".join(u["content"]["text"] for u in c.updates() if u["sessionUpdate"] == "agent_message_chunk")
        assert "Goal: done" not in said and c.server.sessions[sid].typed == "fix it"


async def test_the_app_continues_an_implicit_goal_and_starts_none(tmp_path: Path, monkeypatch):
    failure = ProviderError(message="nope", status_code=401, headers={}, body={})
    c, sid = await _stored_client(tmp_path, monkeypatch, _Provider(failure), DONE)
    await _set(c, sid, "mode", "auto")
    await _ask(c, sid, "fix it")
    await _reopen(c, sid, tmp_path)

    async def runner(server: Any, session: Any, text: str) -> str:
        session.history = [Message(role="user", content=text), Message(role="assistant", content="fixed")]
        return "end_turn"

    c.server._runner = runner
    goal = (await _ask_app(c, sid))["result"]["_meta"]["k3code/goal"]
    assert (goal["status"], goal["objective"]) == ("done", "fix it")
    assert "_meta" not in (await _ask_app(c, sid, "do more"))["result"]


async def test_loops_are_run_by_the_client(tmp_path: Path, monkeypatch):
    c, sid, _ = await _open(tmp_path, monkeypatch, _Provider())
    assert "The client app runs loops" in await _say(c, sid, "/loop 5m go")
