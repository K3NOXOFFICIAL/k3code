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
