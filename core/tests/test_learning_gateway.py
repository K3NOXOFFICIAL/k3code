"""M5 through the gateway (scripted provider): approvals across sessions → proposal → accept/dismiss."""

from __future__ import annotations

import json
from types import SimpleNamespace

from k3code.confio import read_yaml
from k3code.learning import projectstate
from k3code.learning.decisions import DecisionLog
from k3code.paths import user_config_path
from k3code.skills import skills_prompt
from test_permissions_gateway import bash, call, run_turn
from test_permissions_gateway import make_server as _make_server


def make_server(tmp_path, turns, monkeypatch, **settings):
    """A test server whose daily distill is marked as done: the background turn end then makes no model call (the
    distill polishes preferences with a model, and that call waited on retries, so the drain could hang)."""
    server, provider = _make_server(tmp_path, turns, monkeypatch, **settings)
    server.learning._set_state(distilled=server.learning.clock())
    return server, provider


def shown(server, kind=None):
    out = []
    for line in server._frames:
        f = json.loads(line)
        is_card = f.get("method") == "event" and f["params"]["type"] == "proposal.show"
        if is_card and (kind is None or f["params"]["payload"].get("kind") == kind):
            out.append(f["params"]["payload"])
    return out


async def approve_in_new_session(tmp_path, monkeypatch, cmd, choice="once"):
    server, _ = make_server(tmp_path, [bash(cmd), "ok"], monkeypatch)
    sess = await call(server, "session.create", {"cwd": str(tmp_path)})
    await run_turn(server, "go", [{"choice": choice}])
    await server.learning.drain()
    return server, sess["session_id"]


async def test_three_approvals_across_sessions_propose_rule_and_accept_writes_config(tmp_path, monkeypatch):
    for i in range(3):
        server, sid = await approve_in_new_session(tmp_path, monkeypatch, f"touch run-{i}")
        if i < 2:
            assert not shown(server, "permission_rule")
    cards = shown(server, "permission_rule")
    assert len(cards) == 1 and "touch *" in cards[0]["text"] and "allow rule" in cards[0]["text"]
    out = await call(server, "command.dispatch", {"name": "permissions", "arg": "suggest", "session_id": sid})
    assert "touch *" in out["output"] and "project config" in out["output"]
    arg = f"accept {cards[0]['id']}"
    res = await call(server, "command.dispatch", {"name": "proposals", "arg": arg, "session_id": sid})
    assert "written" in res["output"]
    assert read_yaml(tmp_path / ".k3code" / "config.yaml")["permissions"]["bash"]["touch *"] == "allow"
    # a fourth session no longer asks
    server4, _ = make_server(tmp_path, [bash("touch run-9"), "ok"], monkeypatch)
    await call(server4, "session.create", {"cwd": str(tmp_path)})
    assert await run_turn(server4, "go", []) == []
    rows = DecisionLog(tmp_path.parent / f"{tmp_path.name}-k3home").query()
    assert [r["kind"] for r in rows].count("approval") == 3 and rows[-1]["kind"] == "proposal"


async def test_dismissed_rule_proposal_never_returns(tmp_path, monkeypatch):
    for i in range(3):
        server, sid = await approve_in_new_session(tmp_path, monkeypatch, f"touch run-{i}")
    (card,) = shown(server, "permission_rule")
    await call(server, "command.dispatch", {"name": "proposals", "arg": f"dismiss {card['id']}", "session_id": sid})
    for i in range(3, 6):
        server, sid = await approve_in_new_session(tmp_path, monkeypatch, f"touch run-{i}")
        assert not shown(server, "permission_rule")
    await call(server, "command.dispatch", {"name": "permissions", "arg": "suggest", "session_id": sid})
    assert not shown(server, "permission_rule")
    log = DecisionLog(tmp_path.parent / f"{tmp_path.name}-k3home")
    assert [r["choice"] for r in log.query("proposal")] == ["dismiss"]


async def test_other_decisions_are_logged(tmp_path, monkeypatch):
    server, sid = await approve_in_new_session(tmp_path, monkeypatch, "touch x", choice="deny")
    server.config.providers[0].models["fast-one"] = "f"  # /model only takes a configured key
    await call(server, "command.dispatch", {"name": "model", "arg": "fast-one too slow", "session_id": sid})
    await call(server, "command.dispatch", {"name": "scope", "arg": "small", "session_id": sid})
    await call(server, "command.dispatch", {"name": "config", "arg": "set max_turns 9", "session_id": sid})
    await call(server, "command.dispatch", {"name": "config", "arg": "set max_turns 8", "session_id": sid})
    await call(server, "command.dispatch", {"name": "config", "arg": "rollback", "session_id": sid})
    log = DecisionLog(tmp_path.parent / f"{tmp_path.name}-k3home")
    assert log.query("approval")[0]["choice"] == "deny"
    ms = log.query("model_switch")[0]
    assert ms["detail"]["to"] == "fast-one" and ms["detail"]["reason"] == "too slow"
    assert log.query("scope")[0]["choice"] == "small"
    assert log.query("config")[0]["subject"] == "max_turns" and log.query("undo")


