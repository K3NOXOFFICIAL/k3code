"""Titles and /compact run on the `title` / `compaction` task kinds through ModelCaller."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from k3code.session_ai import TITLE_SYSTEM, clean_title, make_title, split_for_compaction
from m1cmd_helpers import cmd, frames_of, make_server, new_session, rpc, submit_and_wait


def kinds(server):
    return server.usage._db.execute("SELECT task_kind, tier FROM events WHERE kind='call'").fetchall()


def test_clean_title_and_split():
    assert clean_title('"Fix the login bug."\nextra') == "FIX THE LOGIN BUG"
    msgs = [
        {"role": "user"},
        {"role": "assistant"},
        {"role": "user"},
        {"role": "assistant", "tool_calls": []},
        {"role": "tool"},
        {"role": "assistant"},
    ]
    assert split_for_compaction(msgs, keep=2) == 2  # never cuts between a tool call and its result


async def test_auto_title_uses_title_kind_when_enabled(tmp_path, monkeypatch):
    server, provider = make_server(
        tmp_path,
        monkeypatch,
        replies=["done", '"Refactor the parser."'],
        autonomy={"auto_title": True, "advisor_on_goal": False},
    )
    sid = await new_session(server, tmp_path)
    await submit_and_wait(server, "please refactor the parser")
    await asyncio.gather(*list(server._side_tasks))
    assert server.store.get(sid).title == "REFACTOR THE PARSER"
    assert ("title", "cheap") in kinds(server)
    assert any(f.get("params", {}).get("type") == "session.title" for f in frames_of(server))
    await server.close()


def test_title_prompt_asks_for_the_project_type_format():
    assert "PROJECT - TYPE: WHAT CHANGED" in TITLE_SYSTEM and "K3BOT - FEAT: WORKSPACE" in TITLE_SYSTEM
    assert "ALL CAPS" in TITLE_SYSTEM and "Do not do the task" in TITLE_SYSTEM


async def test_lower_case_model_title_comes_out_upper_case():
    seen = []

    class Caller:
        async def complete(self, kind, messages, **kw):
            seen.append(messages[0].content)
            return SimpleNamespace(text="k3bot - feat: workspace\n")

    assert await make_title(Caller(), "add a workspace", project="k3bot") == "K3BOT - FEAT: WORKSPACE"
    assert "`k3bot`" in seen[0]


async def test_auto_title_is_on_by_default(tmp_path, monkeypatch):
    server, provider = make_server(tmp_path, monkeypatch, replies=["done", "k3bot - fix: login"])
    del server.config.autonomy["auto_title"]  # the helper turns it off; this is about the default
    sid = await new_session(server, tmp_path)
    await submit_and_wait(server, "fix the login")
    await asyncio.gather(*list(server._side_tasks))
    assert server.store.get(sid).title == "K3BOT - FIX: LOGIN"
    await server.close()


async def test_typed_title_is_never_upper_cased(tmp_path, monkeypatch):
    server, provider = make_server(tmp_path, monkeypatch)
    sid = await new_session(server, tmp_path)
    await rpc(server, "session.title", {"session_id": sid, "title": "my own Title"})
    assert server.store.get(sid).title == "my own Title"
    await server.close()


async def test_compact_summarizes_old_messages_via_compaction_kind(tmp_path, monkeypatch):
    server, provider = make_server(tmp_path, monkeypatch, replies=["SUMMARY: did a and b"])
    sid = await new_session(server, tmp_path)
    live = server.sessions.get(sid)
    live.messages = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"message {i}"} for i in range(12)]
    res = await cmd(server, "/compact", sid)
    assert "Compacted" in res["message"]
    msgs = server.sessions.get(sid).messages
    assert msgs[0]["content"] == "message 0"  # the task statement is kept verbatim ahead of the summary
    assert msgs[1]["content"].startswith("[summary of earlier conversation]\nSUMMARY: did a and b")
    assert msgs[-1]["content"] == "message 11" and len(msgs) < 12
    assert ("compaction", "cheap") in kinds(server)
    await server.close()


async def test_compact_small_transcript_is_a_noop(tmp_path, monkeypatch):
    server, provider = make_server(tmp_path, monkeypatch)
    sid = await new_session(server, tmp_path)
    server.sessions.get(sid).messages = [{"role": "user", "content": "hi"}]
    assert "Nothing to compact" in (await cmd(server, "/compact", sid))["message"]
    assert provider.n == 0
    await server.close()


def _long_transcript(task: str, filler: int = 30) -> list[dict]:
    msgs = [{"role": "system", "content": "system prompt"}, {"role": "user", "content": task}]
    for i in range(filler):
        msgs.append({"role": "assistant", "content": f"step {i} " + "x" * 3000})
        msgs.append({"role": "user", "content": f"continue {i} " + "y" * 3000})
    return msgs


async def test_compaction_keeps_the_task_statement_and_the_head_and_tail(tmp_path):
    from k3code.session_ai import SUMMARY_PREFIX, compact_messages, split_for_compaction
    from learn_helpers import FakeCaller

    task = "TASK: migrate the parser to v2 and keep every test green"
    msgs = _long_transcript(task)
    caller = FakeCaller("the parser is half migrated")
    new, folded = await compact_messages(caller, msgs, keep=6)
    assert folded > 0 and any(m["content"] == task for m in new)  # verbatim, ahead of the summary
    assert any(str(m["content"]).startswith(SUMMARY_PREFIX) for m in new)
    sent = caller.calls[0][1].content
    last_folded = msgs[split_for_compaction(msgs, 6) - 1]["content"]
    assert task in sent and last_folded[:12] in sent  # the head (the task) and the tail reach the summary model
    assert "middle of the conversation omitted" in sent and len(sent) < 70_000
    # a second compaction still keeps the task statement (the anchor is found past earlier summaries)
    again, _ = await compact_messages(caller, new + _long_transcript("later", filler=20)[2:], keep=6)
    assert any(m["content"] == task for m in again)


def test_unknown_escalate_key_is_warned_about(tmp_path, monkeypatch, caplog):
    import logging

    from k3code.config import load_config
    from k3code.paths import user_config_path

    text = "autonomy:\n  escalate:\n    judge_not_done: 2\n    tool_errors: 4\n"
    user_config_path().write_text(text, encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="k3code.config"):
        cfg = load_config(project_dir=tmp_path)
    assert "autonomy.escalate.judge_not_done is not used" in caplog.text
    assert "autonomy.escalate.tool_errors" not in caplog.text and cfg.autonomy["escalate"]["tool_errors"] == 4


async def test_rename_command_and_session_title_rename_the_live_record(tmp_path, monkeypatch):
    """A running session keeps its own record: renaming a fresh copy from the store left the agent view on the first
    prompt, and the next turn's save wrote the old title back."""
    server, _ = make_server(tmp_path, monkeypatch, ["one", "two"])
    sid = await new_session(server, tmp_path)
    await submit_and_wait(server, "first prompt")
    live_record = server.live[sid].stored

    await cmd(server, "/rename via slash", sid)
    assert live_record.title == "via slash"
    assert server.store.get(sid).title == "via slash"
    await submit_and_wait(server, "second prompt")  # the turn's save must not bring the old title back
    assert server.store.get(sid).title == "via slash"

    await rpc(server, "session.title", {"session_id": sid, "title": "via rpc"})
    assert live_record.title == "via rpc"
    await submit_and_wait(server, "third prompt")
    assert server.store.get(sid).title == "via rpc"


