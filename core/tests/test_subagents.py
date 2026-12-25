"""task / task_result tools, depth limit, worktree isolation, agent types (scripted fake provider)."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess

import pytest

from k3code.config import ProviderEntry
from k3code.permissions import PermissionMode
from k3code.reliability import sandbox
from k3code.subagents import DepthLimit
from k3code.subagents.types import load_agent_types, parse_agent_md
from k3code.tools import tool_bash
from m1cmd_helpers import git_repo
from test_autonomy_gateway import call, events, make, models_called, run_turn, start

NO_GATE = {"autonomy": {"plan_first": False, "proposals": False}}


def task_call(prompt: str, *, match: str = "PARENT", when: str = "first", **args) -> dict:
    return {
        "type": "tool_call",
        "match": match,
        "when": when,
        "name": "task",
        "arguments": {"description": "child job", "prompt": prompt, **args},
    }


def final(text: str, match: str = "PARENT") -> dict:
    return {"type": "text", "match": match, "when": "after_tool", "text": text}


def last_tool_result(server) -> str:
    return next(m["content"] for m in reversed(server.session.stored.messages) if m["role"] == "tool")


async def test_task_sync_returns_child_answer_and_emits_events(tmp_path, monkeypatch):
    steps = [
        task_call("CHILD-A find the answer"),
        final("parent done"),
        {"type": "text", "match": "[agent:worker]", "text": "the answer is 42"},
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await start(server, tmp_path)
    await run_turn(server, "PARENT: delegate it")
    assert last_tool_result(server) == "the answer is 42"
    assert server.session.stored.messages[-1]["content"] == "parent done"
    kinds = [e for e in ("subagent.spawn_requested", "subagent.start", "subagent.complete") if events(server, e)]
    assert kinds == ["subagent.spawn_requested", "subagent.start", "subagent.complete"]
    done = events(server, "subagent.complete")[0]
    assert done["status"] == "completed" and done["summary"] == "the answer is 42" and done["depth"] == 0
    assert done["goal"] == "child job" and done["parent_id"] is None
    (h,) = server.subagents.for_session(server.session.session_id)
    assert h.tier == "main" and h.agent_type == "worker"


async def test_a_child_runs_on_its_parents_model_key_when_another_session_switches_the_router(tmp_path, monkeypatch):
    """The child resolved the daemon-wide router after awaiting the parent's approval callback; a session starting a
    turn on another model key in that window sent the child to the other session's main model (#130)."""
    steps = [
        task_call("CHILD-A find the answer"),
        final("parent done"),
        {"type": "text", "match": "[agent:worker]", "text": "the answer is 42"},
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    server.config.providers[0].models["alt"] = "m-alt"
    await start(server, tmp_path)
    real_approval = server._approval_callback_for

    async def other_turn_starts(session):
        server._ensure_router("alt")  # another session's turn begins while this one awaits
        return await real_approval(session)

    monkeypatch.setattr(server, "_approval_callback_for", other_turn_starts)
    await run_turn(server, "PARENT: delegate it")
    assert last_tool_result(server) == "the answer is 42"
    assert "m-alt" not in models_called(server), models_called(server)


async def test_subagent_list_reports_a_wall_clock_start(tmp_path, monkeypatch):
    """started_at was time.monotonic() (seconds since boot); the TUI read it as a Unix time and showed every
    sub-agent as running for ~56 years."""
    import time

    steps = [
        task_call("CHILD-A find the answer"),
        final("parent done"),
        {"type": "text", "match": "[agent:worker]", "text": "the answer is 42"},
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await start(server, tmp_path)
    before = time.time()
    await run_turn(server, "PARENT: delegate it")
    res = await call(server, "subagent.list", {"session_id": server.session.session_id})
    (row,) = res["subagents"]
    assert before - 1 <= row["started_at"] <= time.time() + 1
    assert row["status"] == "completed"


async def test_task_child_uses_agent_type_tier_and_readonly_tools(tmp_path, monkeypatch):
    steps = [
        task_call("CHILD-E look around", agent_type="explorer"),
        final("ok"),
        {"type": "text", "match": "[agent:explorer]", "text": "explored"},
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await start(server, tmp_path)
    await run_turn(server, "PARENT: explore")
    child = next(c for p in server.providers for c in p.log if "[agent:explorer]" in c["text"])
    assert child["model"] == "m-cheap"  # explorer's tier
    assert set(child["tools"]) == {"read", "grep", "glob"}


async def test_task_unknown_agent_type_is_a_tool_error(tmp_path, monkeypatch):
    steps = [task_call("x", agent_type="nope"), final("ok")]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await start(server, tmp_path)
    await run_turn(server, "PARENT")
    assert "invalid arguments for task: 'agent_type' must be one of" in last_tool_result(server)


async def test_task_empty_agent_type_means_worker(tmp_path, monkeypatch):
    steps = [
        task_call("CHILD-W work", agent_type=""),
        final("ok"),
        {"type": "text", "match": "[agent:worker]", "text": "worked"},
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await start(server, tmp_path)
    await run_turn(server, "PARENT")
    assert "worked" in last_tool_result(server)


async def test_task_background_handle_and_task_result(tmp_path, monkeypatch):
    steps = [
        task_call("CHILD-B work", background=True),
        {
            "type": "tool_call",
            "match": "PARENT",
            "when": "after_tool",
            "id": "c2",
            "name": "task_result",
            "arguments": {"id": "PLACEHOLDER", "wait": True},
        },
        {"type": "text", "match": "[agent:worker]", "text": "bg result"},
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await start(server, tmp_path)
    await call(server, "prompt.submit", {"text": "PARENT: go"})
    sess = server.session
    # the second scripted call needs the real id: run the first turn, then poll manually
    await sess.turn_task
    (h,) = server.subagents.for_session(sess.session_id)
    assert "Started sub-agent" in next(m["content"] for m in sess.stored.messages if m["role"] == "tool")
    await server.subagents.wait(h)
    assert h.status == "completed" and h.result == "bg result"


async def test_depth_limit_two(tmp_path, monkeypatch):
    steps = [
        task_call("CHILD-L1 spawn one more"),
        final("p done"),
        {
            "type": "tool_call",
            "match": "CHILD-L1",
            "when": "first",
            "name": "task",
            "arguments": {"description": "grandchild", "prompt": "CHILD-L2 leaf"},
        },
        {"type": "text", "match": "CHILD-L1", "when": "after_tool", "text": "l1 done"},
        {"type": "text", "match": "CHILD-L2", "text": "leaf done"},
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await start(server, tmp_path)
    await run_turn(server, "PARENT")
    calls = [c for p in server.providers for c in p.log]
    l1 = next(c for c in calls if "CHILD-L1" in c["text"] and "CHILD-L2" not in c["text"])
    l2 = next(c for c in calls if "CHILD-L2" in c["text"])
    assert "task" in l1["tools"] and "task" not in l2["tools"]  # depth 2 cannot delegate further
    depths = {h.description: h.depth for h in server.subagents.handles.values()}
    assert sorted(depths.values()) == [1, 2]
    grand = next(h for h in server.subagents.handles.values() if h.depth == 2)
    assert grand.parent_child_id is not None
    sess = server.session
    with pytest.raises(DepthLimit):
        server.subagents.spawn(sess, description="x", prompt="x", depth=3)


async def test_worktree_isolation_merges_diff_back(tmp_path, monkeypatch):
    repo = git_repo(tmp_path / "repo")
    steps = [
        task_call("CHILD-W write a file", isolation="worktree"),
        final("parent done"),
        {
            "type": "tool_call",
            "match": "CHILD-W",
            "when": "first",
            "name": "write",
            "arguments": {"path": "new.txt", "content": "hello\n"},
        },
        {"type": "text", "match": "CHILD-W", "when": "after_tool", "text": "wrote it"},
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await call(server, "session.create", {"cwd": str(repo)})
    await run_turn(server, "PARENT")
    out = last_tool_result(server)
    assert "merged into your checkout" in out and "new.txt" in out
    assert (repo / "new.txt").read_text() == "hello\n"
    (h,) = server.subagents.handles.values()
    assert "+hello" in h.diff and h.merge == "merged"
    branches = subprocess.run(["git", "branch"], cwd=repo, capture_output=True, text=True).stdout
    assert "k3/" not in branches  # merged branch is gone
    assert not (repo / ".k3code" / "worktrees" / h.id).exists()
    status = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout
    assert ".k3code" not in status  # worktrees never dirty the parent repo


async def test_worktree_conflict_leaves_branch(tmp_path, monkeypatch):
    repo = git_repo(tmp_path / "repo")
    (repo / "clash.txt").write_text("parent version\n")  # untracked in the parent: the child's merge cannot land
    steps = [
        task_call("CHILD-C write", isolation="worktree"),
        final("parent done"),
        {
            "type": "tool_call",
            "match": "CHILD-C",
            "when": "first",
            "name": "write",
            "arguments": {"path": "clash.txt", "content": "child version\n"},
        },
        {"type": "text", "match": "CHILD-C", "when": "after_tool", "text": "wrote"},
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await call(server, "session.create", {"cwd": str(repo)})
    await run_turn(server, "PARENT")
    (h,) = server.subagents.handles.values()
    assert h.merge == "conflict" and h.branch.startswith("k3/")
    assert "MERGE CONFLICT" in last_tool_result(server) and h.branch in last_tool_result(server)
    branches = subprocess.run(["git", "branch"], cwd=repo, capture_output=True, text=True).stdout
    assert h.branch in branches
    assert (repo / "clash.txt").read_text() == "parent version\n"  # parent tree untouched


async def test_worktree_outside_git_repo_shares_cwd(tmp_path, monkeypatch):
    steps = [
        task_call("CHILD-N hi", isolation="worktree"),
        final("ok"),
        {"type": "text", "match": "CHILD-N", "text": "no repo"},
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await start(server, tmp_path)
    await run_turn(server, "PARENT")
    assert last_tool_result(server) == "no repo"


@pytest.mark.skipif(not (shutil.which("bwrap") and sandbox.usable()), reason="bwrap unavailable here")
async def test_child_of_a_foreground_default_mode_parent_runs_bash_sandboxed(tmp_path, monkeypatch):
    from k3code.subagents import runner

    built = []
    real_build = runner.SubagentManager.build_loop

    def spy(self, *args, **kwargs):  # a finished child drops its loop (its history): keep a reference to check it
        loop = real_build(self, *args, **kwargs)
        built.append(loop)
        return loop

    monkeypatch.setattr(runner.SubagentManager, "build_loop", spy)
    steps = [task_call("CHILD-S run a shell command"), final("ok"), {"type": "text", "match": "CHILD-S", "text": "s"}]
    server = make(tmp_path, monkeypatch, steps, mode="default", **NO_GATE)
    (tmp_path / "proj").mkdir()  # the k3code home lives under tmp_path: a project must not contain it
    await start(server, tmp_path / "proj")
    await run_turn(server, "PARENT: delegate it")
    assert not server.session.background and server.session.perms.mode == PermissionMode.DEFAULT
    assert server.session.loop._sandbox_argv() is None  # the parent's own foreground bash is unchanged
    assert len(server.subagents.handles) == 1
    (child,) = built
    assert child.unattended  # a sub-agent never has a human watching it
    assert child._sandbox_argv()[0] == sandbox.bwrap_path()


async def test_children_get_own_reliability_and_do_not_share_parents(tmp_path, monkeypatch):
    steps = [task_call("CHILD-R go"), final("ok"), {"type": "text", "match": "CHILD-R", "text": "r"}]
    from k3code.subagents import runner

    built = []
    real = runner.child_reliability
    monkeypatch.setattr(runner, "child_reliability", lambda *a: built.append(real(*a)) or built[-1])
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await start(server, tmp_path)
    await run_turn(server, "PARENT")
    (h,) = server.subagents.handles.values()
    (rel,) = built
    assert rel is not server.session.reliability
    assert rel.netwatch is None  # no probe per child
    assert models_called(server)  # sanity
    assert h.done and h.loop is None and h.task is None  # a finished child keeps no loop (history) or task


async def test_finished_handles_are_evicted_beyond_the_cap(monkeypatch):
    """self.handles was never pruned: every child of the daemon's life stayed, with its loop and history."""
    from k3code.subagents import runner

    monkeypatch.setattr(runner, "KEEP_FINISHED_HANDLES", 2)
    mgr = runner.SubagentManager(server=None)
    for i in range(5):
        h = runner.Handle(
            id=f"h{i}",
            description="",
            agent_type="worker",
            tier="main",
            depth=1,
            parent_sid="s",
            status="completed" if i != 1 else "running",
            finished_at=float(i),
        )
        mgr.handles[h.id] = h
    mgr._prune()
    assert sorted(mgr.handles) == ["h1", "h3", "h4"]  # running ones stay; the newest finished are kept


def test_agent_type_files_and_override(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "agents").mkdir(parents=True)
    scribe = "---\nname: scribe\ndescription: writes docs\ntools: read, write\ntier: cheap\n---\nWrite docs.\n"
    (home / "agents" / "scribe.md").write_text(scribe)
    proj = tmp_path / "proj"
    (proj / ".k3code" / "agents").mkdir(parents=True)
    override = "---\nname: explorer\ntools: read\n---\nProject explorer.\n"
    (proj / ".k3code" / "agents" / "explorer.md").write_text(override)
    (proj / ".k3code" / "agents" / "linter.md").write_text("---\nname: linter\ntools: read\n---\nLint.\n")
    from k3code import trust

    trust.record(proj, trusted=True)  # project agents load only from a trusted project (test_project_content_trust)
    types = load_agent_types(proj, home)
    assert {"explorer", "worker", "reviewer", "planner", "scribe", "linter"} <= set(types)
    assert types["scribe"].tools == ["read", "write"] and types["scribe"].tier == "cheap"
    assert types["linter"].tools == ["read"] and types["linter"].source == "project"  # a project adds agents
    assert types["explorer"].source == "builtin"  # but never replaces a built-in one
    assert types["reviewer"].tier == "strong" and "VERDICT" in types["reviewer"].prompt
    assert parse_agent_md("no frontmatter", "x").name == "x"


async def test_a_failed_worktree_child_releases_its_checkout_and_keeps_its_work_on_the_branch(tmp_path, monkeypatch):
    """_finish_worktree only ran on the success path: a child that died (provider error, budget, hook failure) left a
    full checkout in .k3code/worktrees and its branch behind, unmentioned."""
    from k3code.subagents.runner import SubagentManager

    repo = git_repo(tmp_path / "repo")
    steps = [
        task_call("CHILD-F write", isolation="worktree"),
        final("parent done"),
        {
            "type": "tool_call",
            "match": "CHILD-F",
            "when": "first",
            "name": "write",
            "arguments": {"path": "partial.txt", "content": "half done\n"},
        },
        {"type": "text", "match": "CHILD-F", "when": "after_tool", "text": "wrote"},
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await call(server, "session.create", {"cwd": str(repo)})
    real_drive = SubagentManager._drive

    async def die_after_writing(self, parent, h, atype, prompt, cwd):
        await real_drive(self, parent, h, atype, prompt, cwd)
        raise RuntimeError("boom after the child already wrote a file")

    monkeypatch.setattr(SubagentManager, "_drive", die_after_writing)
    await run_turn(server, "PARENT")
    (h,) = server.subagents.handles.values()
    assert h.status == "failed" and h.worktree is not None
    assert not h.worktree.path.exists(), "the failed child's checkout directory leaked"
    branches = subprocess.run(["git", "branch"], cwd=repo, capture_output=True, text=True).stdout
    assert h.branch in branches  # its work is on the branch
    assert (
        "partial.txt"
        in subprocess.run(["git", "show", "--stat", h.branch], cwd=repo, capture_output=True, text=True).stdout
    )


async def test_waiting_on_a_child_does_not_swallow_a_stop(tmp_path, monkeypatch):
    """SubagentManager.wait() suppressed every CancelledError: /stop cancelled the parent turn while it sat in wait()
    and was lost, so ultracode/ultraplan/fan-out chains carried on."""
    import asyncio

    from k3code.subagents.runner import Handle, SubagentManager

    mgr = SubagentManager(server=None)
    h = Handle(
        id="sa-x",
        description="d",
        agent_type="worker",
        tier="main",
        depth=1,
        parent_sid="p",
        parent_child_id=None,
        isolation="none",
        index=0,
        count=1,
    )
    child_cancelled: list[bool] = []

    async def long_child() -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            child_cancelled.append(True)
            raise

    h.task = asyncio.create_task(long_child())
    waiter = asyncio.create_task(mgr.wait(h))
    await asyncio.sleep(0.05)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await asyncio.sleep(0.05)
    assert child_cancelled == [True]  # the child went down with the stopped parent
    # ...whereas the child's own interruption is just its result
    h2 = Handle(
        id="sa-y",
        description="d",
        agent_type="worker",
        tier="main",
        depth=1,
        parent_sid="p",
        parent_child_id=None,
        isolation="none",
        index=0,
        count=1,
    )
    h2.task = asyncio.create_task(long_child())
    waiter2 = asyncio.create_task(mgr.wait(h2))
    await asyncio.sleep(0.05)
    h2.task.cancel()
    assert await waiter2 is h2


def test_child_reliability_keeps_the_configured_budgets(tmp_path):
    from k3code.config import Settings
    from k3code.subagents.runner import child_reliability

    cfg = Settings(providers=[], reliability={"session_tokens": 1000, "day_usd": 5.0})
    rel = child_reliability(cfg, "child-1", tmp_path)
    assert rel.governor is not None
    scopes = {b.scope: b for b in rel.governor._budgets.values()}
    assert scopes["session"].tokens == 1000 and scopes["day"].usd == 5.0
    assert rel.flags.netwatch is False  # still no netwatch per child


PRICED = {"session_usd": 100.0, "prices": {"m-main": {"in": 3.0, "out": 15.0, "cache_read": 0.3}}}


@pytest.mark.parametrize(
    ("reliability", "reported", "cached", "usd"),
    [
        (PRICED, None, 0, 3.0),  # the configured price of the child's model
        (PRICED, None, 900_000, 0.57),  # 0.1M * 3.0 + 0.9M * 0.3
        (PRICED, 0.25, 0, 0.25),  # the reported cost wins
        ({"session_usd": 100.0}, None, 900_000, 0.5),  # no prices: the flat rate, as before
    ],
)
async def test_a_childs_spend_is_priced_alike_in_its_own_the_day_and_the_parents_budget(
    tmp_path, monkeypatch, reliability, reported, cached, usd
):
    from k3code.providers import types
    from k3code.reliability import hooks
    from k3code.reliability.governor import _DayLedger
    from k3code.subagents import runner

    day = _DayLedger()
    monkeypatch.setattr(hooks, "DAY_LEDGER", day)
    real_usage, real = types.Usage, runner.child_reliability
    monkeypatch.setattr(types, "Usage", lambda **kw: real_usage(**kw, cost_usd=reported, cache_read_tokens=cached))
    built = []
    monkeypatch.setattr(runner, "child_reliability", lambda *a: built.append(real(*a)) or built[-1])
    steps = [
        task_call("CHILD-R go"),
        final("ok"),
        {"type": "usage", "match": "CHILD-R", "prompt_tokens": 1_000_000, "completion_tokens": 0},
        {"type": "text", "match": "CHILD-R", "text": "r"},
    ]
    server = make(tmp_path, monkeypatch, steps, reliability=reliability, **NO_GATE)
    await start(server, tmp_path)
    await run_turn(server, "PARENT")
    (child,) = built
    assert child.governor._budgets["session"].used_usd == pytest.approx(usd)
    assert day.usd == pytest.approx(usd)
    assert server.session.reliability.governor._budgets["session"].used_usd == pytest.approx(usd)


@pytest.mark.skipif(not (shutil.which("bwrap") and sandbox.usable()), reason="bwrap unavailable here")
async def test_escape_git_in_a_sub_agent_worktree_reads_but_cannot_write_the_shared_hooks(tmp_path):
    from k3code.subagents import worktree

    repo = git_repo(tmp_path / "repo").resolve()
    child = await worktree.create(repo, "child1")
    assert child is not None
    cmd = (
        "git status --porcelain >/dev/null && echo git-reads-ok; "
        'echo planted > "$(git rev-parse --git-common-dir)/hooks/post-commit"; echo wrote=$?'
    )
    res = await tool_bash({"command": cmd}, cwd=child.path, sandbox=sandbox.build_argv(child.path))
    assert "git-reads-ok" in res["stdout"]  # git works in the linked worktree
    assert "wrote=0" not in res["stdout"]  # but the hooks dir every worktree shares is read-only
    assert not (repo / ".git" / "hooks" / "post-commit").exists()


@pytest.mark.needs_sandbox
async def test_a_sub_agent_stops_at_its_own_cap_when_the_global_cap_is_unlimited(tmp_path, monkeypatch):
    """max_turns defaults to 0 (unlimited); a sub-agent nobody watches still gets subagents.max_turns, and the
    parent's result says the cap stopped it."""
    steps = [
        task_call("CHILD-A keep going"),
        final("parent done"),
        {"type": "tool_call", "match": "[agent:worker]", "name": "bash", "arguments": {"command": "true"}},
    ]
    server = make(tmp_path, monkeypatch, steps, subagents={"max_turns": 3}, **NO_GATE)
    assert server.config.max_turns == 0
    await start(server, tmp_path)
    await run_turn(server, "PARENT: delegate it")
    result = last_tool_result(server)
    assert "max_turns" in result and "3 model calls" in result


def test_child_max_turns_takes_the_smaller_positive_cap():
    from k3code.config import Settings
    from k3code.subagents.runner import _child_max_turns

    assert _child_max_turns(Settings()) == 200
    assert _child_max_turns(Settings(max_turns=50)) == 50
    assert _child_max_turns(Settings(max_turns=500)) == 200
    assert _child_max_turns(Settings(subagents={"max_turns": 7})) == 7


async def test_a_child_follows_its_parents_provider_pick(tmp_path, monkeypatch):
    """/provider puts a block first for the session; the sub-agent's router is built from the parent's pick too, so the
    child's first call goes to that block, not to the config's first one."""
    steps = [
        task_call("CHILD-A find the answer"),
        final("parent done"),
        {"type": "text", "match": "[agent:worker]", "text": "the answer is 42"},
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    server.config.providers.append(
        ProviderEntry(name="b", kind="openai", base_url="http://b", api_key_env="NOPE", models={"default": "m-b"})
    )
    await start(server, tmp_path)
    sid = server.session.session_id
    out = await call(server, "command.dispatch", {"name": "provider", "arg": "b", "session_id": sid})
    assert out["message"] == "Provider set to: b (from the next turn)"
    await run_turn(server, "PARENT: delegate it")
    assert last_tool_result(server) == "the answer is 42"
    child = [c["model"] for p in server.providers for c in p.log if "[agent:worker]" in c["text"]]
    assert child == ["m-b"], child


# ── several task calls in one reply: run at once, up to the session's limit ──


def blocking_children(monkeypatch, *, hot: bool = False) -> tuple[dict, list, dict]:
    """Children whose run waits for their own gate (by description); ``FAIL`` in the prompt raises. Returns the gates,
    the start/end timeline and the running/peak counters. The thermal reading is pinned: this machine may be hot."""
    from k3code.reliability.governor import Governor
    from k3code.subagents.runner import SubagentManager

    monkeypatch.setattr(Governor, "thermal_hot", lambda self: hot)
    gates: dict[str, asyncio.Event] = {}
    timeline: list[tuple[str, str]] = []
    count = {"running": 0, "peak": 0}

    async def drive(self, parent, h, atype, prompt, cwd):
        count["running"] += 1
        count["peak"] = max(count["peak"], count["running"])
        timeline.append(("start", h.description))
        try:
            # bounded: a failing assertion leaves gates unset, and a child waiting forever would hang the run
            await asyncio.wait_for(gates.setdefault(h.description, asyncio.Event()).wait(), 10)
            if "FAIL" in prompt:
                raise RuntimeError("boom")
            h.result = f"done {h.description}"
        finally:
            count["running"] -= 1
            timeline.append(("end", h.description))

    monkeypatch.setattr(SubagentManager, "_drive", drive)
    return gates, timeline, count


def fan_steps(names: list[str], prompts: dict[str, str] | None = None) -> list[dict]:
    """One parent reply with a ``task`` call per name, then a final answer."""
    prompts = prompts or {}
    calls = [task_call(prompts.get(n, f"CHILD {n}"), description=n) for n in names]
    return [*calls, final("all done")]


async def until(cond, what: str = "") -> None:
    for _ in range(500):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"timed out waiting for {what or cond}")


def tool_results(server) -> list[str]:
    return [m["content"] for m in server.session.stored.messages if m["role"] == "tool"]


@pytest.mark.parametrize("mode", ["default", "accept-edits", "auto", "yolo"])
async def test_four_task_calls_of_one_reply_run_at_once_and_the_fifth_waits_queued(tmp_path, monkeypatch, mode):
    """Several task calls in one reply ran one after another (task has side effects, so it never joined a parallel
    batch), and nothing bounded how many children a session ran. Now 4 run at once, the 5th waits queued, nobody is
    asked to start any of them, and the results come back in call order whatever order the children finish in."""
    gates, timeline, count = blocking_children(monkeypatch)
    names = ["c1", "c2", "c3", "c4", "c5"]
    server = make(tmp_path, monkeypatch, fan_steps(names), mode=mode, **NO_GATE)
    await start(server, tmp_path)
    await call(server, "prompt.submit", {"text": "PARENT: fan out"})
    turn = server.session.turn_task
    await until(lambda: count["running"] == 4, "4 running")
    await until(lambda: any(e["status"] == "queued" for e in events(server, "subagent.progress")), "queued event")
    assert [n for _, n in timeline] == ["c1", "c2", "c3", "c4"]
    (queued,) = [h for h in server.subagents.for_session(server.session.session_id) if h.status == "queued"]
    assert queued.description == "c5"
    note = next(e for e in events(server, "subagent.progress") if e["status"] == "queued")
    assert note["goal"] == "c5" and "4 sub-agents running (limit 4)" in note["text"]
    assert not [e for e in events(server, "subagent.start") if e["goal"] == "c5"]
    gates["c3"].set()  # one finishes: the queued one takes its slot
    await until(lambda: ("start", "c5") in timeline, "c5 started")
    assert timeline.index(("end", "c3")) < timeline.index(("start", "c5"))
    assert count["peak"] == 4
    for n in ["c5", "c4", "c2", "c1"]:
        gates.setdefault(n, asyncio.Event()).set()
    await turn
    assert tool_results(server) == [f"done {n}" for n in names]
    assert not [f for f in map(json.loads, server._frames) if f.get("method") == "approval"]
    assert server.subagents._slots == {}


async def test_a_hot_machine_runs_one_task_child_at_a_time(tmp_path, monkeypatch):
    gates, timeline, count = blocking_children(monkeypatch, hot=True)
    server = make(tmp_path, monkeypatch, [], **NO_GATE)
    await start(server, tmp_path)
    mgr = server.subagents
    names = ["c1", "c2", "c3"]
    handles = [mgr.spawn(server.session, description=n, prompt="CHILD", limited=True) for n in names]
    for n in names:
        await until(lambda n=n: ("start", n) in timeline, n)
        await asyncio.sleep(0.05)
        assert count["running"] == 1
        assert [h.status for h in handles].count("queued") == len(names) - 1 - names.index(n)
        gates[n].set()
    for h in handles:
        await mgr.wait(h)
    assert count["peak"] == 1 and [h.status for h in handles] == ["completed"] * 3


async def test_a_failing_and_an_interrupted_child_do_not_break_their_siblings(tmp_path, monkeypatch):
    gates, timeline, count = blocking_children(monkeypatch)
    names = ["ok", "bad", "stopped"]
    server = make(tmp_path, monkeypatch, fan_steps(names, {"bad": "CHILD FAIL"}), **NO_GATE)
    await start(server, tmp_path)
    await call(server, "prompt.submit", {"text": "PARENT: fan out"})
    turn = server.session.turn_task
    await until(lambda: count["running"] == 3, "3 running")
    stopped = next(h for h in server.subagents.handles.values() if h.description == "stopped")
    assert server.subagents.interrupt(stopped.id)
    gates["bad"].set()
    gates["ok"].set()
    await turn
    ok, bad, cut = tool_results(server)
    assert ok == "done ok"
    assert "failed: boom" in bad
    assert "was interrupted" in cut
    assert server.session.stored.messages[-1]["content"] == "all done"


async def test_an_interrupted_queued_child_never_starts_and_takes_no_slot(tmp_path, monkeypatch):
    gates, timeline, count = blocking_children(monkeypatch)
    names = ["c1", "c2", "c3", "c4", "c5"]
    server = make(tmp_path, monkeypatch, fan_steps(names), **NO_GATE)
    await start(server, tmp_path)
    await call(server, "prompt.submit", {"text": "PARENT: fan out"})
    turn = server.session.turn_task
    await until(lambda: count["running"] == 4, "4 running")
    queued = next(h for h in server.subagents.handles.values() if h.description == "c5")
    await until(lambda: queued.status == "queued" and queued.task is not None, "c5 queued")
    assert server.subagents.interrupt(queued.id)
    await until(lambda: queued.done, "c5 ended")
    assert queued.status == "interrupted"
    assert server.subagents._slots == {server.session.session_id: 4}  # the four running keep their slots
    for n in names[:4]:
        gates[n].set()
    await turn
    assert ("start", "c5") not in timeline
    assert "was interrupted" in tool_results(server)[4]
    assert server.subagents._slots == {}


async def test_children_of_a_child_do_not_take_the_sessions_slots(tmp_path, monkeypatch):
    """A parent child waiting on its own child must never wait for a slot its siblings hold: depth 2 is not limited."""
    gates, timeline, count = blocking_children(monkeypatch)
    server = make(tmp_path, monkeypatch, [], **NO_GATE)
    await start(server, tmp_path)
    mgr, sess = server.subagents, server.session
    for n in ["c1", "c2", "c3", "c4"]:
        mgr.spawn(sess, description=n, prompt="CHILD", limited=True)
    await until(lambda: count["running"] == 4, "4 running")
    grand = mgr.spawn(sess, description="grand", prompt="CHILD", depth=2, limited=True)
    await until(lambda: ("start", "grand") in timeline, "depth 2 started")
    assert count["running"] == 5
    for g in list(gates.values()):
        g.set()
    await mgr.wait(grand)
    for h in list(mgr.handles.values()):
        await mgr.wait(h)
    assert mgr._slots == {}


async def test_a_queued_child_is_listed_with_a_wall_clock_start_and_io_heavy_ones_run_two_at_a_time(
    tmp_path, monkeypatch
):
    """A queued child sat at started_at 0 (shown as started in 1970); a child whose label names IO-heavy work (build,
    install, ...) runs only while fewer than 2 are running."""
    import time

    gates, timeline, count = blocking_children(monkeypatch)
    server = make(tmp_path, monkeypatch, [], **NO_GATE)
    await start(server, tmp_path)
    mgr, sess = server.subagents, server.session
    before = time.time()
    names = ["build a", "build b", "build c"]
    handles = [mgr.spawn(sess, description=n, prompt="CHILD", limited=True) for n in names]
    await until(lambda: count["running"] == 2, "2 running")
    await asyncio.sleep(0.05)
    assert count["running"] == 2 and handles[2].status == "queued"
    res = await call(server, "subagent.list", {"session_id": sess.session_id})
    queued = next(r for r in res["subagents"] if r["status"] == "queued")
    assert before - 1 <= queued["started_at"] <= time.time() + 1
    for g in list(gates.values()):
        g.set()
    gates.setdefault("build c", asyncio.Event()).set()
    for h in handles:
        await mgr.wait(h)
    assert count["peak"] == 2


async def test_a_childs_own_task_calls_run_one_after_the_other(tmp_path, monkeypatch):
    """Task calls batched in every loop: a child's reply of several task calls started all its children at once, and
    those take no session slot, so nothing bounded them (not even a hot machine). A child's own run one at a time."""
    from k3code.subagents.runner import SubagentManager

    real = SubagentManager._drive
    gates, timeline, count = blocking_children(monkeypatch)
    blocking = SubagentManager._drive

    async def drive(self, parent, h, atype, prompt, cwd):  # the child runs its real loop, its children block
        await (blocking if h.depth == 2 else real)(self, parent, h, atype, prompt, cwd)

    monkeypatch.setattr(SubagentManager, "_drive", drive)
    grand = ["g1", "g2", "g3"]
    steps = [
        task_call("CHILD-L1 fan out", description="l1"),
        final("p done"),
        *[task_call(f"CHILD-L2 {n}", match="CHILD-L1", description=n) for n in grand],
        final("l1 done", match="CHILD-L1"),
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await start(server, tmp_path)
    await call(server, "prompt.submit", {"text": "PARENT: delegate"})
    turn = server.session.turn_task
    for n in grand:
        await until(lambda n=n: ("start", n) in timeline, n)
        await asyncio.sleep(0.05)
        assert count["running"] == 1, timeline
        gates[n].set()
    await turn
    assert count["peak"] == 1
    assert server.session.stored.messages[-1]["content"] == "p done"


async def test_the_configured_fanout_width_caps_task_children_and_is_reported(tmp_path, monkeypatch):
    """The task cap was a fixed 4 while delegation.status reported autonomy.fanout.max_parallel: with 2 configured,
    the HUD said 2 and 4 ran."""
    gates, timeline, count = blocking_children(monkeypatch)
    cfg = {"autonomy": {**NO_GATE["autonomy"], "fanout": {"max_parallel": 2}}}
    server = make(tmp_path, monkeypatch, [], **cfg)
    await start(server, tmp_path)
    mgr, sess = server.subagents, server.session
    handles = [mgr.spawn(sess, description=n, prompt="CHILD", limited=True) for n in ["c1", "c2", "c3"]]
    await until(lambda: count["running"] == 2, "2 running")
    await asyncio.sleep(0.05)
    assert count["running"] == 2 and handles[2].status == "queued"
    assert (await call(server, "delegation.status", {}))["max_concurrent_children"] == 2
    for n in ["c1", "c2", "c3"]:
        gates.setdefault(n, asyncio.Event()).set()
    for h in handles:
        await mgr.wait(h)
    assert count["peak"] == 2


async def test_a_queued_child_held_by_a_pause_says_so(tmp_path, monkeypatch):
    """A child queued at the cap and then held by /agents pause still read 'queued: 3 sub-agents running (limit 4)'."""
    gates, timeline, count = blocking_children(monkeypatch)
    server = make(tmp_path, monkeypatch, [], **NO_GATE)
    await start(server, tmp_path)
    mgr, sess = server.subagents, server.session
    names = ["c1", "c2", "c3", "c4", "c5"]
    handles = [mgr.spawn(sess, description=n, prompt="CHILD", limited=True) for n in names]

    def notes() -> list[str]:
        return [e["text"] for e in events(server, "subagent.progress") if e["goal"] == "c5"]

    await until(lambda: len(notes()) == 1, "queued at the cap")
    assert notes() == ["queued: 4 sub-agents running (limit 4)"]
    mgr.paused = True
    gates["c1"].set()  # a slot frees, but the pause holds the queued child
    await until(lambda: len(notes()) == 2, "pause announced")
    assert notes()[1] == "queued: sub-agents are paused (/agents resume)"
    assert handles[4].status == "queued"
    mgr.paused = False
    for n in names[1:]:
        gates.setdefault(n, asyncio.Event()).set()
    for h in handles:
        await mgr.wait(h)
    assert ("start", "c5") in timeline and len(notes()) == 2


async def test_the_slim_task_tool_names_the_loaded_agent_types(tmp_path, monkeypatch):
    from k3code.providers.slim import slim_tool_specs
    from k3code.subagents.tools import register_task_tools
    from k3code.tools import build_registry

    server = make(tmp_path, monkeypatch, [], **NO_GATE)
    agents = server._home() / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / "tester.md").write_text("---\nname: tester\ndescription: runs tests\n---\nRun the tests.\n")
    project = tmp_path / "proj"
    project.mkdir()
    try:
        await start(server, project)
        (live,) = server.live.values()
        reg = build_registry()
        register_task_tools(reg, server, live)
        (task,) = slim_tool_specs([s for s in reg.specs() if s.name == "task"])
        assert task.parameters["properties"]["agent_type"] == {
            "type": "string",
            "enum": ["explorer", "planner", "reviewer", "tester", "worker"],
        }
    finally:
        await server.close()
