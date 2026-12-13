"""docs/examples/hooks/prefer-dedicated-tools.py: a bash file read or edit is refused (exit 2) with a message that names
the dedicated tool; commands that run programs, other tools and unreadable input pass (exit 0)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / "docs/examples/hooks/prefer-dedicated-tools.py"


def run(event) -> subprocess.CompletedProcess:
    payload = event if isinstance(event, str) else json.dumps(event)
    return subprocess.run([sys.executable, str(HOOK)], input=payload, capture_output=True, text=True, timeout=30)


def bash(command: str) -> dict:
    return {"tool_name": "bash", "tool_input": {"command": command}}


@pytest.mark.parametrize(
    "command",
    [
        "cat core/src/x.py",
        "  head -20 README.md",
        "sed -n 1,40p a.py",
        "grep -rn foo src",
        "find . -name '*.py'",
        "sed -i 's/a/b/' x.py",
        "cat > notes.md <<'EOF'\nhello\nEOF",
        "echo hi > out.txt",
        "python3 -c \"open('x.py','w').write('1')\"",
    ],
)
def test_file_access_through_bash_is_refused(command):
    r = run(bash(command))
    assert r.returncode == 2
    assert "read" in r.stderr and "edit" in r.stderr and "grep" in r.stderr


@pytest.mark.parametrize(
    "command",
    [
        "cd core && .venv/bin/ruff check src/x.py",
        "pytest -q tests/test_x.py | head -5",
        "git status --short",
        "python3 -m pytest -q",
        "make test",
        "ruff check . 2>&1 | grep -c error",
        "echo done >> /dev/null",
        "",
    ],
)
def test_commands_that_run_programs_pass(command):
    assert run(bash(command)).returncode == 0


def test_other_tools_and_bad_input_pass():
    assert run({"tool_name": "read", "tool_input": {"path": "a.py"}}).returncode == 0
    assert run("not json").returncode == 0
    assert run({}).returncode == 0