def test_split_for_compaction_with_keep_zero_does_not_index_past_the_end():
    # context.keep_messages is user config with no lower bound: 0 used to raise IndexError, and the automatic
    # compaction swallowed it every turn, so the session was never compacted
    msgs = [
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "c"},
        {"role": "assistant", "content": "d"},
    ]
    assert split_for_compaction(msgs, keep=0) == 2
    assert split_for_compaction(msgs, keep=-3) == 2
    assert split_for_compaction([], keep=0) == 0


async def test_close_cancels_a_title_still_in_flight(tmp_path, monkeypatch):
    started = asyncio.Event()

    async def hang(*a, **k):
        started.set()
        await asyncio.Event().wait()

    server, _ = make_server(
        tmp_path, monkeypatch, replies=["done"], autonomy={"auto_title": True, "advisor_on_goal": False}
    )
    monkeypatch.setattr("k3code.gateway.server.make_title", hang)
    await new_session(server, tmp_path)
    await submit_and_wait(server, "please refactor the parser")
    await asyncio.wait_for(started.wait(), 5)
    task = next(iter(server._side_tasks))
    await server.close()
    assert task.cancelled()
    assert not server._side_tasks


async def test_close_lets_a_side_task_clean_up_before_the_store_closes(tmp_path, monkeypatch):
    server, _ = make_server(tmp_path, monkeypatch, replies=["done"])
    order: list[str] = []

    async def side():
        try:
            await asyncio.sleep(60)
        finally:
            await asyncio.sleep(0)
            order.append("side")

    task = asyncio.create_task(side())
    server._side_tasks.add(task)
    task.add_done_callback(server._side_tasks.discard)
    await asyncio.sleep(0)
    real = server.store.close
    monkeypatch.setattr(server.store, "close", lambda: (order.append("store"), real())[1])
    await server.close()
    assert order == ["side", "store"]


async def test_close_does_not_hang_on_a_side_task_that_ignores_cancellation(tmp_path, monkeypatch, caplog):
    server, _ = make_server(tmp_path, monkeypatch, replies=["done"])
    server.CLOSE_SIDE_WAIT_S = 0.05

    async def stubborn():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(60)

    task = asyncio.create_task(stubborn())
    server._side_tasks.add(task)
    await asyncio.sleep(0)
    with caplog.at_level("WARNING", logger="k3code.gateway"):
        await asyncio.wait_for(server.close(), 5)
    assert "ignored the cancellation" in caplog.text
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_no_title_is_started_while_stopping(tmp_path, monkeypatch):
    server, _ = make_server(
        tmp_path, monkeypatch, replies=["done"], autonomy={"auto_title": True, "advisor_on_goal": False}
    )
    await new_session(server, tmp_path)
    server.stopping = True
    await submit_and_wait(server, "hello")
    assert not server._side_tasks
    await server.close()
