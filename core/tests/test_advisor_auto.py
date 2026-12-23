"""The automatic advisor: ``auto`` resolves to the strong tier only when it is not the main model itself."""

from __future__ import annotations

from types import SimpleNamespace

from k3code.autonomy import advisor


def _config(*, main: str, strong: str, advisor_setting: str | None = None):
    provider = SimpleNamespace(name="p", models={"default": main}, tiers={"strong": [strong]}, descriptions={})
    autonomy = {} if advisor_setting is None else {"advisor": advisor_setting}
    return SimpleNamespace(
        providers=[provider], default_model="default", default_provider="", task_tiers={}, autonomy=autonomy
    )


def test_auto_is_the_strong_tier_when_it_differs_from_the_main_model():
    config = _config(main="m-main", strong="m-strong")
    assert advisor.effective_advisor(config, None, "default") == advisor.STRONG


def test_auto_is_off_when_the_strong_tier_is_the_main_model():
    config = _config(main="m-same", strong="m-same")
    assert advisor.effective_advisor(config, None, "default") == ""


def test_an_explicit_off_beats_auto_in_config_and_in_the_session():
    config = _config(main="m-main", strong="m-strong", advisor_setting="")
    assert advisor.effective_advisor(config, None, "default") == ""
    on = _config(main="m-main", strong="m-strong")
    assert advisor.effective_advisor(on, {advisor.META_KEY: ""}, "default") == ""


def test_a_session_choice_of_strong_ignores_the_same_model_check():
    config = _config(main="m-same", strong="m-same")
    assert advisor.effective_advisor(config, {advisor.META_KEY: advisor.STRONG}, "default") == advisor.STRONG


def test_the_tool_question_is_optional():
    assert "required" not in advisor.TOOL_SPEC.parameters


def _tool(content: str, name: str = "bash") -> dict:
    return {"role": "tool", "name": name, "content": content}


def test_the_advisor_tool_gets_the_whole_conversation_under_its_budget():
    messages = [
        {"role": "system", "content": "SYSTEM PROMPT"},
        {"role": "user", "content": "u" * 5000},
        {"role": "assistant", "content": "", "tool_calls": [{"name": "write", "arguments": {"body": "w" * 3000}}]},
        _tool("r" * 3000),
    ]
    text = advisor.budgeted_transcript(messages, 100_000)
    assert "SYSTEM PROMPT" not in text and "cut]" not in text
    # the tool result names the tool it answers (no generic "tool:" role prefix inside): "tool bash: …"
    assert "u" * 5000 in text and "w" * 3000 in text and "tool bash: " + "r" * 3000 in text


def test_one_huge_tool_result_is_capped():
    text = advisor.budgeted_transcript([_tool("r" * 50_000)], 100_000)
    assert "r" * advisor.RESULT_CAP_CHARS + " [... 30000 chars cut]" in text and "r" * 20_001 not in text


def test_over_budget_the_oldest_tool_results_are_cut_first():
    messages = [_tool("a" * 8000), {"role": "user", "content": "go on"}, _tool("b" * 8000)]
    text = advisor.budgeted_transcript(messages, 3000)  # ~16k bytes is ~4000 tokens: one result must shrink
    assert "a" * advisor.SHORT_RESULT_CHARS + " [... 7700 chars cut]" in text
    assert "b" * 8000 in text and "go on" in text


def test_no_transcript_when_even_cut_results_do_not_fit():
    assert advisor.budgeted_transcript([{"role": "user", "content": "u" * 8000}, _tool("b" * 8000)], 100) is None


def test_the_compaction_transcript_keeps_its_caps():
    text = advisor.transcript_text([{"role": "user", "content": "u" * 5000}])
    assert text == "user: " + "u" * 1500


def test_a_tool_result_line_names_the_tool_not_the_generic_role_prefix():
    """A tool result must read "tool <name>: …", not "tool <name>: tool: …": the generic role prefix inside the
    named line is noise to the summarizer. A tool message with no call carries its name once."""
    text = advisor.transcript_text([_tool("the result", name="bash")])
    assert text == "tool bash: the result"
    assert "tool bash: tool:" not in text
    # a tool message without a name keeps the generic role prefix (no name to use)
    text2 = advisor.transcript_text([{"role": "tool", "content": "res"}])
    assert text2 == "tool: res"
