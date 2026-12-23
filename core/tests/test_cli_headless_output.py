"""`k3code -p` output: the answer ends with a newline, and a failed run says why on stderr (not only in a log line)."""

import json
import os
import subprocess
import sys
from pathlib import Path

CONFIG = (
    "providers:\n- name: fake\n  kind: openai\n  base_url: http://fake\n  api_key_env: K3_TEST_KEY\n"
    "  models: {default: m}\npermission_mode: yolo\n"
)


def _run(
    tmp_path: Path, steps: list[dict], extra_config: str = "", config: str = CONFIG
) -> subprocess.CompletedProcess[str]:
    home = tmp_path / "k3home"
    home.mkdir()
    (home / "config.yaml").write_text(config + extra_config)
    script = tmp_path / "script.json"
    script.write_text(json.dumps(steps))
    project = tmp_path / "proj"
    project.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("K3CODE_")}
    env |= {"K3CODE_HOME": str(home), "K3CODE_FAKE_PROVIDER": str(script), "K3_TEST_KEY": "x", "HOME": str(tmp_path)}
    code = "from k3code.cli import cli; cli()"
    return subprocess.run(
        [sys.executable, "-c", code, "-p", "hi"], cwd=project, env=env, capture_output=True, text=True, timeout=120
    )


def test_a_headless_answer_ends_with_a_newline(tmp_path):
    res = _run(tmp_path, [{"type": "text", "text": "the answer"}])
    assert res.returncode == 0, res.stderr
    assert res.stdout == "the answer\n"


def test_a_failed_headless_run_names_the_error_on_stderr(tmp_path):
    res = _run(tmp_path, [{"type": "error", "status_code": 401, "message": "Invalid API key"}])
    assert res.returncode == 1
    assert "k3code: error:" in res.stderr and "Invalid API key" in res.stderr
    assert res.stdout == ""


def test_a_config_value_the_settings_reject_is_one_clean_line_without_the_provider_block(tmp_path):
    # pydantic's own text quotes the whole provider block (input_value=...), which may hold a key
    key = "sk-fake-0123456789"
    config = CONFIG.replace("base_url: http://fake", f'base_url: ""\n  api_key: {key}')
    res = _run(tmp_path, [{"type": "text", "text": "never reached"}], config=config)
    assert res.returncode == 78, res.stderr  # EX_CONFIG
    assert "k3code: error: config: providers.0" in res.stderr
    assert "base_url must not be empty" in res.stderr
    for leak in (key, "input_value", "Traceback"):
        assert leak not in res.stderr + res.stdout


def test_a_headless_run_stopped_by_the_max_turns_cap_fails_and_says_why(tmp_path):
    # the fake provider calls a tool on every request: only the configured cap ends the run
    step = {"type": "tool_call", "id": "c1", "name": "glob", "arguments": {"pattern": "*.nothing"}}
    res = _run(tmp_path, [step], extra_config="max_turns: 2\n")
    assert res.returncode == 1, res.stderr
    assert "k3code: error: stopped after 2 model calls (the max_turns cap" in res.stderr
    assert "I stopped after 2 model calls" in res.stdout
