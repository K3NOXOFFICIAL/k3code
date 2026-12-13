"""Skill delta edits: add/replace/remove an entry by its stable ID instead of rewriting SKILL.md; a delta lands only
after the critic gate (schema, lint, critic, replay) passes, and every applied delta is logged and revertable by ID."""

import json

import pytest

from k3code import skills
from k3code.learning import critic, skilldeltas
from k3code.learning.skilldeltas import Delta
from learn_helpers import FakeClock

SKILL = """---
name: release-notes
description: write release notes
---
# Release notes

## Steps
- [#aaaa0001] list the commits since the last tag
- [#aaaa0002] group them by type

## Pitfalls
- [#bbbb0001] never include merge commits
"""


class Spy:
    def __init__(self, result):
        self.result = result
        self.seen = []

    async def __call__(self, cand):
        self.seen.append(cand)
        return self.result


def gate(critic_result=(True, "ok"), replay_result=True):
    c, r = Spy(critic_result), Spy(replay_result)
    return critic.Gate(c, replay=r), c, r


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(skills, "BUNDLED_SKILLS", tmp_path / "bundled")
    (tmp_path / "bundled" / "shipped").mkdir(parents=True)
    (tmp_path / "bundled" / "shipped" / "SKILL.md").write_text(SKILL)
    d = tmp_path / "skills" / "release-notes"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(SKILL)
    return tmp_path / "skills"


def read(root):
    return (root / "release-notes" / "SKILL.md").read_text()


async def test_add_appends_to_the_section_with_a_fresh_id_and_keeps_the_rest_byte_for_byte(root):
    g, c, r = gate()
    out = await skilldeltas.apply_delta(
        root, "release-notes", Delta("add", section="Steps", text="link each PR"), g, clock=FakeClock()
    )
    assert out.applied and out.stage == "accepted" and out.entry_id and out.delta_id
    new = read(root)
    assert f"- [#{out.entry_id}] link each PR\n\n## Pitfalls" in new
    # everything else is untouched
    assert new.replace(f"- [#{out.entry_id}] link each PR\n", "") == SKILL
    assert len(c.seen) == 1 and len(r.seen) == 1


async def test_add_to_a_new_section_creates_it_at_the_end(root):
    out = await skilldeltas.apply_delta(
        root, "release-notes", Delta("add", section="Output", text="a markdown list"), gate()[0], clock=FakeClock()
    )
    assert out.applied
    assert read(root).endswith(f"\n## Output\n- [#{out.entry_id}] a markdown list\n")


async def test_replace_and_remove_target_an_entry_by_id(root):
    g = gate()[0]
    out = await skilldeltas.apply_delta(
        root, "release-notes", Delta("replace", entry_id="aaaa0002", text="group them by scope"), g, clock=FakeClock()
    )
    assert out.applied and "- [#aaaa0002] group them by scope\n" in read(root)
    out = await skilldeltas.apply_delta(
        root, "release-notes", Delta("remove", entry_id="bbbb0001"), g, clock=FakeClock()
    )
    assert out.applied and "bbbb0001" not in read(root) and "## Pitfalls" in read(root)


async def test_unknown_id_bad_op_multiline_text_and_noop_are_rejected_without_model_calls(root):
    g, c, r = gate()
    for bad in (
        Delta("replace", entry_id="ffff0000", text="x" * 30),
        Delta("remove", entry_id="ffff0000"),
        Delta("rewrite", text="x" * 30),
        Delta("add", section="Steps", text="two\nlines"),
        Delta("add", section="Steps", text="  "),
        Delta("replace", entry_id="aaaa0001", text="list the commits since the last tag"),
    ):
        out = await skilldeltas.apply_delta(root, "release-notes", bad, g, clock=FakeClock())
        assert not out.applied and out.stage == "delta"
    assert read(root) == SKILL and not c.seen and not r.seen
    assert skilldeltas.history(root) == []


