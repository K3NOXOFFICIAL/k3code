"""A planning turn and a sub-agent get the base prompt without the lines they cannot or must not follow."""

from __future__ import annotations

import pytest

from k3code import prompting
from k3code.config import Settings
from k3code.prompting import base_prompt, plan_base, split_tool_use, subagent_system_prompt
from test_autonomy_gateway import EXECUTOR, PLANNER, make, run_turn, start, verdict


def child(tmp_path, base: str) -> str:
    return subagent_system_prompt(
        base, name="worker", description="job", body="BODY", tools={"read", "todo"}, cwd=tmp_path, config=Settings()
    )


@pytest.mark.parametrize("start_of_item", [*prompting._PLAN_DROPS, *prompting._SUBAGENT_DROPS])
def test_each_drop_pattern_matches_one_item_of_the_base_prompt(start_of_item):
    # a reworded system.md must not quietly bring a dropped line back
    head, _ = split_tool_use(base_prompt())
    gone = set(head.split("\n")) - set(prompting.drop_items(head, (start_of_item,)).split("\n"))
    assert len([ln for ln in gone if start_of_item in ln]) == 1


def test_the_tips_pattern_matches_one_sentence_of_the_base_prompt():
    (sentence,) = prompting._TIPS_SENTENCE.findall(base_prompt())
    assert sentence.startswith(" Then at most 3 one-line `Tips:`") and sentence.endswith("asks for brevity.")


def test_a_planning_turn_is_not_told_to_write_or_to_finish():
    base, plan = base_prompt(), plan_base(base_prompt())
    for line in (
        "**Finish the task.**",
        "Execute: read, change",
        "Change files with `edit`",
        "Prefer one `bash` command",
    ):
        assert line in base and line not in plan, line
    assert "Find code with `grep`/`glob`" in plan and "**Do exactly what was asked.**" in plan
    steps = [ln[:2] for ln in plan.split("\n") if ln[:1].isdigit()]
    assert steps == ["1.", "2.", "3."]  # no gap where the step was


async def test_plan_first_plans_with_the_plan_base(tmp_path, monkeypatch):
    server = make(tmp_path, monkeypatch, [verdict("medium"), *PLANNER, *EXECUTOR], autonomy={"proposals": False})
    try:
        await start(server, tmp_path)
        await run_turn(server, "add a --verbose flag to the CLI")
        calls = [c["text"] for p in server.providers for c in p.log]
        planner = next(t for t in calls if "PLANNING mode" in t)
        executor = next(t for t in calls if "Approved plan" in t)
        assert "**Finish the task.**" in executor
        assert "**Finish the task.**" not in planner and "Change files with `edit`" not in planner
    finally:
        await server.close()


def test_a_sub_agent_has_no_plan_step_and_no_tips_footer(tmp_path):
    base, text = base_prompt(), child(tmp_path, base_prompt())
    assert "2. For more than two steps" in base and "`Tips:`" in base
    assert "write the plan down" not in text and "Tips:`" not in text
    assert "2. Execute:" in text and "3. Report briefly" in text
    assert "A last line your instructions require (such as `VERDICT:`) stays last." in text
