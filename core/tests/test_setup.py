from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from click.testing import CliRunner

from k3code.cli import cli
from k3code.setup import state as st
from k3code.setup.prompter import AnswerPrompter
from k3code.setup.steps import STEP_NAMES, build_config
from k3code.setup.wizard import run_setup

ANSWERS = {
    "welcome": {"mode": "fresh"},
    "about": {"name": "tester", "language": "de", "experience": "expert", "verbosity": "terse"},
    "system": {"confirm": True},
    "usage": {"primary": "ops", "languages": [], "frameworks": []},
    "providers": {
        "entries": [
            {
                "preset": "omniroute",
                "name": "gw",
                "base_url": "http://127.0.0.1:9/v1",
                "api_key_env": "OMNIROUTE_API_KEY",
                "api_key": "sk-SECRET-1",
            },
            {"preset": "anthropic", "api_key": "sk-ant-SECRET-2"},
        ],
        "test": False,
    },
    "tiers": {"main": "m-main", "strong": "m-strong", "cheap": "m-cheap", "fast": "m-fast"},
    "permissions": {"mode": "ask", "extra_hardline": ["ssh \\S+ systemctl"]},
    "integrations": {
        "mcp": [{"name": "docs", "url": "http://127.0.0.1:9/mcp"}],
        "mem0_url": "",
        "skills_roots": ["/opt/skills"],
        "searxng_url": "",
    },
    "theme": {"theme": "midnight", "focus_mode": True, "keymap": "tuios"},
    "service": {"install": False},
}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / ".k3code"))
    monkeypatch.setenv("K3CODE_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    for k in ("OMNIROUTE_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    return tmp_path


def test_non_interactive_writes_config_and_env(env: Path) -> None:
    answers = env / "answers.yaml"
    answers.write_text(yaml.safe_dump(ANSWERS))
    r = CliRunner().invoke(cli, ["setup", "--non-interactive", "--answers", str(answers), "--no-probe"])
    assert r.exit_code == 0, r.output
    cfg_text = (env / ".k3code" / "config.yaml").read_text()
    assert "SECRET" not in cfg_text  # config only references env var names
    cfg = yaml.safe_load(cfg_text)
    assert [p["api_key_env"] for p in cfg["providers"]] == ["OMNIROUTE_API_KEY", "ANTHROPIC_API_KEY"]
    assert cfg["providers"][0]["models"] == {
        "default": "m-main",
        "strong": "m-strong",
        "cheap": "m-cheap",
        "fast": "m-fast",
    }
    assert cfg["permission_mode"] == "ask" and cfg["output_style"] == "concise"
    assert cfg["autonomy"] == {"plan_first": True, "fanout": {"max_parallel": 2}}
    assert cfg["display"] == {"theme": "midnight", "focus_mode": True}
    assert cfg["panes"]["keymap"] == "tuios"
    assert cfg["permissions"]["hardline"] == ["ssh \\S+ systemctl"]
    assert cfg["mcp"]["servers"]["docs"] == {"url": "http://127.0.0.1:9/mcp"}
    env_file = env / ".config" / "k3code" / "env"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert st.read_env_file(env_file) == {"OMNIROUTE_API_KEY": "sk-SECRET-1", "ANTHROPIC_API_KEY": "sk-ant-SECRET-2"}
    # secrets must not leak anywhere else under the k3code home
    for f in (env / ".k3code").rglob("*"):
        if f.is_file():
            assert "SECRET" not in f.read_text(errors="ignore"), f
    user_md = (env / ".k3code" / "memory" / "USER.md").read_text()
    assert "tester" in user_md and "de" in user_md
    assert st.load_state().get("done")


class _Interrupt(AnswerPrompter):
    """Simulates a kill right when the providers step asks its first live question."""

    def confirm(self, key: str, message: str, default: bool = True) -> bool:
        if key == "providers.test":
            raise KeyboardInterrupt
        return super().confirm(key, message, default)


def test_resume_after_interrupt(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(KeyboardInterrupt):
        run_setup(_Interrupt(ANSWERS), do_probe=False)
    state = st.load_state()
    assert state["completed"] == STEP_NAMES[:4]  # welcome, about, system, usage
    assert json.loads(st.state_path().read_text())["data"]["about"]["name"] == "tester"
    capsys.readouterr()
    run_setup(AnswerPrompter(ANSWERS), do_probe=False)
    out = capsys.readouterr().out
    assert "Resuming at step 'providers'" in out
    assert "== Welcome" not in out and "== About you" not in out
    assert (env / ".k3code" / "config.yaml").is_file()


def test_single_step_rerun(env: Path) -> None:
    run_setup(AnswerPrompter(ANSWERS), do_probe=False)
    changed = {**ANSWERS, "theme": {"theme": "mono", "focus_mode": False, "keymap": "k3"}}
    run_setup(AnswerPrompter(changed), only_step="theme", do_probe=False)
    state = st.load_state()
    assert state["data"]["theme"]["theme"] == "mono"
    cfg = yaml.safe_load((env / ".k3code" / "config.yaml").read_text())
    assert cfg["display"] == {"theme": "mono", "focus_mode": False}
    assert [p["name"] for p in cfg["providers"]] == ["gw", "anthropic"]  # untouched
    assert cfg["providers"][0]["models"]["cheap"] == "m-cheap"
    assert cfg["permissions"]["hardline"] == ["ssh \\S+ systemctl"]
    # re-running tiers changes models only
    new = {**ANSWERS, "tiers": {"main": "x-main", "cheap": "x-cheap"}}
    run_setup(AnswerPrompter(new), only_step="tiers", do_probe=False)
    cfg = yaml.safe_load((env / ".k3code" / "config.yaml").read_text())
    assert cfg["providers"][0]["models"] == {"default": "x-main", "cheap": "x-cheap"}
    assert cfg["display"]["theme"] == "mono"
    with pytest.raises(ValueError):
        run_setup(AnswerPrompter({}), only_step="nope")


def test_env_file_merge_keeps_other_lines_and_mode(env: Path) -> None:
    p = st.set_env_var("A_KEY", "1")
    st.set_env_var("B_KEY", "2")
    st.set_env_var("A_KEY", "3")
    assert st.read_env_file(p) == {"A_KEY": "3", "B_KEY": "2"}
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600


def test_env_file_accepts_export_and_quoted_values(env: Path) -> None:
    """`export KEY="value"` (the shell form people paste) was read as key `export KEY` with the quotes kept."""
    p = st.env_file_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('export A_KEY="sk-1"\nB_KEY=\'sk 2\'\nC_KEY="half\nexport D_KEY=plain\n')
    assert st.read_env_file(p) == {"A_KEY": "sk-1", "B_KEY": "sk 2", "C_KEY": '"half', "D_KEY": "plain"}
    st.set_env_var("A_KEY", "sk-3")  # replaces the export line instead of adding a second A_KEY
    assert p.read_text().count("A_KEY") == 1 and st.read_env_file(p)["A_KEY"] == "sk-3"


def test_build_config_never_contains_key_value() -> None:
    cfg = build_config(
        {"providers": {"entries": [{"name": "x", "kind": "openai", "base_url": "u", "api_key_env": "K"}]}}
    )
    assert "api_key" not in cfg["providers"][0]
    assert cfg["tiers"]["background"] == "cheap"


def test_gateway_only_warning(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    a = {**ANSWERS, "providers": {"entries": [ANSWERS["providers"]["entries"][0]], "test": False}}
    run_setup(AnswerPrompter(a), only_step="providers", do_probe=False)
    assert "self-hosted gateway" in capsys.readouterr().out


def test_settings_hint_and_version_flag() -> None:
    from k3code import __version__

    r = CliRunner().invoke(cli, ["--version"])
    assert r.exit_code == 0 and __version__ in r.output
    from k3code.commands.settings_cmd import render_text

    assert "k3code setup --step" in render_text(
        {
            "model_key": "d",
            "model_chain": [],
            "default_model": "d",
            "default_provider": "",
            "effort": "",
            "permission_mode": "ask",
            "permission_rules": 0,
            "limits": {
                "workflow_max_agents": 0,
                "workflow_max_tokens": 0,
                "ultracode_max_agents": 12,
                "ultracode_max_tokens": 2_000_000,
            },
            "focus_mode": False,
            "theme": "",
            "output_style": "",
            "providers": [],
            "paths": {},
        }
    )


def test_secrets_step_asks_only_for_missing(env: Path) -> None:
    from k3code import confio
    from k3code.paths import user_config_path

    confio.write_yaml(
        user_config_path(),
        {
            "providers": [
                {"name": "a", "kind": "openai", "base_url": "http://x/v1", "api_key_env": "HAVE_KEY"},
                {"name": "b", "kind": "openai", "base_url": "http://y/v1", "api_key_env": "NEED_KEY"},
            ]
        },
    )
    st.set_env_var("HAVE_KEY", "already")
    run_setup(AnswerPrompter({"secrets": {"NEED_KEY": "sk-NEW", "HAVE_KEY": "ignored"}}), only_step="secrets")
    assert st.read_env_file() == {"HAVE_KEY": "already", "NEED_KEY": "sk-NEW"}
    assert stat.S_IMODE(st.env_file_path().stat().st_mode) == 0o600


def test_sandbox_state_reports_each_case_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from k3code.reliability import sandbox
    from k3code.setup import detect

    monkeypatch.setattr(sandbox, "bwrap_path", lambda: None)
    assert detect.sandbox_state() == "missing"
    monkeypatch.setattr(sandbox, "bwrap_path", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(sandbox, "usable", lambda: False)
    assert detect.sandbox_state() == "unusable"
    # not probed, but bwrap is on PATH: say so instead of "unknown" (and never spawn bwrap)
    assert detect.sandbox_state(probe=False) == "bubblewrap"
    monkeypatch.setattr(sandbox, "bwrap_path", lambda: None)
    assert detect.sandbox_state(probe=False) == "missing"
    monkeypatch.setattr(sandbox, "bwrap_path", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(sandbox, "usable", lambda: True)
    assert detect.detect()["sandbox"] == "usable"

    def boom() -> bool:
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(sandbox, "usable", boom)
    assert detect.sandbox_state() == "unknown"  # the wizard step goes on


_FAKE_KEY = "fake-mcp-key-for-tests-0001"  # a placeholder, never a real credential


def _integrations(answers: dict[str, object]) -> dict[str, object]:
    from k3code.setup import steps

    ctx = steps.Ctx(p=AnswerPrompter(answers), data={}, do_probe=False)
    return steps.step_integrations(ctx)


def test_no_mcp_server_is_added_by_default(env: Path) -> None:
    assert _integrations({})["mcp"] == {}


def test_hand_written_mcp_server_is_kept(env: Path) -> None:
    out = _integrations({"integrations": {"mcp": [{"name": "docs", "url": "https://mcp.example.com/mcp"}]}})
    assert out["mcp"] == {"docs": {"url": "https://mcp.example.com/mcp"}}


def _k3suite_installed(monkeypatch: pytest.MonkeyPatch, installed: bool) -> None:
    from k3code.setup import steps

    monkeypatch.setattr(
        steps.shutil, "which", lambda name: "/usr/bin/k3suite" if installed and name == "k3suite" else None
    )


def test_k3suite_is_not_registered_without_a_yes(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _k3suite_installed(monkeypatch, True)
    assert "k3suite" not in _integrations({})["mcp"]


def test_k3suite_is_registered_on_a_yes(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _k3suite_installed(monkeypatch, True)
    out = _integrations({"integrations": {"k3suite": True}})
    assert out["mcp"]["k3suite"] == {"command": "k3suite", "args": ["mcp"]}


def test_k3suite_is_not_offered_when_the_binary_is_missing(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _k3suite_installed(monkeypatch, False)
    assert "k3suite" not in _integrations({"integrations": {"k3suite": True}})["mcp"]


def test_k3suite_registration_survives_a_rerun(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from k3code import confio
    from k3code.paths import user_config_path

    _k3suite_installed(monkeypatch, True)
    confio.write_yaml(user_config_path(), {"mcp": {"servers": {"k3suite": {"command": "k3suite", "args": ["mcp"]}}}})
    assert _integrations({})["mcp"]["k3suite"] == {"command": "k3suite", "args": ["mcp"]}


def test_bearer_is_read_when_connecting(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from k3code.config import McpServerConfig
    from k3code.mcpclient import request_headers

    cfg = McpServerConfig(url="https://mcp.example.com/mcp", bearer_env="EXAMPLE_MCP_KEY")
    monkeypatch.setenv("EXAMPLE_MCP_KEY", _FAKE_KEY)
    assert request_headers(cfg) == {"Authorization": f"Bearer {_FAKE_KEY}"}
    monkeypatch.delenv("EXAMPLE_MCP_KEY")
    assert request_headers(cfg) == {}  # unset: no header, and never the literal variable name


def test_provider_default_is_claude_login_when_claude_is_installed(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from k3code.setup import probe, steps

    assert "omniroute" not in probe.PRESETS and "omniroute" not in steps.PRESET_CHOICES
    monkeypatch.setattr(steps.shutil, "which", lambda name: "/usr/bin/claude" if name == "claude" else None)
    assert steps.default_preset() == "claude-cli"
    ctx = steps.Ctx(p=AnswerPrompter({}), data={}, do_probe=False)
    assert steps._entry_from(ctx, 0, "primary", None) == {"name": "claude-cli", "kind": "claude-cli"}


def test_provider_default_without_claude_asks_for_a_custom_endpoint(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from k3code.setup import steps

    monkeypatch.setattr(steps.shutil, "which", lambda name: None)
    assert steps.default_preset() == "custom"
    ctx = steps.Ctx(p=AnswerPrompter({}), data={}, do_probe=False)
    assert steps._entry_from(ctx, 0, "primary", None) is None  # no default URL: nothing is invented


def test_wizard_searxng_answer_reaches_the_research_setting(env: Path) -> None:
    """The integrations answer used to land under a top-level ``searxng`` key that Settings dropped."""
    from k3code import confio
    from k3code.config import load_config
    from k3code.paths import user_config_path

    run_setup(
        AnswerPrompter({**ANSWERS, "integrations": {**ANSWERS["integrations"], "searxng_url": "http://searx.test"}}),
        do_probe=False,
    )
    assert "searxng" not in confio.read_yaml(user_config_path())
    assert load_config().research["searxng_url"] == "http://searx.test"

    # a re-run of only the integrations step keeps the user's other research keys and can clear the URL
    confio.write_yaml(
        user_config_path(),
        {
            **confio.read_yaml(user_config_path()),
            "research": {"searxng_url": "http://searx.test", "max_subquestions": 3},
        },
    )
    run_setup(
        AnswerPrompter({**ANSWERS, "integrations": {**ANSWERS["integrations"], "searxng_url": "http://new.test"}}),
        only_step="integrations",
        do_probe=False,
    )
    assert load_config().research == {"searxng_url": "http://new.test", "max_subquestions": 3}
    run_setup(
        AnswerPrompter({**ANSWERS, "integrations": {**ANSWERS["integrations"], "searxng_url": ""}}),
        only_step="integrations",
        do_probe=False,
    )
    assert load_config().research == {"max_subquestions": 3}


def test_legacy_top_level_searxng_key_is_lifted_on_load(env: Path) -> None:
    from k3code import confio
    from k3code.config import load_config
    from k3code.paths import user_config_path

    confio.write_yaml(user_config_path(), {"searxng": {"url": "http://old.test"}})
    assert load_config().research["searxng_url"] == "http://old.test"
    confio.write_yaml(
        user_config_path(), {"searxng": {"url": "http://old.test"}, "research": {"searxng_url": "http://new.test"}}
    )
    assert load_config().research["searxng_url"] == "http://new.test"


class _AsksWindows(AnswerPrompter):
    """Interactive: records the questions and answers the context-window ones from ``windows``."""

    interactive = True

    def __init__(self, answers: dict, windows: dict[str, str]) -> None:
        super().__init__(answers)
        self.windows = windows
        self.asked: list[str] = []

    def text(self, key: str, message: str, default: str = "", secret: bool = False) -> str:
        if key.startswith("tiers.context_window."):
            self.asked.append(key.removeprefix("tiers.context_window."))
            return self.windows.get(key.removeprefix("tiers.context_window."), "")
        return super().text(key, message, default, secret)


def _config(env: Path) -> dict:
    return yaml.safe_load((env / ".k3code" / "config.yaml").read_text())


def test_setup_asks_for_the_context_window_of_an_unknown_model_id(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    answers = {**ANSWERS, "tiers": {"main": "sonnet", "strong": "m-strong", "cheap": "m-cheap", "fast": "m-fast"}}
    asker = _AsksWindows(answers, {"m-strong": "32k", "m-cheap": "not a number", "m-fast": ""})
    run_setup(asker, do_probe=False)
    assert asker.asked == ["m-cheap", "m-fast", "m-strong"]  # sonnet has a known family window: not asked
    assert _config(env)["models"] == {"m-strong": {"context_window": 32000}}  # a bad or blank answer keeps the guess
    assert "Not a context window size: 'not a number'" in capsys.readouterr().out


def test_an_answers_file_gives_context_windows_for_any_id_and_a_rerun_keeps_the_rest(env: Path) -> None:
    run_setup(AnswerPrompter(ANSWERS), do_probe=False)
    path = env / ".k3code" / "config.yaml"
    cfg = _config(env)
    cfg["models"] = {"m-main": {"context_window": 1234, "note": "kept"}, "elsewhere": {"context_window": 9000}}
    path.write_text(yaml.safe_dump(cfg))
    windows = {"m-main": 64_000, "gpt-4.1": "128,000"}  # a known family id is written too: the user said so
    run_setup(AnswerPrompter({**ANSWERS, "tiers": {**ANSWERS["tiers"], "context_windows": windows}}), only_step="tiers")
    assert _config(env)["models"] == {
        "m-main": {"context_window": 64000, "note": "kept"},
        "gpt-4.1": {"context_window": 128000},
        "elsewhere": {"context_window": 9000},
    }


def test_an_id_with_a_context_window_in_the_config_is_not_asked_again(env: Path) -> None:
    run_setup(AnswerPrompter(ANSWERS), do_probe=False)
    path = env / ".k3code" / "config.yaml"
    path.write_text(yaml.safe_dump({**_config(env), "models": {"m-main": {"context_window": 50000}}}))
    asker = _AsksWindows(ANSWERS, {})
    run_setup(asker, only_step="tiers", do_probe=False)
    assert "m-main" not in asker.asked and asker.asked == ["m-cheap", "m-fast", "m-strong"]
    assert _config(env)["models"] == {"m-main": {"context_window": 50000}}


@pytest.mark.parametrize(
    ("text", "tokens"),
    [("32000", 32000), ("32_000", 32000), ("32,000", 32000), ("32k", 32000), (" 128K ", 128000), ("1.5k", 1500)],
)
def test_parse_window_reads_plain_and_k_sizes(text: str, tokens: int) -> None:
    from k3code.setup.steps import parse_window

    assert parse_window(text) == tokens


@pytest.mark.parametrize("text", ["", "k", "abc", "12", "-5000", "0", "inf", "1e400", "1e12", "10000001"])
def test_parse_window_refuses_anything_else(text: str) -> None:
    from k3code.setup.steps import parse_window

    assert parse_window(text) is None


BAD_STATE_FILES = [
    "null",
    "[]",
    '"text"',
    "42",
    '{"completed": ["welcome", "ab',  # cut off mid-write
    '{"completed": "welcome", "data": {}}',
    '{"completed": [1, 2], "data": {}}',
    '{"completed": [], "data": []}',
    '{"completed": null, "data": {}}',
]

FRESH_STATE = {"completed": [], "data": {}}


@pytest.mark.parametrize("text", BAD_STATE_FILES)
def test_load_state_starts_over_from_an_unusable_file_and_keeps_a_backup(env: Path, text: str) -> None:
    st.state_path().parent.mkdir(parents=True)
    st.state_path().write_text(text)
    said: list[str] = []
    assert st.load_state(said.append) == FRESH_STATE
    assert said and "saved progress was unreadable, starting over" in said[0] and "setup_state.json" in said[0]
    backups = [p for p in st.state_path().parent.iterdir() if p.name.startswith("setup_state.json.")]
    assert [p.read_text() for p in backups] == [text]  # the bad file is kept, not deleted
    assert not st.state_path().exists()


def test_load_state_says_nothing_about_a_missing_or_good_file(env: Path) -> None:
    said: list[str] = []
    assert st.load_state(said.append) == FRESH_STATE
    st.save_state({"completed": ["welcome"], "data": {"welcome": {"mode": "fresh"}}, "done": True})
    assert st.load_state(said.append)["completed"] == ["welcome"]
    assert said == []
    assert [p.name for p in st.state_path().parent.iterdir()] == ["setup_state.json"]


@pytest.mark.parametrize("text", BAD_STATE_FILES)
def test_setup_runs_through_an_unusable_state_file(env: Path, text: str, capsys: pytest.CaptureFixture[str]) -> None:
    st.state_path().parent.mkdir(parents=True)
    st.state_path().write_text(text)
    state = run_setup(AnswerPrompter(ANSWERS), do_probe=False)
    assert state["done"]
    assert "saved progress was unreadable, starting over" in capsys.readouterr().out


def test_setup_step_rerun_cli_survives_a_null_state_file(env: Path) -> None:
    st.state_path().parent.mkdir(parents=True)
    st.state_path().write_text("null")
    answers = env / "answers.yaml"
    answers.write_text(yaml.safe_dump(ANSWERS))
    r = CliRunner().invoke(cli, ["setup", "--step", "theme", "--answers", str(answers), "--no-probe"])
    assert r.exit_code == 0, r.output
    assert "saved progress was unreadable, starting over" in r.output
    assert "AttributeError" not in r.output


def test_setup_without_terminal_or_answers_refuses_to_prompt(env: Path) -> None:
    r = CliRunner().invoke(cli, ["setup"])
    assert r.exit_code == 2 and "needs a terminal" in r.output
    assert not st.state_path().exists()


class _AsksModels(AnswerPrompter):
    """An interactive wizard that records the model choices a tier menu offers."""

    interactive = True

    def __init__(self, answers: dict[str, object]) -> None:
        super().__init__(answers)
        self.offered: list[list[str]] = []

    def select(self, key: str, message: str, choices: list[str], default: str | None = None) -> str:
        self.offered.append(choices)
        return default if default in choices else choices[0]


def _models_endpoint_wanting(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    """A fake /models that answers 401 to any key but `key`, as a real provider would."""
    from k3code.setup import probe

    def get(url: str, headers: dict[str, str] | None = None, **_kw: object) -> httpx.Response:
        good = (headers or {}).get("Authorization") == f"Bearer {key}"
        return httpx.Response(200, json={"data": [{"id": "m-one"}, {"id": "m-two"}]}) if good else httpx.Response(401)

    monkeypatch.setattr(probe.httpx, "get", get)


def _entry_with_key_only_in_env_file(key: str) -> dict[str, str]:
    entry = {"name": "p", "kind": "openai", "base_url": "http://fake.invalid/v1", "api_key_env": "K3CODE_TEST_FILE_KEY"}
    st.set_env_var(entry["api_key_env"], key)
    return entry


def test_wizard_live_test_uses_a_key_that_is_only_in_the_env_file(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from k3code.setup import steps

    key = "fake-" + os.urandom(6).hex()  # built at run time: never a real credential
    entry = _entry_with_key_only_in_env_file(key)
    monkeypatch.delenv(entry["api_key_env"], raising=False)
    _models_endpoint_wanting(monkeypatch, key)
    spec = {"name": "p", "base_url": entry["base_url"], "api_key_env": entry["api_key_env"]}
    answers = {"providers": {"entries": [spec], "test": True}}
    out = steps.step_providers(steps.Ctx(p=AnswerPrompter(answers), data={}))
    shown = capsys.readouterr().out
    assert out["tested"] == {"p": True}
    assert "p: OK" in shown and key not in shown


def test_wizard_tier_menu_lists_models_for_a_key_that_is_only_in_the_env_file(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from k3code.setup import steps

    key = "fake-" + os.urandom(6).hex()
    entry = _entry_with_key_only_in_env_file(key)
    monkeypatch.delenv(entry["api_key_env"], raising=False)
    _models_endpoint_wanting(monkeypatch, key)
    asker = _AsksModels({})
    out = steps.step_tiers(steps.Ctx(p=asker, data={"providers": {"entries": [entry]}}))
    assert asker.offered and asker.offered[0] == ["(type one)", "m-one", "m-two"]
    assert out["models"]["p"] == dict.fromkeys(steps.TIERS, "m-one")


def _record_network(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every network call setup and doctor would make, recorded and refused."""
    import httpx

    from k3code import doctor

    calls: list[str] = []

    def get(url: str, *_a: object, **_kw: object) -> None:
        calls.append(str(url))
        raise httpx.ConnectError("blocked in test")

    async def provider_probe(base_url: str, timeout: float = 5.0) -> None:
        calls.append(base_url)
        raise OSError("blocked in test")

    async def internet_probe(_cfg: object) -> SimpleNamespace:
        calls.append("internet")
        return SimpleNamespace(captive=False, ok=False, latency_ms=None)

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(doctor, "_default_provider_probe", provider_probe)
    monkeypatch.setattr(doctor, "default_internet_probe", internet_probe)
    return calls


class _Interactive(AnswerPrompter):
    interactive = True


def test_providers_test_false_makes_no_network_call_in_tiers_or_summary(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from k3code import doctor
    from k3code.setup import detect

    calls = _record_network(monkeypatch)
    sandbox_probes: list[bool] = []

    def check_sandbox(probe: bool = True) -> doctor.Check:  # local, not a network call: it must still run for real
        sandbox_probes.append(probe)
        return doctor.Check("sandbox", doctor.OK, "stub")

    monkeypatch.setattr(doctor, "check_sandbox", check_sandbox)
    monkeypatch.setattr(detect, "sandbox_state", lambda probe=True: "usable")
    run_setup(AnswerPrompter(ANSWERS))  # no --no-probe; the answers file says providers.test: false
    assert calls == []
    assert sandbox_probes == [True]


def test_providers_test_true_still_probes_the_providers_in_the_summary(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from k3code.setup import detect

    calls = _record_network(monkeypatch)
    monkeypatch.setattr(detect, "sandbox_state", lambda probe=True: "usable")
    run_setup(AnswerPrompter({**ANSWERS, "providers": {**ANSWERS["providers"], "test": True}}))
    assert "http://127.0.0.1:9/v1/models" in calls and "https://api.anthropic.com/v1/models" in calls
    assert "internet" in calls


def test_tiers_lists_models_only_for_a_tier_nobody_answered(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from k3code.setup import steps

    calls = _record_network(monkeypatch)
    entry = {"name": "gw", "kind": "openai", "base_url": "http://127.0.0.1:9/v1", "api_key_env": "OMNIROUTE_API_KEY"}
    data = {"providers": {"entries": [entry], "live": True}}
    steps.step_tiers(steps.Ctx(p=AnswerPrompter({"tiers": ANSWERS["tiers"]}), data=data))
    assert calls == []  # every tier answered: nothing to choose from a model list
    steps.step_tiers(steps.Ctx(p=_Interactive({"tiers": {"main": "m-main"}}), data=data))
    assert calls == ["http://127.0.0.1:9/v1/models"]
    steps.step_tiers(steps.Ctx(p=_Interactive({}), data={"providers": {"entries": [entry], "live": False}}))
    assert len(calls) == 1  # the user declined live tests: they type the ids


class _TierMenus(AnswerPrompter):
    """Interactive: keeps each tier menu with the entry it preselected, and takes the preselected entry."""

    interactive = True

    def __init__(self) -> None:
        super().__init__({})
        self.menus: dict[str, tuple[list[str], str | None]] = {}

    def select(self, key: str, message: str, choices: list[str], default: str | None = None) -> str:
        self.menus[key] = (choices, default)
        return super().select(key, message, choices, default)


def test_tier_menus_are_capped_ranked_and_offer_type_one_first(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#122: each of the four tier menus listed every id alphabetically, with '(type one)' at the very end."""
    from k3code.setup import probe
    from k3code.setup.steps import Ctx, step_tiers

    class _Models:
        status_code = 200

        def json(self) -> dict:
            return {"data": [*({"id": f"01-lab/m-{n:03d}"} for n in range(300)), {"id": "openai/gpt-5"}]}

    monkeypatch.setattr(probe.httpx, "get", lambda *_a, **_kw: _Models())
    p = _TierMenus()
    entry = {"name": "or", "kind": "openai", "base_url": "http://127.0.0.1:9/v1", "api_key_env": "OR_TEST_KEY"}
    out = step_tiers(Ctx(p=p, data={"providers": {"entries": [entry]}}))
    assert sorted(p.menus) == ["tiers.or.cheap", "tiers.or.fast", "tiers.or.main", "tiers.or.strong"]
    for choices, default in p.menus.values():
        assert choices[:3] == ["(type one)", "openai/gpt-5", "01-lab/m-000"]
        assert len(choices) == probe.MAX_MODEL_CHOICES + 1
        assert default == "openai/gpt-5"
    assert out["models"]["or"] == dict.fromkeys(("main", "strong", "cheap", "fast"), "openai/gpt-5")


def test_wizard_gives_each_custom_endpoint_its_own_key_variable(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#120: two custom entries both got api_key_env K3CODE_API_KEY (and the prompted ones both the name "custom"),
    so the env file kept only the second key and the first endpoint was sent the second one's key."""
    from k3code.setup import steps

    for name in (
        "K3CODE_API_KEY",
        "K3CODE_GW1_API_KEY",
        "K3CODE_GW2_API_KEY",
        "K3CODE_CUSTOM_API_KEY",
        "K3CODE_CUSTOM_2_API_KEY",
    ):
        monkeypatch.setenv(name, "")  # set-then-delete: teardown removes what the step exports
        monkeypatch.delenv(name)
    a, b = "http://127.0.0.1:47311/v1", "http://127.0.0.1:47312/v1"
    from_file = {
        "entries": [
            {"preset": "custom", "name": "gw1", "base_url": a, "api_key": "fake-key-1"},
            {"preset": "custom", "name": "gw2", "base_url": b, "api_key": "fake-key-2"},
        ],
        "test": False,
    }
    prompted = {"preset0": "custom", "base_url0": a, "key0": "fake-key-1", "add1": True}
    prompted |= {"preset1": "custom", "base_url1": b, "key1": "fake-key-2", "add2": False, "test": False}
    for answers in (from_file, prompted):
        ctx = steps.Ctx(p=AnswerPrompter({"providers": answers}), data={}, do_probe=False)
        entries = steps.step_providers(ctx)["entries"]
        assert len({e["name"] for e in entries}) == 2, entries
        stored = st.read_env_file()
        assert [stored.get(e["api_key_env"]) for e in entries] == ["fake-key-1", "fake-key-2"], entries


def _unset(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    for name in names:
        monkeypatch.setenv(name, "")  # set-then-delete: teardown removes what the step exports
        monkeypatch.delenv(name)


def _setup_providers(env: Path, answers: dict) -> list:
    """`k3code setup --step providers` with these answers; returns the provider chain the config loads with."""
    from k3code.config import load_config

    run_setup(AnswerPrompter({"providers": {**answers, "test": False}}), only_step="providers", do_probe=False)
    return load_config(project_dir=env).providers


def _custom(url: str, key: str, prompted: bool) -> dict:
    if prompted:
        return {"preset0": "custom", "base_url0": url, "key0": key, "add1": False}
    return {"entries": [{"preset": "custom", "base_url": url, **({"api_key": key} if key else {})}]}


@pytest.mark.parametrize("prompted", [False, True])
def test_wizard_never_gives_a_new_endpoint_a_variable_that_holds_another_key(
    env: Path, monkeypatch: pytest.MonkeyPatch, prompted: bool
) -> None:
    """Security review of #204: the wizard only avoided the key variables of entries made in the same run, so a re-run
    for host C with a blank key and the default name got K3CODE_CUSTOM_API_KEY, which still held host X's key."""
    _unset(monkeypatch, "K3CODE_CUSTOM_API_KEY", "K3CODE_CUSTOM_2_API_KEY")
    x, c = "http://127.0.0.1:47321/v1", "http://127.0.0.1:47322/v1"
    x_key = "fake-" + "host-x-key"
    [first] = _setup_providers(env, _custom(x, x_key, prompted))
    assert first.api_key == x_key

    [prov] = _setup_providers(env, _custom(c, "", prompted))
    assert prov.base_url == c
    assert prov.api_key_env != first.api_key_env and prov.api_key != x_key


@pytest.mark.parametrize("prompted", [False, True])
def test_wizard_rerun_for_the_same_endpoint_keeps_its_own_variable(
    env: Path, monkeypatch: pytest.MonkeyPatch, prompted: bool
) -> None:
    """The configured entry for the same URL passes its variable on: a blank key keeps the stored one and a new key
    replaces it in place, instead of moving to K3CODE_CUSTOM_2_API_KEY on every run."""
    _unset(monkeypatch, "K3CODE_CUSTOM_API_KEY", "K3CODE_CUSTOM_2_API_KEY")
    x = "http://127.0.0.1:47321/v1"
    old, new = "fake-" + "host-x-key", "fake-" + "host-x-new-key"
    [first] = _setup_providers(env, _custom(x, old, prompted))
    [kept] = _setup_providers(env, _custom(x, "", prompted))
    assert (kept.api_key_env, kept.api_key) == (first.api_key_env, old)
    [replaced] = _setup_providers(env, _custom(x, new, prompted))
    assert (replaced.api_key_env, replaced.api_key) == (first.api_key_env, new)
    assert set(st.read_env_file()) == {first.api_key_env}


@pytest.mark.parametrize("prompted", [False, True])
def test_wizard_uses_a_vendor_key_variable_only_at_that_vendor_url(
    env: Path, monkeypatch: pytest.MonkeyPatch, prompted: bool
) -> None:
    """Security review of #204 (#120 for presets): an openai entry with an edited base URL kept OPENAI_API_KEY, so a
    second openai entry for another host overwrote the OpenAI key and api.openai.com was sent that host's key."""
    _unset(monkeypatch, "OPENAI_API_KEY", "K3CODE_OPENAI_API_KEY", "K3CODE_OPENAI_2_API_KEY")
    local = "http://127.0.0.1:18083/v1"
    openai_key, local_key = "fake-" + "openai-key", "fake-" + "local-host-key"
    if prompted:
        answers = {"preset0": "openai", "key0": openai_key, "add1": True}
        answers |= {"preset1": "openai", "base_url1": local, "key1": local_key, "add2": False}
    else:
        answers = {"entries": [{"preset": "openai", "api_key": openai_key}]}
        answers["entries"].append({"preset": "openai", "base_url": local, "api_key": local_key})
    provs = _setup_providers(env, answers)
    assert [(p.base_url, p.api_key) for p in provs] == [("https://api.openai.com/v1", openai_key), (local, local_key)]
    assert provs[0].api_key_env == "OPENAI_API_KEY" and provs[1].api_key_env != "OPENAI_API_KEY"


def test_wizard_does_not_send_the_vendor_key_to_an_edited_preset_url(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither a new entry nor a re-run over the entry the old wizard wrote (openai at another URL on OPENAI_API_KEY)
    sends the OpenAI key in the environment to that other host."""
    from k3code import confio
    from k3code.paths import user_config_path

    _unset(monkeypatch, "K3CODE_OPENAI_API_KEY", "K3CODE_OPENAI_2_API_KEY")
    openai_key = "fake-" + "openai-key"
    monkeypatch.setenv("OPENAI_API_KEY", openai_key)
    local = "http://127.0.0.1:18083/v1"
    [prov] = _setup_providers(env, {"entries": [{"preset": "openai", "base_url": local}]})
    assert prov.api_key_env != "OPENAI_API_KEY" and prov.api_key != openai_key

    old = {"name": "openai", "kind": "openai", "base_url": local, "api_key_env": "OPENAI_API_KEY"}
    confio.write_yaml(user_config_path(), {"providers": [old]})
    for answers in ({"entries": [{"preset": "openai", "base_url": local}]}, _custom(local, "", prompted=True)):
        [prov] = _setup_providers(env, answers)
        assert prov.api_key_env != "OPENAI_API_KEY" and prov.api_key != openai_key


@pytest.fixture
def cp1252_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make any text I/O without an explicit encoding behave like a Windows cp1252 locale."""
    import io

    real_read, real_write = Path.read_text, Path.write_text
    real_fdopen = os.fdopen

    def read_text(self, encoding=None, errors=None):  # type: ignore[no-untyped-def]
        return real_read(self, encoding=encoding or "cp1252", errors=errors)

    def write_text(self, data, encoding=None, errors=None, newline=None):  # type: ignore[no-untyped-def]
        return real_write(self, data, encoding=encoding or "cp1252", errors=errors, newline=newline)

    def fdopen(fd, mode="r", *a, **kw):  # type: ignore[no-untyped-def]
        if "b" not in mode and "encoding" not in kw:
            kw["encoding"] = "cp1252"
        return real_fdopen(fd, mode, *a, **kw)

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(Path, "write_text", write_text)
    monkeypatch.setattr(os, "fdopen", fdopen)
    assert io  # keep import used


def test_env_file_non_ascii_is_utf8(env: Path, cp1252_default: None) -> None:
    p = st.set_env_var("X_KEY", "sk-ключ-ü")
    assert st.read_env_file()["X_KEY"] == "sk-ключ-ü"
    assert "sk-ключ-ü".encode() in p.read_bytes()


def test_state_non_ascii_round_trips(env: Path, cp1252_default: None) -> None:
    st.save_state({"completed": ["about"], "data": {"about": {"name": "Jürgen Ä"}}})
    said: list[str] = []
    state = st.load_state(said.append)
    assert state["data"]["about"]["name"] == "Jürgen Ä"
    assert not said
    assert not st.state_path().with_name(st.state_path().name + ".bad").exists()


def test_state_written_by_another_tool_loads(env: Path, cp1252_default: None) -> None:
    path = st.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json.dumps({"completed": [], "data": {"n": "Zoë €"}}, ensure_ascii=False).encode("utf-8"))
    said: list[str] = []
    assert st.load_state(said.append)["data"]["n"] == "Zoë €"
    assert not said
    assert not path.with_name(path.name + ".bad").exists()
