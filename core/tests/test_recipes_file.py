"""Recipe files (``k3code recipe``): parsing, validation, parameter binding, discovery and the headless run."""

from __future__ import annotations

import textwrap
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from k3code import cli as cli_mod
from k3code import recipes_file as rf
from k3code import trust

GOOD = """\
title: Review
description: Review a file
prompt: "Review {{ target }} at {{level}} ({{ mode }}) on {{ day }}: {{ body }} strict={{ strict }}"
parameters:
  - {key: target, input_type: string, requirement: required, description: what}
  - {key: level, input_type: number, requirement: optional, default: 3}
  - {key: mode, input_type: select, requirement: optional, default: fast, options: [fast, deep]}
  - {key: day, input_type: date, requirement: optional, default: "2026-12-21"}
  - {key: body, input_type: file, requirement: required}
  - {key: strict, input_type: boolean, requirement: optional, default: false}
settings: {max_turns: 4, tier: cheap}
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("K3CODE_HOME", str(home / ".k3code"))
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.chdir(proj)
    return SimpleNamespace(home=home / ".k3code", proj=proj, tmp=tmp_path)


def _write(directory, name, text):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.yaml"
    path.write_text(textwrap.dedent(text))
    return path


def _parse(text):
    import yaml

    return rf.parse(yaml.safe_load(textwrap.dedent(text)), name="t")


def _problems(text):
    with pytest.raises(rf.RecipeError) as exc:
        _parse(text)
    return "\n".join(exc.value.problems)


BASE = "title: T\ndescription: D\nprompt: P\n"


def test_valid_recipe_round_trip(env):
    body = env.tmp / "body.txt"
    body.write_text("CONTENT")
    recipe = rf.load(_write(env.tmp, "review", GOOD))
    assert (recipe.name, recipe.title, recipe.max_turns, recipe.tier) == ("review", "Review", 4, "cheap")
    assert [p.key for p in recipe.params] == ["target", "level", "mode", "day", "body", "strict"]
    values = rf.bind(recipe, {"target": "a.py", "body": str(body)})
    assert rf.render(recipe, values) == "Review a.py at 3 (fast) on 2026-12-21: CONTENT strict=false"


@pytest.mark.parametrize("field", ["title", "description", "prompt"])
def test_missing_required_field(field):
    text = "".join(line + "\n" for line in BASE.splitlines() if not line.startswith(field))
    assert f"missing {field}" in _problems(text)


def test_unknown_top_level_key_is_named():
    assert "unknown key 'colour'" in _problems(BASE + "colour: red\n")


def test_instructions_is_not_supported():
    assert "unknown key 'instructions'" in _problems(BASE + "instructions: be nice\n")


@pytest.mark.parametrize("key", ["permission", "permissions", "provider", "api_key", "allow", "sandbox"])
def test_forbidden_key_top_level(key):
    assert f"forbidden key {key!r}" in _problems(BASE + f"{key}: x\n")


@pytest.mark.parametrize("key", ["permission", "permissions", "provider", "api_key", "allow", "sandbox"])
def test_forbidden_key_in_settings(key):
    assert f"settings: forbidden key {key!r}" in _problems(BASE + f"settings: {{{key}: x}}\n")


def test_unknown_settings_key_and_bad_tier():
    out = _problems(BASE + "settings: {colour: red, tier: huge, max_turns: -1}\n")
    assert "settings: unknown key 'colour'" in out
    assert "tier 'huge'" in out
    assert "max_turns must be" in out


def test_bad_input_type():
    assert "input_type 'blob'" in _problems(BASE + "parameters: [{key: a, input_type: blob}]\n")


def test_bad_requirement():
    assert "requirement 'maybe'" in _problems(BASE + "parameters: [{key: a, requirement: maybe}]\n")


def test_select_without_options():
    assert "needs options" in _problems(BASE + "parameters: [{key: a, input_type: select}]\n")


def test_optional_without_default():
    assert "optional parameter needs a default" in _problems(BASE + "parameters: [{key: a, requirement: optional}]\n")


def test_file_param_cannot_have_default():
    out = _problems(BASE + "parameters: [{key: a, input_type: file, default: /home/me/.ssh/id_rsa}]\n")
    assert "file parameter cannot have a default" in out


def test_unknown_placeholder():
    text = "title: T\ndescription: D\nprompt: 'hi {{ who }} {{x}}'\nparameters: [{key: who}]\n"
    out = _problems(text)
    assert "unknown placeholder {{ x }}" in out
    assert "who" not in out


def test_duplicate_param_keys():
    assert "parameter a: duplicate key" in _problems(BASE + "parameters: [{key: a}, {key: a}]\n")


def test_unknown_param_field():
    assert "parameter a: unknown key 'kind'" in _problems(BASE + "parameters: [{key: a, kind: x}]\n")


def test_every_problem_listed():
    out = _problems("colour: red\nparameters: [{key: a, input_type: select}]\n")
    assert out.count("\n") >= 4


def test_bad_default_for_type():
    assert "not a number" in _problems(BASE + "parameters: [{key: a, input_type: number, default: x}]\n")


@pytest.mark.parametrize(
    ("kind", "good", "bad"),
    [
        ("number", ["3", "-1.5", "1e3"], ["x", "nan", "inf", ""]),
        ("boolean", ["true", "false"], ["True", "yes", "1"]),
        ("date", ["2026-12-21", "2024-02-29"], ["2026-13-01", "20261221", "2023-02-29", "today"]),
        ("string", ["anything", ""], []),
    ],
)
def test_type_parsing(kind, good, bad):
    param = rf.Param("a", kind)
    assert all(rf.check_value(param, v) is None for v in good)
    assert all(rf.check_value(param, v) for v in bad)


def test_select_value_must_be_an_option():
    param = rf.Param("a", "select", options=("x", "y"))
    assert rf.check_value(param, "x") is None
    assert "not one of x, y" in rf.check_value(param, "z")


def _recipe(prompt, *params):
    return rf.Recipe(name="t", path=None, source="path", title="T", description="D", prompt=prompt, params=params)


def test_substitution_is_single_pass():
    recipe = _recipe("{{ a }}/{{ b }}", rf.Param("a"), rf.Param("b"))
    assert rf.render(recipe, rf.bind(recipe, {"a": "{{ b }}", "b": "B"})) == "{{ b }}/B"


def test_unknown_and_missing_params():
    recipe = _recipe("{{ a }}{{ b }}", rf.Param("a"), rf.Param("b"))
    with pytest.raises(rf.RecipeError) as exc:
        rf.bind(recipe, {"zzz": "1"})
    out = str(exc.value)
    assert "--param zzz: the recipe has no such parameter" in out
    assert "missing required parameters: a, b" in out


def test_param_args_parsing():
    assert rf.parse_param_args(["a=1", "b=x=y"]) == {"a": "1", "b": "x=y"}
    with pytest.raises(rf.RecipeError):
        rf.parse_param_args(["a"])
    with pytest.raises(rf.RecipeError):
        rf.parse_param_args(["a=1", "a=2"])


def test_file_param_content_and_cap(tmp_path):
    recipe = _recipe("{{ f }}", rf.Param("f", "file"))
    small = tmp_path / "s.txt"
    small.write_text("hello {{ f }}")
    assert rf.render(recipe, rf.bind(recipe, {"f": str(small)})) == "hello {{ f }}"
    big = tmp_path / "b.txt"
    big.write_bytes(b"x" * (rf.FILE_CAP + 1))
    with pytest.raises(rf.RecipeError, match="larger than"):
        rf.bind(recipe, {"f": str(big)})
    with pytest.raises(rf.RecipeError, match="cannot read"):
        rf.bind(recipe, {"f": str(tmp_path / "nope")})


def test_user_prompt_asks_or_fails():
    recipe = _recipe("{{ a }}", rf.Param("a", requirement="user_prompt"))
    assert rf.bind(recipe, {}, ask=lambda p: "typed") == {"a": "typed"}
    with pytest.raises(rf.RecipeError, match="cannot ask"):
        rf.bind(recipe, {})


def test_project_recipes_need_trust(env):
    _write(env.proj / ".k3code" / "recipes", "proj", BASE)
    assert "proj" not in rf.discover(env.proj)
    trust.record(env.proj, trusted=True)
    assert rf.discover(env.proj)["proj"][1] == "project"


def test_user_recipe_wins_over_project(env):
    _write(env.proj / ".k3code" / "recipes", "same", "title: Project\ndescription: D\nprompt: P\n")
    _write(env.home / "recipes", "same", "title: User\ndescription: D\nprompt: P\n")
    trust.record(env.proj, trusted=True)
    recipe = rf.resolve("same", env.proj)
    assert (recipe.title, recipe.source) == ("User", "user")


def test_cli_list_validate_explain(env):
    _write(env.home / "recipes", "good", GOOD)
    _write(env.home / "recipes", "bad", "colour: red\n")
    runner = CliRunner()
    out = runner.invoke(cli_mod.cli, ["recipe", "list"]).output
    assert "good\tReview\tuser" in out
    assert "bad\t(invalid" in out
    res = runner.invoke(cli_mod.cli, ["recipe", "validate", "bad"])
    assert res.exit_code == 1
    assert "unknown key 'colour'" in res.output
    assert "missing title" in res.output
    assert runner.invoke(cli_mod.cli, ["recipe", "validate", "good"]).exit_code == 0
    res = runner.invoke(cli_mod.cli, ["recipe", "explain", "good"])
    assert res.exit_code == 0
    assert "select" in res.output
    assert "fast,deep" in res.output


@pytest.fixture
def fake_run(env, monkeypatch):
    calls = []

    async def fake(prompt, **kw):
        calls.append((prompt, kw))
        return calls_result[0]

    calls_result = [{"text": "done"}]
    monkeypatch.setattr(cli_mod, "_run_headless", fake)
    config = SimpleNamespace(providers=[object()], headless_permission=None, permission_mode="ask", max_turns=0)
    monkeypatch.setattr("k3code.config.load_config", lambda project_dir=None: config)
    _write(env.home / "recipes", "hello", GOOD.replace("{{ body }}", "x").replace("- {key: body,", "#"))
    return SimpleNamespace(calls=calls, result=calls_result, config=config)


def test_render_runs_nothing(fake_run):
    res = CliRunner().invoke(cli_mod.cli, ["recipe", "render", "hello", "--param", "target=a.py"])
    assert res.exit_code == 0, res.output
    assert "Review a.py at 3 (fast)" in res.output
    assert fake_run.calls == []


def test_run_calls_headless_once_and_forwards_exit(fake_run):
    runner = CliRunner()
    res = runner.invoke(cli_mod.cli, ["recipe", "run", "hello", "--param", "target=a.py"])
    assert res.exit_code == 0, res.output
    assert len(fake_run.calls) == 1
    prompt, kw = fake_run.calls[0]
    assert prompt.startswith("Review a.py at 3")
    assert kw["model"] == "cheap"
    assert fake_run.config.max_turns == 4
    fake_run.result[0] = {"error": "gave_up", "message": "offline"}
    assert runner.invoke(cli_mod.cli, ["recipe", "run", "hello", "--param", "target=a"]).exit_code == 75
    fake_run.result[0] = {"error": "boom"}
    assert runner.invoke(cli_mod.cli, ["recipe", "run", "hello", "-m", "main", "--param", "target=a"]).exit_code == 1
    assert fake_run.calls[-1][1]["model"] == "main"


def test_run_refuses_bad_params_without_running(fake_run):
    res = CliRunner().invoke(cli_mod.cli, ["recipe", "run", "hello", "--param", "nope=1"])
    assert res.exit_code == 1
    assert "no such parameter" in res.output
    assert "missing required parameters: target" in res.output
    assert fake_run.calls == []
