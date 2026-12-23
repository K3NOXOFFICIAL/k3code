"""The skills section stays small however many skills are installed: above the cap only the ones worth naming (pinned,
of the project's stack, recently used) are listed, and no more than the cap; the rest are found by query."""

import time

from k3code import skills
from k3code.learning import projectstate
from k3code.learning.curator import record_use
from k3code.prompting import tokens_of
from k3code.skills import PROMPT_LIMIT, search, skills_prompt

N_SKILLS = 85
#: 30 lines of name + a 90-char description is about 860 tokens; listing all 85 in full would be about 9k.
BUDGET_TOKENS = 1200


def _install(root, n):
    for i in range(n):
        d = root / f"skill-{i:03d}"
        d.mkdir(parents=True)
        desc = f"Use for topic{i} work. " + "Long description text that goes on and on. " * 8
        (d / "SKILL.md").write_text(f"---\nname: skill-{i:03d}\ndescription: {desc}\n---\nBody {i}\n")


def test_skills_section_stays_under_budget_with_many_skills(tmp_path, monkeypatch):
    monkeypatch.setattr(skills, "BUNDLED_SKILLS", tmp_path / "no-bundled")  # shipped skills are not under test here
    roots = tmp_path / "skills"
    _install(roots, N_SKILLS)
    for i in range(PROMPT_LIMIT + 10):  # more recently used skills than the cap
        record_use(f"skill-{i:03d}")

    prompt = skills_prompt(str(tmp_path), [str(roots)])

    listed = [line for line in prompt.splitlines() if line.startswith("- skill-")]
    assert len(listed) == PROMPT_LIMIT
    assert f"…and {N_SKILLS - PROMPT_LIMIT} more" in prompt
    assert tokens_of(prompt) <= BUDGET_TOKENS


def test_an_unlisted_skill_is_found_by_query(tmp_path):
    roots = tmp_path / "skills"
    _install(roots, N_SKILLS)
    prompt = skills_prompt(str(tmp_path), [str(roots)])
    unlisted = next(f"skill-{i:03d}" for i in range(N_SKILLS) if f"- skill-{i:03d}:" not in prompt)

    hits = search(f"topic{int(unlisted[-3:])}", str(tmp_path), [str(roots)], limit=1)

    assert [s.name for s in hits] == [unlisted]


def _named(prompt):
    return [line[2:].split(":")[0] for line in prompt.splitlines() if line.startswith("- skill-")]


def test_above_the_cap_only_pinned_stack_and_recently_used_skills_are_named(tmp_path, monkeypatch):
    monkeypatch.setattr(skills, "BUNDLED_SKILLS", tmp_path / "no-bundled")
    roots = tmp_path / "skills"
    _install(roots, PROMPT_LIMIT + 5)
    assert _named(skills_prompt(str(tmp_path), [str(roots)])) == []  # nothing is known: no filler by the alphabet

    state = {"accepted": {"skills": ["skill-031"]}, "stacks": [{"id": "demo"}]}
    monkeypatch.setattr(projectstate, "load", lambda cwd: state)
    monkeypatch.setattr("k3code.learning.recipes.keywords_for", lambda ids: {"kw"} if ids == {"demo"} else set())
    monkeypatch.setattr("k3code.learning.recipes.skill_score", lambda name, desc, kw: 2 * (name == "skill-020"))
    record_use("skill-033")
    record_use("skill-034", clock=lambda: time.time() - (skills.RECENT_USE_DAYS + 1) * 86400)

    prompt = skills_prompt(str(tmp_path), [str(roots)])

    assert _named(prompt) == ["skill-020", "skill-031", "skill-033"]
    assert f"…and {PROMPT_LIMIT + 2} more; use `skill` with a `query`" in prompt


def test_up_to_the_cap_every_skill_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr(skills, "BUNDLED_SKILLS", tmp_path / "no-bundled")
    roots = tmp_path / "skills"
    _install(roots, PROMPT_LIMIT)
    prompt = skills_prompt(str(tmp_path), [str(roots)])
    assert len(_named(prompt)) == PROMPT_LIMIT and "more; use" not in prompt