async def test_commands_optimizer_selfimprove_and_project_prep(tmp_path, monkeypatch):
    (tmp_path / "go.mod").write_text("module x\n")
    server, _ = make_server(tmp_path, ["ok"], monkeypatch)
    sess = await call(server, "session.create", {"cwd": str(tmp_path)})
    await server.learning.drain()
    sid = sess["session_id"]
    # WS7: the scan is kept in k3code's state, not the repo, and the go recipe adds its own cards
    assert projectstate.state_path(tmp_path).is_file() and not (tmp_path / ".k3code" / "project.json").exists()
    assert not (tmp_path / "K3CODE.md").exists()
    kinds = {c["kind"] for c in shown(server)}
    assert kinds == {"project_setup", "mcp", "hook", "rule", "commands"}
    rule = shown(server, "rule")[0]  # accepting a recipe card (the TUI's Alt+Y sends the same command) applies it
    acc = await call(
        server, "command.dispatch", {"name": "proposals", "arg": f"accept {rule['id']}", "session_id": sid}
    )
    assert "allow rules" in acc["output"] and "go test ./..." in projectstate.rules_path(tmp_path).read_text()
    st = await call(server, "command.dispatch", {"name": "optimizer", "arg": "status", "session_id": sid})
    assert "off" in st["output"]
    si = await call(server, "command.dispatch", {"name": "self-improve", "arg": "faster startup", "session_id": sid})
    assert list((tmp_path / ".k3code" / "self-improve").glob("*.md")) and "draft" in si["output"]


async def test_optimizer_rollback_restores_the_live_config(tmp_path, monkeypatch):
    """rollback() restored the YAML only: the running daemon kept routing with the experiment's values."""
    monkeypatch.chdir(tmp_path)
    server, _ = make_server(tmp_path, ["ok"], monkeypatch, task_tiers={"title": "fast"})
    user_config_path().parent.mkdir(parents=True, exist_ok=True)  # the k3code home the helper set up
    user_config_path().write_text("task_tiers:\n  title: fast\n")
    hub = server.learning
    for i in range(12):  # control history for the before/after test
        server.usage.record(
            "call", session=f"s{i}", tokens_in=100, tokens_out=10, tier="main", task_kind="interactive_turn"
        )
    resets = []
    monkeypatch.setattr(server, "reset_tier_routers", lambda: resets.append(1))
    msg = hub._apply_overlay({"title": "t", "patch": {"task_tiers": {"classification": "main"}}})
    assert msg.startswith("Experiment x1 started")
    assert server.config.task_tiers == {"title": "fast", "classification": "main"} and resets == [1]
    assert hub.experiments.rollback("x1")
    assert server.config.task_tiers == {"title": "fast"} and resets == [1, 1]
    assert read_yaml(user_config_path()) == {"task_tiers": {"title": "fast"}}


async def test_experiments_count_each_interactive_session_once(tmp_path, monkeypatch):
    """session_done ran on every turn end, background/cron turns included: a 20-session A/B ended after a few
    sessions (or one busy cron job)."""
    server, _ = make_server(tmp_path, ["ok", "ok", "ok", "ok"], monkeypatch)
    hub = server.learning
    hub._apply_overlay({"title": "t", "prompt": "be brief", "name": "brief"})
    await call(server, "session.create", {"cwd": str(tmp_path)})
    for _ in range(3):
        await run_turn(server, "go", [])
        await hub.drain()
    assert hub.experiments.get("x1")["sessions_done"] == 1
    await call(server, "session.create", {"cwd": str(tmp_path)})
    server.session.background = True
    await run_turn(server, "go", [])
    await hub.drain()
    assert hub.experiments.get("x1")["sessions_done"] == 1


def _review_session(tmp_path, frames):
    """A live-session stand-in with enough user turns for the background review."""
    from types import SimpleNamespace

    msgs = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"} for i in range(16)]
    return SimpleNamespace(
        session_id="s1",
        perms=SimpleNamespace(cwd=tmp_path),
        background=False,
        emit=lambda t, p: frames.append((t, p)),
        stored=SimpleNamespace(messages=msgs, meta={}, cwd=str(tmp_path)),
    )


def _skills_reply(*names):
    steps = {
        "lint-fix": "run the linter and fix every warning",
        "cut-release": "bump the version and tag the release",
        "ship-it": "build the image and restart the unit",
    }
    skills = [{"name": n, "description": f"d {n}", "body": f"1. {steps[n]}\n2. check it"} for n in names]
    return json.dumps({"facts": [], "skills": skills})