@pytest.mark.parametrize(
    "critic_result,replay_result,stage", [((False, "vague"), True, "critic"), ((True, "ok"), False, "replay")]
)
async def test_a_failing_gate_leaves_the_file_and_the_log_untouched(root, critic_result, replay_result, stage):
    g, _, _ = gate(critic_result, replay_result)
    out = await skilldeltas.apply_delta(
        root, "release-notes", Delta("add", section="Steps", text="a sensible new step"), g, clock=FakeClock()
    )
    assert not out.applied and out.stage == stage
    assert read(root) == SKILL and skilldeltas.history(root) == []


async def test_the_gate_judges_the_result_and_sees_what_the_delta_does(root):
    g, c, _ = gate()
    await skilldeltas.apply_delta(
        root, "release-notes", Delta("replace", entry_id="aaaa0001", text="list commits and tags"), g, clock=FakeClock()
    )
    cand = c.seen[0]
    assert cand.kind == "skill" and cand.name == "release-notes"
    assert "list commits and tags" in cand.body and "list the commits since" not in cand.body
    assert "replace" in cand.desc and "aaaa0001" in cand.desc


async def test_a_secret_in_a_delta_is_stopped_by_the_lint_stage(root):
    out = await skilldeltas.apply_delta(
        root,
        "release-notes",
        Delta("add", section="Steps", text="use api_key=sk-abcdefghijklmnopqrstuvwxyz0123"),
        gate()[0],
        clock=FakeClock(),
    )
    assert not out.applied and out.stage == "lint" and read(root) == SKILL


async def test_a_critic_that_raises_is_a_rejection(root):
    async def boom(cand):
        raise RuntimeError("down")

    out = await skilldeltas.apply_delta(
        root,
        "release-notes",
        Delta("add", section="Steps", text="a sensible new step"),
        critic.Gate(boom),
        clock=FakeClock(),
    )
    assert not out.applied and out.stage == "critic" and read(root) == SKILL


async def test_bundled_skills_and_escaping_names_are_never_edited(root, tmp_path):
    g, c, _ = gate()
    shipped = tmp_path / "bundled"
    before = (shipped / "shipped" / "SKILL.md").read_text()
    d = Delta("add", section="Steps", text="a sensible new step")
    for r, name in (
        (shipped, "shipped"),
        (root, "../bundled/shipped"),
        (root, "nope"),
        (root, ".curator.json"),
        (root, "_archive"),
    ):
        out = await skilldeltas.apply_delta(r, name, d, g, clock=FakeClock())
        assert not out.applied and out.stage == "target"
    assert (shipped / "shipped" / "SKILL.md").read_text() == before and not c.seen


async def test_every_applied_delta_is_logged_and_the_log_is_private(root):
    clock = FakeClock()
    out = await skilldeltas.apply_delta(
        root, "release-notes", Delta("replace", entry_id="aaaa0002", text="group by scope"), gate()[0], clock=clock
    )
    (rec,) = skilldeltas.history(root)
    assert rec["type"] == "apply" and rec["delta"] == out.delta_id and rec["skill"] == "release-notes"
    assert (rec["op"], rec["entry"], rec["before"], rec["after"]) == (
        "replace",
        "aaaa0002",
        "group them by type",
        "group by scope",
    )
    assert rec["at"] == clock.t
    assert (root / ".deltas.jsonl").stat().st_mode & 0o777 == 0o600
    json.loads((root / ".deltas.jsonl").read_text().splitlines()[0])


async def test_revert_restores_each_op_exactly(root):
    g = gate()[0]
    ids = []
    for d in (
        Delta("add", section="Steps", text="link each PR"),
        Delta("replace", entry_id="aaaa0002", text="group by scope"),
        Delta("remove", entry_id="aaaa0001"),
    ):
        out = await skilldeltas.apply_delta(root, "release-notes", d, g, clock=FakeClock())
        assert out.applied
        ids.append(out.delta_id)
    assert read(root) != SKILL
    for did in reversed(ids):
        res = skilldeltas.revert(root, did, clock=FakeClock())
        assert res.applied, res.reason
    assert read(root) == SKILL
    assert [h["type"] for h in skilldeltas.history(root)] == ["apply"] * 3 + ["revert"] * 3


