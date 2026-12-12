"""A compaction hands the next turn what a summary would lose: the user's words, the controller's state, the full
folded messages (by reference), and no second compaction of its own output."""

from __future__ import annotations

import json
from pathlib import Path

from k3code import compaction
from k3code.agent.loop import AgentLoop
from k3code.providers.types import ToolCall
from k3code.session_ai import SUMMARY_PREFIX, compact_messages
from learn_helpers import FakeCaller
from test_auto_compaction import Recording, seed


def transcript(tag: str, n: int = 12) -> list[dict]:
    out = [{"role": "system", "content": "system prompt"}]
    for i in range(n):
        out.append({"role": "user", "content": f"{tag} user {i}"})
        out.append({"role": "assistant", "content": f"{tag} answer {i} " + "y" * 200})
    return out


async def test_user_words_are_kept_verbatim_and_never_resummarised():
    caller = FakeCaller("summary one", "summary two")
    first, folded = await compact_messages(caller, transcript("a"), keep=4)
    assert folded
    block = next(m["content"] for m in first if m["content"].startswith(compaction.USER_WORDS_PREFIX))
    assert "a user 1" in block and "a user 5" in block  # verbatim, past the anchor ("a user 0")
    second, folded2 = await compact_messages(caller, [*first, *transcript("b")[1:]], keep=4)
    assert folded2
    block2 = next(m["content"] for m in second if m["content"].startswith(compaction.USER_WORDS_PREFIX))
    assert "a user 1" in block2 and "b user 3" in block2  # the earlier words survive, the new ones are added
    assert compaction.parse_user_words(block2).count("a user 1") == 1
    sent = caller.calls[1][1].content
    assert compaction.USER_WORDS_PREFIX not in sent and compaction.ENTRY_SEPARATOR not in sent


async def test_state_block_follows_the_summary():
    caller = FakeCaller("the summary")
    state = compaction.build_state_block(goal=None, jobs=[], budget={"tokens": 1, "threshold": 2, "window": 3})
    new, _ = await compact_messages(caller, transcript("a"), keep=4, state=state)
    contents = [m["content"] for m in new]
    assert contents[2].startswith(SUMMARY_PREFIX) and compaction.STATE_PREFIX in contents[4]
    assert "goal: none set" in contents[4]


def test_state_block_names_goal_running_jobs_and_budget():
    text = compaction.build_state_block(
        goal={"goal": "ship it", "status": "active", "turns": "3/50 turns", "gates": ["pytest -q"]},
        jobs=[{"job_id": "j1", "command": "npm run watch", "running": True}, {"job_id": "j2", "running": False}],
        budget={"tokens": 5000, "threshold": 90000, "window": 128000},
    )
    assert "goal: ship it (active, 3/50 turns)" in text and "gate: pytest -q" in text
    assert "j1: npm run watch" in text and "j2" not in text and "90000" in text


async def test_the_folded_messages_are_archived_and_the_summary_names_the_file(tmp_path):
    msgs = transcript("a")
    new, folded = await compact_messages(FakeCaller("sum"), msgs, keep=4, archive_dir=tmp_path / "arch")
    summary = next(m["content"] for m in new if m["content"].startswith(SUMMARY_PREFIX))
    path = Path(summary.split("saved in ")[1].split(";")[0])
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    assert len(lines) == folded and lines[1]["content"] == "a user 0"
    assert path.stat().st_mode & 0o777 == 0o600


async def test_nothing_new_to_fold_is_not_compacted_again():
    caller = FakeCaller("sum")
    first, _ = await compact_messages(caller, transcript("a", 8), keep=4)
    again, folded = await compact_messages(caller, first, keep=4)
    assert folded == 0 and again == first and len(caller.calls) == 1


async def test_auto_compaction_waits_for_new_messages_and_carries_state(tmp_path, monkeypatch):
    provider = Recording()
    server, live = await seed(tmp_path, monkeypatch, provider, context={"compact_at_tokens": 100, "keep_messages": 6})
    server.goal_manager(live).set("finish the port")
    assert await server._maybe_compact(live) > 0
    contents = [str(m["content"]) for m in live.stored.messages]
    state = next(c for c in contents if c.startswith(compaction.STATE_PREFIX))
    assert "goal: finish the port" in state and "context budget" in state
    assert any("saved in " in c for c in contents)
    calls = len(provider.sizes)
    assert await server._maybe_compact(live) == 0  # still over the threshold, but nothing new since
    assert len(provider.sizes) == calls
    await server.close()


def test_large_tool_result_is_stored_whole_with_a_reference(tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path))
    big = "line\n" * 30_000
    out = compaction.offload_tool_result("sess1", "call/1", "bash", big)
    assert len(out) < len(big) // 4 and "stored at " in out
    stored = Path(out.rsplit("stored at ", 1)[1].rstrip("]"))
    assert stored.read_text() == big and tmp_path in stored.parents
    assert compaction.offload_tool_result("sess1", "c", "bash", "small") == "small"
    assert compaction.offload_tool_result("sess1", "c", "read", big) == big  # read has its own budget
    assert compaction.offload_tool_result("", "c", "bash", big) == big  # no session, nowhere to put it


def test_the_agent_loop_stores_a_large_result_whole(tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path))
    loop = AgentLoop.__new__(AgentLoop)
    loop.session_id = "sess2"
    big = "x" * 80_000
    out = loop._stored_result(
        ToolCall(id="t1", name="bash", arguments={}), {"stdout": big, "stderr": "", "exit_code": 0}
    )
    assert "stored at " in out and len(out) < 20_000


SECRET = "sk-ant-api03-" + "A1b2C3d4E5f6G7h8I9j0" * 3


async def test_archived_messages_and_stored_results_are_scrubbed(tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path))
    messages = [{"role": "user", "content": f"use the key {SECRET} to log in"}]
    ref = compaction.archive_messages(compaction.archive_dir("s1"), messages)
    archived = Path(ref).read_text()
    assert SECRET not in archived and "use the key" in archived
    assert json.loads(archived)["content"].startswith("use the key ")  # still one valid JSON object per line
    big = f"token {SECRET}\n" + "line\n" * 30_000
    out = compaction.offload_tool_result("s1", "c1", "bash", big)
    stored = Path(out.rsplit("stored at ", 1)[1].rstrip("]")).read_text()
    assert SECRET not in stored and stored.count("line\n") == 30_000
