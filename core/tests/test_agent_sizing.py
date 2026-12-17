"""Sizing: plan steps -> independent units -> packed subtasks (pure functions, no model)."""

from __future__ import annotations

from k3code.autonomy.sizing import group_steps, pack, top_level_steps, unit_text


def plan(steps: str) -> str:
    return f"## Goal\nx\n## Steps\n{steps}\n## Files\nnone\n## Risks\nnone\n## Verification\nrun\n## Estimate\nlarge"


def units(steps: str) -> list[str]:
    return [unit_text(u) for u in group_steps(top_level_steps(plan(steps)))]


def test_only_top_level_steps_count_and_parallel_marks_are_stripped():
    text = (
        "1. add the parser (parallel)\n   - handle commas\n   - handle quotes\n"
        "2. wire it up\n   - call it from main\n3. docs"
    )
    steps = top_level_steps(plan(text))
    assert [s.title for s in steps] == ["add the parser", "wire it up", "docs"]
    assert [s.parallel for s in steps] == [True, False, False]


def test_bullets_and_numbers_both_count_and_a_plan_without_steps_has_none():
    assert [s.title for s in top_level_steps(plan("- one\n- two"))] == ["one", "two"]
    assert top_level_steps("just prose") == []
    assert top_level_steps(plan("")) == []


def test_unmarked_steps_that_touch_different_files_stay_separate():
    assert units("1. edit core/a.py\n2. edit core/b.py\n3. update docs/guide.md") == [
        "edit core/a.py",
        "edit core/b.py",
        "update docs/guide.md",
    ]


def test_steps_that_name_the_same_file_or_say_after_step_n_join():
    assert units("1. change core/a.py\n2. test core/a.py\n3. edit core/c.py") == [
        "change core/a.py; then test core/a.py (in this order)",
        "edit core/c.py",
    ]
    assert units("1. create the schema\n2. migrate rows after step 1\n3. update docs") == [
        "create the schema; then migrate rows after step 1 (in this order)",
        "update docs",
    ]


def test_with_marks_each_marked_step_is_a_unit_and_the_rest_is_one_chain():
    got = units("1. build A (parallel)\n2. build B (parallel)\n3. glue A and B\n4. run the checks")
    assert got == ["build A", "build B", "glue A and B; then run the checks (in this order)"]


def test_a_marked_step_that_waits_for_an_unmarked_one_joins_its_chain():
    got = units("1. setup\n2. build A (parallel) after step 1\n3. build B (parallel)")
    assert got == ["setup; then build A after step 1 (in this order)", "build B"]


def test_pack_joins_contiguous_units_and_drops_none():
    assert pack(["a", "b", "c"], 3) == ["a", "b", "c"]
    assert pack(["a", "b", "c", "d", "e"], 3) == [
        "a; then b (in this order)",
        "c; then d (in this order)",
        "e",
    ]
    assert pack(["a"], 3) == ["a"]
    assert pack(["a", "b"], 0) == []
    # more units than slots: every unit is still in exactly one subtask
    packed = pack([f"u{i}" for i in range(8)], 3)
    assert len(packed) == 3 and all(f"u{i}" in " ".join(packed) for i in range(8))
