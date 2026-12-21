"""`k3code -p --max-turns N` and `--max-tool-repetitions N`: a per-run cap on model calls, and a block on the N-th
identical tool call in a row (same tool, same normalized arguments) that ends a run which keeps repeating."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from k3code.reliability.loopguard import REPEAT_BLOCK_STOP, RepeatBlocker

# the fake provider asks for this call on every request: only a cap or a guard ends the run
GLOB = {"type": "tool_call", "id": "c1", "name": "glob", "arguments": {"pattern": "*.nothing"}}


def _run(tmp_path: Path, steps: list[dict], *flags: str, extra_config: str = "") -> subprocess.CompletedProcess[str]:
    home = tmp_path / "k3home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "providers:\n- name: fake\n  kind: openai\n  base_url: http://fake\n  api_key_env: K3_TEST_KEY\n"
        "  models: {default: m}\npermission_mode: yolo\n" + extra_config
    )
    script = tmp_path / "script.json"
    script.write_text(json.dumps(steps))
    project = tmp_path / "proj"
    project.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("K3CODE_", "GIT_"))}
    env |= {"K3CODE_HOME": str(home), "K3CODE_FAKE_PROVIDER": str(script), "K3_TEST_KEY": "x", "HOME": str(tmp_path)}
    code = "from k3code.cli import cli; cli()"
    return subprocess.run(
        [sys.executable, "-c", code, "-p", "hi", *flags],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_the_max_turns_flag_overrides_the_config_cap(tmp_path):
    res = _run(tmp_path, [GLOB], "--max-turns", "1", "--json", extra_config="max_turns: 5\n")
    assert res.returncode == 1, res.stderr
    result = json.loads(res.stdout.strip().splitlines()[-1])
    assert result["error"] == "max_turns"
    assert result["message"].startswith("stopped after 1 model calls (the max_turns cap")


def test_max_turns_zero_lifts_a_configured_cap(tmp_path):
    # no cap: the run goes on past the configured 2 calls until the loop guard stops the repeated call
    res = _run(tmp_path, [GLOB], "--max-turns", "0", "--json", extra_config="max_turns: 2\n")
    assert res.returncode == 0, res.stderr
    assert "error" not in json.loads(res.stdout.strip().splitlines()[-1])


def test_a_negative_max_turns_is_rejected(tmp_path):
    res = _run(tmp_path, [GLOB], "--max-turns", "-1")
    assert res.returncode == 2
    assert "Invalid value for '--max-turns'" in res.stderr


def test_a_negative_max_tool_repetitions_is_rejected(tmp_path):
    res = _run(tmp_path, [GLOB], "--max-tool-repetitions", "-1")
    assert res.returncode == 2
    assert "Invalid value for '--max-tool-repetitions'" in res.stderr


def test_a_run_that_keeps_repeating_a_blocked_call_ends_with_max_tool_repetitions(tmp_path):
    # the model sees the block as the call's result (the match step echoes it back), and a run that keeps repeating
    # the call ends with its own error and exit code 1, like the max_turns cap
    seen = {"type": "text", "text": "SAW-BLOCK ", "match": "blocked: identical call repeated 2 times in a row"}
    res = _run(tmp_path, [seen, GLOB], "--max-tool-repetitions", "2", "--json")
    assert res.returncode == 1, res.stderr
    result = json.loads(res.stdout.strip().splitlines()[-1])
    assert result["error"] == "max_tool_repetitions"
    assert f"stopped after {REPEAT_BLOCK_STOP + 1} blocked calls" in result["message"]
    assert "SAW-BLOCK" in result["text"]
    assert "--max-tool-repetitions" in result["text"]


@pytest.mark.parametrize("limit", [4, 5, 10])
def test_the_flag_takes_precedence_over_the_default_loop_guard(tmp_path, limit):
    # the default guard stops a turn at the 4th identical call; with the flag set, a larger N must still block and
    # end the run with its own error and exit code 1, not a silent success
    res = _run(tmp_path, [GLOB], "--max-tool-repetitions", str(limit), "--json")
    assert res.returncode == 1, res.stderr
    result = json.loads(res.stdout.strip().splitlines()[-1])
    assert result["error"] == "max_tool_repetitions"
    assert result["message"].startswith(f"stopped after {REPEAT_BLOCK_STOP + 1} blocked calls")
    assert f"repeated {limit} times in a row" in result["tools"][-1]["result"]


def test_a_max_tool_repetitions_of_one_is_rejected(tmp_path):
    res = _run(tmp_path, [GLOB], "--max-tool-repetitions", "1")
    assert res.returncode == 2
    assert "use 0 to disable or a value >= 2" in res.stderr


def test_the_repetition_block_is_off_by_default(tmp_path):
    # existing behaviour: the loop guard warns, then stops the turn (not an error); nothing is blocked
    res = _run(tmp_path, [GLOB], "--json")
    assert res.returncode == 0, res.stderr
    result = json.loads(res.stdout.strip().splitlines()[-1])
    assert "error" not in result and "blocked" not in json.dumps(result)
    assert result["text"] == "" and result["tools"][-1]["result"] == "(no files)"


def test_the_blocker_blocks_the_nth_identical_call_and_not_a_differing_one():
    blocker = RepeatBlocker(3)
    assert [blocker.blocks("read", {"path": "a"}) for _ in range(2)] == [False, False]
    assert blocker.blocks("read", {"path": "b"}) is False  # different arguments: a new run of calls
    assert blocker.blocks("read", {"path": "b"}) is False
    assert blocker.blocks("read", {"path": "b"}) is True  # the 3rd identical call in a row
    assert blocker.blocks("read", {"path": "b"}) is True  # ... and every identical one after it


def test_identical_means_same_tool_and_canonical_arguments():
    blocker = RepeatBlocker(2)
    assert blocker.blocks("grep", {"a": 1, "b": "x"}) is False
    assert blocker.blocks("grep", {"b": "x", "a": 1}) is True  # key order does not matter
    assert blocker.blocks("glob", {"b": "x", "a": 1}) is False  # another tool is another call


def test_a_different_call_resets_the_count():
    blocker = RepeatBlocker(2)
    assert blocker.blocks("read", {"path": "a"}) is False
    assert blocker.blocks("read", {"path": "a"}) is True
    assert blocker.blocks("ls", {}) is False
    assert blocker.blocks("read", {"path": "a"}) is False  # counted afresh after the different call


def test_the_run_is_exhausted_after_the_bounded_number_of_blocks():
    blocker = RepeatBlocker(1)
    for _ in range(REPEAT_BLOCK_STOP):
        assert blocker.blocks("ls", {}) is True
    assert not blocker.exhausted
    blocker.blocks("ls", {})
    assert blocker.exhausted and blocker.blocked == REPEAT_BLOCK_STOP + 1


def test_zero_turns_the_blocker_off():
    blocker = RepeatBlocker(0)
    assert not any(blocker.blocks("ls", {}) for _ in range(10))
    assert not blocker.exhausted
