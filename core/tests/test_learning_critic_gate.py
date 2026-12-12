"""The review step's gate: schema and lint, an injectable cheap critic, then a replay hook; risky config changes
are re-confirmed; a rejected candidate costs no replay."""

import json

from k3code.autonomy.proposals import ProposalStore
from k3code.learning import critic, review
from k3code.routing.tiers import TaskKind, Tier, tier_for
from learn_helpers import FakeCaller

GOOD = critic.Candidate(
    kind="skill", name="release-notes", desc="write release notes", body="1. list commits\n2. group them"
)
SKILL_REPLY = json.dumps(
    {"skills": [{"name": "release-notes", "description": "d", "body": "1. list commits\n2. group them"}]}
)


def convo(n):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"} for i in range(n * 2)]


class Spy:
    """Counts calls; answers with ``result``."""

    def __init__(self, result):
        self.result = result
        self.seen = []

    async def __call__(self, cand):
        self.seen.append(cand)
        return self.result


def gate(critic_result=(True, "ok"), replay_result=True, confirm_result=True, *, replay=True, confirm=True):
    c, r, k = Spy(critic_result), Spy(replay_result), Spy(confirm_result)
    return critic.Gate(c, replay=r if replay else None, confirm=k if confirm else None), c, r, k


async def test_good_skill_passes_every_stage_in_order():
    g, c, r, _ = gate()
    v = await g.check(GOOD)
    assert v.accepted and v.stage == "accepted"
    assert len(c.seen) == 1 and len(r.seen) == 1


async def test_schema_rejects_bad_name_and_empty_body_without_model_or_replay():
    g, c, r, _ = gate()
    for bad in (
        critic.Candidate(kind="skill", name="Bad Name", desc="d", body="1. a\n2. b step"),
        critic.Candidate(kind="skill", name="ok-name", desc="d", body="   "),
        critic.Candidate(kind="nonsense", name="x", desc="d", body="1. a\n2. b step"),
    ):
        v = await g.check(bad)
        assert not v.accepted and v.stage == "schema"
    assert not c.seen and not r.seen


async def test_lint_rejects_secret_frontmatter_and_oversize_before_the_critic():
    g, c, r, _ = gate()
    base = {"kind": "skill", "name": "ok-name", "desc": "d"}
    for body in ("1. export api_key=hunter2hunter2 then run\n2. go", "---\nname: x\n---\n1. a\n2. b step", "x" * 9000):
        v = await g.check(critic.Candidate(body=body, **base))
        assert not v.accepted and v.stage == "lint", body[:20]
    assert not c.seen and not r.seen


async def test_critic_rejection_stops_and_costs_no_replay():
    g, c, r, _ = gate(critic_result=(False, "vague"))
    v = await g.check(GOOD)
    assert not v.accepted and v.stage == "critic" and v.reason == "vague"
    assert len(c.seen) == 1 and not r.seen


async def test_a_critic_that_raises_rejects():
    async def boom(cand):
        raise RuntimeError("provider down")

    r = Spy(True)
    v = await critic.Gate(boom, replay=r).check(GOOD)
    assert not v.accepted and v.stage == "critic" and not r.seen


async def test_replay_rejection_is_final():
    g, _, r, _ = gate(replay_result=False)
    v = await g.check(GOOD)
    assert not v.accepted and v.stage == "replay" and len(r.seen) == 1


async def test_no_replay_hook_means_the_critic_decides():
    g, *_ = gate(replay=False)
    assert (await g.check(GOOD)).accepted


def cfg(patch):
    return critic.Candidate(kind="config", name="cfg", desc="why", patch=patch)


async def test_safe_config_needs_no_confirmation():
    g, _, r, k = gate()
    v = await g.check(cfg({"context": {"tool_output_chars": 6000}}))
    assert v.accepted and len(r.seen) == 1 and not k.seen


async def test_risky_config_is_reconfirmed_after_replay():
    g, _, r, k = gate()
    v = await g.check(cfg({"permission_mode": "plan"}))
    assert v.accepted and v.confirmed and len(r.seen) == 1 and len(k.seen) == 1


async def test_risky_config_declined_or_unconfirmable_is_rejected():
    g, *_ = gate(confirm_result=False)
    v = await g.check(cfg({"autonomy": {"gate_modes": ["plan"]}}))
    assert not v.accepted and v.stage == "confirm"
    g2, *_ = gate(confirm=False)  # nobody to ask: never silently applied
    v2 = await g2.check(cfg({"hooks": {}}))
    assert not v2.accepted and v2.stage == "confirm"


async def test_invalid_or_unsafe_config_rejected_before_critic():
    g, c, r, _ = gate()
    assert (await g.check(cfg({"no_such_key": 1}))).stage == "lint"  # check_patch knows the schema's keys
    assert (await g.check(cfg({}))).stage == "schema"
    assert (await g.check(cfg({"max_turns": "many"}))).stage == "schema"
    unsafe = await g.check(cfg({"permission_mode": "yolo"}))
    assert not unsafe.accepted and unsafe.stage == "lint"
    assert not c.seen and not r.seen


def test_critic_uses_the_cheap_tier():
    assert tier_for(critic.CRITIC_KIND) is Tier.CHEAP and critic.CRITIC_KIND is TaskKind.CLASSIFICATION


async def test_model_critic_parses_verdicts_and_fails_closed():
    ok = FakeCaller('{"verdict": "accept", "reason": "clear"}')
    assert await critic.model_critic(ok)(GOOD) == (True, "clear")
    assert "release-notes" in ok.calls[0][1].content
    no = FakeCaller('noise {"verdict": "reject", "reason": "too vague"} noise')
    assert await critic.model_critic(no)(GOOD) == (False, "too vague")
    for junk in ("", "yes", '{"verdict": "maybe"}', '{"reason": "x"}'):
        accepted, _ = await critic.model_critic(FakeCaller(junk))(GOOD)
        assert accepted is False


async def test_review_session_drops_candidates_the_gate_rejects(tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    (tmp_path / "repo").mkdir()
    g, c, r, _ = gate(critic_result=(False, "meh"))
    out = await review.review_session(
        FakeCaller(SKILL_REPLY), convo(8), store=ProposalStore(tmp_path), cwd=tmp_path / "repo", gate=g
    )
    assert out["proposals"] == [] and out["drafts"] == [] and len(c.seen) == 1 and not r.seen
    assert not (tmp_path / "home" / "skills" / "_drafts" / "release-notes").exists()


async def test_review_session_keeps_candidates_the_gate_accepts(tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    (tmp_path / "repo").mkdir()
    g, c, r, _ = gate()
    out = await review.review_session(
        FakeCaller(SKILL_REPLY), convo(8), store=ProposalStore(tmp_path), cwd=tmp_path / "repo", gate=g
    )
    assert len(out["proposals"]) == 1 and len(r.seen) == 1