async def test_session_review_skill_cards_use_the_ranker_and_the_weekly_limit(tmp_path, monkeypatch):
    from learn_helpers import FakeCaller

    server, _ = make_server(tmp_path, ["ok"], monkeypatch)
    hub = server.learning
    server.model_caller = FakeCaller(_skills_reply("lint-fix", "cut-release", "ship-it"))
    server.config.learning = {"skill_cards_per_week": 2}
    frames: list = []
    await hub.turn_finished(_review_session(tmp_path, frames), "done")
    cards = [p for p in hub.store.all() if p.kind == "skill"]
    assert len(cards) == 2  # the project's weekly allowance, not all three
    assert [t for t, _ in frames].count("proposal.show") == 2
    # a project that keeps dismissing skill cards is not offered new ones: the ranker is applied
    pid = hub.log.project_for(str(tmp_path))
    for _ in range(12):
        hub.log.record("proposal", subject="x", choice="dismiss", detail={"kind": "skill"}, project=pid)
    server.config.learning = {"skill_cards_per_week": 9}
    server.model_caller = FakeCaller(_skills_reply("ship-it"))
    s = _review_session(tmp_path, frames)
    s.stored.meta["reviewed_turns"] = 0
    await hub.turn_finished(s, "done")
    assert len([p for p in hub.store.all() if p.kind == "skill"]) == 2


async def test_replay_record_lists_skills_at_the_configured_limit(tmp_path, monkeypatch):
    """record_turn_replay sized the skills listing at the built-in limit, whatever context.skill_prompt_limit said:
    the replay then judged a listing the prompt never had."""
    roots = tmp_path / "skill-root"
    for n in range(8):
        (roots / f"skill-{n}").mkdir(parents=True)
        (roots / f"skill-{n}" / "SKILL.md").write_text(f"---\nname: skill-{n}\ndescription: d\n---\nbody\n")
    server, _ = make_server(
        tmp_path, ["ok"], monkeypatch, skills={"roots": [str(roots)]}, context={"skill_prompt_limit": 3}
    )
    session = SimpleNamespace(perms=SimpleNamespace(cwd=str(tmp_path)), session_id="s1")
    server.learning.record_turn_replay(session, [], "done", "main", "interactive_turn", "t1")
    (record,) = server.learning.replays.load()
    prompt = skills_prompt(str(tmp_path), [str(roots)], limit=3)  # what a turn at limit 3 puts in the system prompt
    listed = [len(line) for line in prompt.splitlines() if line.startswith("- ")]
    assert record["skill_lines"] == listed and len(listed) < 8


async def test_a_failed_apply_leaves_the_card_pending_and_unlogged(tmp_path, monkeypatch):
    """/proposals accept set the status before the handler ran: a raising handler left the card accepted, and the
    store's dedup then refused to ever propose it again."""
    server, _ = make_server(tmp_path, ["ok"], monkeypatch)
    sess = await call(server, "session.create", {"cwd": str(tmp_path)})
    sid = sess["session_id"]
    hub = server.learning
    draft = tmp_path / "drafts" / "release-notes" / "SKILL.md"  # never written: the draft dir is gone
    p = hub.store.add(
        "skill",
        "Save the 'release-notes' skill?",
        "save skill release-notes",
        payload={"op": "save", "name": "release-notes", "draft": str(draft)},
    )
    accept = {"name": "proposals", "arg": f"accept {p.id}", "session_id": sid}
    out = await call(server, "command.dispatch", accept)
    assert out["type"] == "message" and "No such file" in out["output"]  # the handler's error reaches the user
    assert hub.store.get(p.id).status == "pending"
    assert not [r for r in DecisionLog(tmp_path.parent / f"{tmp_path.name}-k3home").query("proposal")]
    # once the draft is back, the same card can still be accepted
    draft.parent.mkdir(parents=True)
    draft.write_text("---\nname: release-notes\ndescription: d\n---\nbody\n")
    out = await call(server, "command.dispatch", accept)
    assert "skill saved" in out["output"] and hub.store.get(p.id).status == "accepted"
    assert [r["choice"] for r in DecisionLog(tmp_path.parent / f"{tmp_path.name}-k3home").query("proposal")] == [
        "accept"
    ]


async def test_session_review_applies_the_critic_gate_only_when_enabled(tmp_path, monkeypatch):
    from learn_helpers import FakeCaller

    server, _ = make_server(tmp_path, ["ok"], monkeypatch)
    hub = server.learning
    reject = '{"verdict": "reject", "reason": "vague"}'
    server.config.learning = {"critic_gate": True}
    server.model_caller = FakeCaller(_skills_reply("lint-fix"), reject)
    await hub.turn_finished(_review_session(tmp_path, []), "done")
    assert [p for p in hub.store.all() if p.kind == "skill"] == []
    assert len(server.model_caller.calls) == 2  # the review, then the critic
    server.config.learning = {}  # off by default: no second call
    server.model_caller = FakeCaller(_skills_reply("lint-fix"), reject)
    await hub.turn_finished(_review_session(tmp_path, []), "done")
    assert len(server.model_caller.calls) == 1
    assert len([p for p in hub.store.all() if p.kind == "skill"]) == 1
