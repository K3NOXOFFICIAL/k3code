"""`k3code -p "/project"` runs the slash command, as the TUI would; a prompt that only starts with a path still goes to
the model, and a command that needs an interactive session says so instead of reaching the model."""

import json
import os
import subprocess
import sys
from pathlib import Path

MODEL_TEXT = "the model answered"


def _run(tmp_path: Path, *args: str, providers: bool = True, setup: str = "") -> subprocess.CompletedProcess[str]:
    home = tmp_path / "k3home"
    home.mkdir(exist_ok=True)
    (home / "config.yaml").write_text(
        "permission_mode: yolo\n"
        if not providers
        else "providers:\n- name: fake\n  kind: openai\n  base_url: http://fake\n  api_key_env: K3_TEST_KEY\n"
        "  models: {default: m}\npermission_mode: yolo\n"
    )
    # the fake model answers only a prompt that reached it with /etc/hosts in it, and says so in its text
    script = tmp_path / "script.json"
    script.write_text(json.dumps([{"type": "text", "text": MODEL_TEXT, "match": "/etc/hosts"}]))
    project = tmp_path / "proj"
    project.mkdir(exist_ok=True)
    (project / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0"\n')
    (project / "uv.lock").write_text("version = 1\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("K3CODE_", "GIT_"))}
    env |= {"K3CODE_HOME": str(home), "K3CODE_FAKE_PROVIDER": str(script), "K3_TEST_KEY": "x", "HOME": str(tmp_path)}
    code = f"{setup}\nfrom k3code.cli import cli; cli()"
    return subprocess.run(
        [sys.executable, "-c", code, *args], cwd=project, env=env, capture_output=True, text=True, timeout=120
    )


def test_a_slash_command_prompt_runs_the_command_without_the_model(tmp_path):
    res = _run(tmp_path, "-p", "/project")
    assert res.returncode == 0, res.stderr
    assert "Not scanned yet" in res.stdout and "/project rescan" in res.stdout
    assert MODEL_TEXT not in res.stdout


def test_a_slash_command_needs_no_provider(tmp_path):
    res = _run(tmp_path, "-p", "/project", providers=False)
    assert res.returncode == 0, res.stderr
    assert "Not scanned yet" in res.stdout


def test_a_slash_command_prompt_takes_its_arguments_and_json(tmp_path):
    res = _run(tmp_path, "-p", "/project rescan", "--json")
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["command"] == "/project" and "Re-scanned" in out["text"]
    assert [s["label"] for s in out["data"]["stacks"]] == ["python (uv)"]


def test_a_prompt_that_starts_with_a_path_still_goes_to_the_model(tmp_path):
    res = _run(tmp_path, "-p", "/etc/hosts explain this")
    assert res.returncode == 0, res.stderr
    assert res.stdout == f"{MODEL_TEXT}\n"


def test_a_command_that_needs_a_session_fails_with_one_line(tmp_path):
    res = _run(tmp_path, "-p", "/clear")
    assert res.returncode == 1
    assert res.stderr == "k3code: error: /clear needs an interactive session\n"
    assert res.stdout == ""


#: Makes /project raise, in the child process (the command runs there, so a monkeypatch here would not reach it).
_BROKEN_PROJECT = """
from k3code.commands.project_cmd import ProjectCommand
async def _boom(self, ctx, session_id, arg):
    raise RuntimeError("boom")
ProjectCommand.handle = _boom
"""


def test_a_command_that_raises_fails_with_one_stderr_line(tmp_path):
    res = _run(tmp_path, "-p", "/project", setup=_BROKEN_PROJECT)
    assert res.returncode == 1
    assert res.stderr == "k3code: error: /project failed: boom\n"
    assert res.stdout == ""


def test_a_command_that_raises_reports_the_error_in_json(tmp_path):
    res = _run(tmp_path, "-p", "/project", "--json", setup=_BROKEN_PROJECT)
    assert res.returncode == 1
    assert json.loads(res.stdout) == {"error": "command_failed", "message": "/project failed: boom"}


def test_a_command_that_only_prints_its_usage_fails_the_run(tmp_path):
    res = _run(tmp_path, "-p", "/project bogus")
    assert res.returncode == 1
    assert res.stderr == "k3code: error: Usage: /project | /project rescan\n"
    assert res.stdout == ""


def test_a_usage_only_reply_reports_the_error_in_json(tmp_path):
    res = _run(tmp_path, "-p", "/project bogus", "--json")
    assert res.returncode == 1
    assert json.loads(res.stdout) == {"error": "usage", "message": "Usage: /project | /project rescan"}


def test_a_reply_that_merely_mentions_usage_still_succeeds(tmp_path):
    res = _run(tmp_path, "-p", "/help")
    assert res.returncode == 0, res.stderr
    assert "/project" in res.stdout and "Commands:" in res.stdout


def test_help_and_skills_leave_the_home_alone(tmp_path):
    """-p "/help" used to build a GatewayServer: sessions.db, usage.db and the rest appeared in $K3CODE_HOME."""
    written = {"k3home/config.yaml", "script.json", "proj/pyproject.toml", "proj/uv.lock"}  # what _run() sets up
    for command in ("/help", "/skills"):
        res = _run(tmp_path, "-p", command)
        assert res.returncode == 0, res.stderr
        files = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}
        assert files == written, (command, sorted(files - written))


#: Answers every k3jobs call in the child process: one paused job, and a resume that works.
_FAKE_K3JOBS = """
import json
from k3code.commands import k3jobs_cmd
async def _k3jobs(cfg, args):
    return 0, json.dumps({"ok": True, "jobs": [{"name": "gamma", "paused": True}]}), ""
k3jobs_cmd.run_k3jobs = _k3jobs
"""


def test_unpause_runs_headless_without_a_server(tmp_path):
    res = _run(tmp_path, "-p", "/unpause all", providers=False, setup=_FAKE_K3JOBS)
    assert res.returncode == 0, res.stderr
    assert "gamma" in res.stdout
    res = _run(tmp_path, "-p", "/unpause", providers=False, setup=_FAKE_K3JOBS)
    assert res.returncode == 0, res.stderr
    assert res.stdout == "No active session.\n"
