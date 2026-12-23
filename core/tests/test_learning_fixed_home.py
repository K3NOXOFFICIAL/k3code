"""Background learning stays in the k3code home it started in.

It once looked the home up in the environment after an await. A test that undid its HOME isolation meanwhile then had
the curator delete the user's real skill drafts. Here the hub starts in home A, the environment moves to home B, and
B must be the same byte for byte afterwards.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from k3code.autonomy.proposals import ProposalStore
from k3code.confio import read_yaml
from k3code.learning import curator, projectprep, review, stacks
from k3code.memory import learned_notes_path
from learn_helpers import FakeCaller
from test_learning_gateway import _review_session
from test_learning_optimizer import metrics_for
from test_learning_review_curator import REPLY, convo
from test_permissions_gateway import make_server

CONFIG = "task_tiers:\n  title: fast\n"


def fill(home: Path) -> Path:
    """A k3code home in use: an old draft without a card (the curator prunes it), USER.md and config.yaml."""
    draft = home / "skills" / "_drafts" / "mine"
    draft.mkdir(parents=True)
    (draft / "SKILL.md").write_text("---\nname: mine\ndescription: d\n---\n\nkeep me\n")
    old = time.time() - curator.DRAFT_GRACE - 86400
    for path in (draft / "SKILL.md", draft):
        os.utime(path, (old, old))
    (home / "memory").mkdir()
    (home / "memory" / "USER.md").write_text("# Me\nhand written\n")
    (home / "config.yaml").write_text(CONFIG)
    return home


def snapshot(home: Path) -> dict[str, bytes | None]:
    return {str(p.relative_to(home)): p.read_bytes() if p.is_file() else None for p in home.rglob("*")}


@pytest.fixture
def other(tmp_path, monkeypatch):
    """Home B, and ``switch()``: what an undone isolation does (no K3CODE_HOME, and HOME is another one)."""
    user = tmp_path.parent / f"{tmp_path.name}-user"
    home = fill(user / ".k3code")

    def switch() -> None:
        monkeypatch.delenv("K3CODE_HOME", raising=False)
        monkeypatch.setenv("HOME", str(user))

    before = snapshot(home)
    yield home, switch
    assert snapshot(home) == before


def hub_in_a(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **cfg: Any) -> tuple[Any, Path]:
    server, _ = make_server(tmp_path, ["ok"], monkeypatch, **cfg)
    server.model_caller = FakeCaller("")
    return server, fill(server.learning.home)


class SwitchingCaller(FakeCaller):
    """The environment names another home by the time the model answers."""

    def __init__(self, switch, *texts: str) -> None:
        super().__init__(*texts)
        self.switch = switch

    async def complete(self, kind: Any, messages: list[Any], **kw: Any) -> Any:
        self.switch()
        return await super().complete(kind, messages, **kw)


async def test_maintenance_prunes_and_distills_in_the_hubs_home(tmp_path, monkeypatch, other):
    server, a = hub_in_a(tmp_path, monkeypatch)
    _, switch = other
    switch()
    await server.learning.maintenance(force=True)
    assert not (a / "skills" / "_drafts" / "mine").exists()
    user_md = (a / "memory" / "USER.md").read_text()
    assert user_md.startswith("# Me\nhand written\n") and "nothing learned yet" in user_md


async def test_review_writes_to_the_home_it_started_in(tmp_path, monkeypatch, other):
    a = tmp_path.parent / f"{tmp_path.name}-a"
    monkeypatch.setenv("K3CODE_HOME", str(a))
    _, switch = other
    notes = learned_notes_path(tmp_path)
    r = await review.review_session(
        SwitchingCaller(switch, REPLY), convo(8), store=ProposalStore(a), cwd=tmp_path, min_turns=6
    )
    assert r["drafts"] == [str(a / "skills" / "_drafts" / "release-notes" / "SKILL.md")]
    assert Path(r["drafts"][0]).is_file()
    assert notes.is_relative_to(a) and "uv run pytest -q" in notes.read_text()


async def test_a_turn_end_reviews_into_the_hubs_home(tmp_path, monkeypatch, other):
    server, a = hub_in_a(tmp_path, monkeypatch)
    server.learning._set_state(distilled=server.learning.clock())
    server.model_caller = FakeCaller(REPLY)
    notes = learned_notes_path(tmp_path)
    _, switch = other
    switch()
    await server.learning.turn_finished(_review_session(tmp_path, []), "done")
    assert (a / "skills" / "_drafts" / "release-notes" / "SKILL.md").is_file()
    assert notes.is_relative_to(a) and "uv run pytest -q" in notes.read_text()


async def test_prepare_saves_to_the_home_it_started_in(tmp_path, monkeypatch, other):
    a = tmp_path.parent / f"{tmp_path.name}-a"
    monkeypatch.setenv("K3CODE_HOME", str(a))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "package.json").write_text(json.dumps({"scripts": {"test": "jest"}}))
    state = projectprep.project_json_path(repo)
    _, switch = other
    scan = stacks.scan

    def scan_then_switch(root):
        found = scan(root)
        switch()
        return found

    monkeypatch.setattr(stacks, "scan", scan_then_switch)
    await projectprep.prepare(repo, store=ProposalStore(a))
    assert state.is_relative_to(a) and json.loads(state.read_text())["info"]["language"] == "javascript"


async def test_prepare_project_saves_to_the_hubs_home(tmp_path, monkeypatch, other):
    server, a = hub_in_a(tmp_path, monkeypatch)
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "jest"}}))
    state = projectprep.project_json_path(tmp_path)
    _, switch = other
    switch()
    await server.learning.prepare_project(_review_session(tmp_path, []))
    assert state.is_relative_to(a) and state.is_file()


async def test_an_experiment_starts_and_rolls_back_in_the_hubs_config(tmp_path, monkeypatch, other):
    monkeypatch.chdir(tmp_path)
    server, a = hub_in_a(tmp_path, monkeypatch, task_tiers={"title": "fast"})
    for i in range(12):  # control history for the before/after test
        server.usage.record(
            "call", session=f"s{i}", tokens_in=100, tokens_out=10, tier="main", task_kind="interactive_turn"
        )
    _, switch = other
    switch()
    msg = server.learning._apply_overlay({"title": "t", "patch": {"task_tiers": {"classification": "main"}}})
    assert msg.startswith("Experiment x1 started")
    assert read_yaml(a / "config.yaml") == {"task_tiers": {"title": "fast", "classification": "main"}}
    assert server.learning.experiments.rollback("x1")
    assert read_yaml(a / "config.yaml") == {"task_tiers": {"title": "fast"}}


async def test_a_kept_experiment_is_adopted_into_the_hubs_config(tmp_path, monkeypatch, other):
    server, a = hub_in_a(tmp_path, monkeypatch)
    _, switch = other
    switch()
    xp = server.learning.experiments
    xp.start({"title": "t", "patch": {"context": {"compact_input_chars": 9000}}}, metrics_for(0.1), sessions=2)
    x = xp.get("x1")
    assert x["design"] == "concurrent"
    xp._store_result({**x, "after": {}, "after_score": 0.0, "result": {"decision": "kept"}}, "kept")
    assert xp._adopt("x1", None) == ""
    assert read_yaml(a / "config.yaml")["context"] == {"compact_input_chars": 9000}


async def test_accepted_cards_are_written_to_the_hubs_home(tmp_path, monkeypatch, other):
    server, a = hub_in_a(tmp_path, monkeypatch)
    hub = server.learning
    draft = review.write_draft("tidy-up", "tidy", "1. tidy")
    save = {"op": "save", "name": "tidy-up", "draft": str(draft)}
    rule = {"tool": "bash", "pattern": "cargo test *", "action": "allow", "scope": "user"}
    cards = [
        hub.store.add("skill", "save tidy-up", "save", payload=save),
        hub.store.add("preference", "likes tabs", "remember", payload={"text": "likes tabs"}),
        hub.store.add("permission_rule", "allow cargo test", "write", payload=rule),
        hub.store.add("permission_rule", "auto", "write", payload={"auto_do": True, "project": "path:/p"}),
    ]
    _, switch = other
    switch()
    for card in cards:
        await hub.apply(card)
    assert (a / "skills" / "tidy-up" / "SKILL.md").is_file()
    assert "likes tabs" in (a / "memory" / "USER.md").read_text()
    config = read_yaml(a / "config.yaml")
    assert "cargo test *" in json.dumps(config) and config["autonomy"]["auto_do_projects"] == ["path:/p"]


def test_undo_keeps_the_home_isolation(tmp_path, monkeypatch, home_sentinel):
    isolated = {name: os.environ[name] for name in ("HOME", "K3CODE_HOME")}
    for name in isolated:
        monkeypatch.setenv(name, str(tmp_path / "changed"))
    monkeypatch.undo()
    assert {name: os.environ[name] for name in isolated} == isolated
    assert Path.home().resolve() != home_sentinel.real_home