async def test_revert_of_a_removed_entry_goes_back_to_its_position_even_when_a_neighbour_moved(root):
    g = gate()[0]
    out = await skilldeltas.apply_delta(
        root, "release-notes", Delta("remove", entry_id="aaaa0002"), g, clock=FakeClock()
    )
    await skilldeltas.apply_delta(
        root, "release-notes", Delta("add", section="Steps", text="a later step"), g, clock=FakeClock()
    )
    assert skilldeltas.revert(root, out.delta_id, clock=FakeClock()).applied
    lines = [ln for ln in read(root).splitlines() if ln.startswith("- [#")]
    assert lines[:2] == ["- [#aaaa0001] list the commits since the last tag", "- [#aaaa0002] group them by type"]


async def test_revert_refuses_a_stale_double_or_unknown_delta(root):
    g = gate()[0]
    first = await skilldeltas.apply_delta(
        root, "release-notes", Delta("replace", entry_id="aaaa0001", text="first rewrite"), g, clock=FakeClock()
    )
    await skilldeltas.apply_delta(
        root, "release-notes", Delta("replace", entry_id="aaaa0001", text="second rewrite"), g, clock=FakeClock()
    )
    stale = skilldeltas.revert(root, first.delta_id, clock=FakeClock())
    assert not stale.applied and stale.stage == "conflict" and "second rewrite" in read(root)
    add = await skilldeltas.apply_delta(
        root, "release-notes", Delta("add", section="Steps", text="one more"), g, clock=FakeClock()
    )
    assert skilldeltas.revert(root, add.delta_id, clock=FakeClock()).applied
    again = skilldeltas.revert(root, add.delta_id, clock=FakeClock())
    assert not again.applied and again.stage == "reverted"
    assert skilldeltas.revert(root, "d-nope", clock=FakeClock()).stage == "unknown"


async def test_new_entry_ids_are_unique_even_for_identical_text_and_never_reuse_a_logged_id(root):
    g = gate()[0]
    d = Delta("add", section="Steps", text="same text")
    a = await skilldeltas.apply_delta(root, "release-notes", d, g, clock=FakeClock())
    b = await skilldeltas.apply_delta(root, "release-notes", d, g, clock=FakeClock())
    assert a.entry_id != b.entry_id and a.delta_id != b.delta_id
    skilldeltas.revert(root, b.delta_id, clock=FakeClock())
    c = await skilldeltas.apply_delta(root, "release-notes", d, g, clock=FakeClock())
    assert c.entry_id not in {a.entry_id, b.entry_id}


def test_assign_ids_marks_plain_bullets_once_and_is_stable():
    plain = "# T\n\n## Steps\n- one\n- two\n- [#abcd1234] kept\n\nprose\n"
    out = skilldeltas.assign_ids(plain, "t")
    ids = [e.entry_id for e in skilldeltas.parse_entries(out)]
    assert len(ids) == 3 and len(set(ids)) == 3 and ids[2] == "abcd1234"
    assert skilldeltas.assign_ids(out, "t") == out
    assert "prose\n" in out


def test_parse_deltas_takes_a_model_reply_and_drops_malformed_items():
    items = [{"op": "add", "section": "Steps", "text": "x y z"}, {"op": "remove", "id": "aaaa0001"}, {"op": 5}, "junk"]
    reply = "sure: " + json.dumps({"deltas": items})
    got = skilldeltas.parse_deltas(reply)
    assert got == [Delta("add", section="Steps", text="x y z"), Delta("remove", entry_id="aaaa0001")]
    assert skilldeltas.parse_deltas("no json") == [] and skilldeltas.parse_deltas('{"deltas": "x"}') == []


async def test_apply_deltas_runs_each_through_the_gate_and_reports_each(root):
    c = Spy((True, "ok"))
    calls = {"n": 0}

    async def replay(cand):
        calls["n"] += 1
        return calls["n"] != 2  # the second delta fails the replay

    g = critic.Gate(c, replay=replay)
    outs = await skilldeltas.apply_deltas(
        root,
        "release-notes",
        [
            Delta("add", section="Steps", text="step three"),
            Delta("add", section="Steps", text="step four"),
            Delta("remove", entry_id="bbbb0001"),
        ],
        g,
        clock=FakeClock(),
    )
    assert [o.applied for o in outs] == [True, False, True]
    assert "step three" in read(root) and "step four" not in read(root) and "bbbb0001" not in read(root)
