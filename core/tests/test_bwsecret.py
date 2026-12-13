"""Secret refs: ``env:NAME`` / ``bw:ITEM`` resolve at runtime and the value never shows in str, repr, logs or errors."""

from __future__ import annotations

import logging
import subprocess
from types import SimpleNamespace

import pytest

from k3code import bwsecret
from k3code.bwsecret import SecretValue, clear_cache, describe, resolve_secret

FAKE = "FAKE-SECRET-VALUE"
SESSION = "FAKE-BW-SESSION-TOKEN"


@pytest.fixture(autouse=True)
def _fresh_cache():
    clear_cache()
    yield
    clear_cache()


class FakeRunner:
    def __init__(self, *, stdout=FAKE + "\n", returncode=0, raises=None):
        self.stdout, self.returncode, self.raises = stdout, returncode, raises
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.raises is not None:
            raise self.raises
        return SimpleNamespace(returncode=self.returncode, stdout=self.stdout, stderr="")


def test_env_ref_reads_the_given_environment():
    value = resolve_secret("env:MY_TOKEN", environ={"MY_TOKEN": FAKE})
    assert isinstance(value, SecretValue)
    assert value == FAKE
    assert value.reveal() == FAKE and type(value.reveal()) is str


def test_env_ref_missing_or_empty_is_none():
    assert resolve_secret("env:MY_TOKEN", environ={}) is None
    assert resolve_secret("env:MY_TOKEN", environ={"MY_TOKEN": ""}) is None


def test_bw_ref_runs_bw_with_an_argument_list_and_strips_the_newline():
    runner = FakeRunner()
    value = resolve_secret("bw:github-keno", environ={}, runner=runner)
    assert value == FAKE
    argv, kwargs = runner.calls[0]
    assert argv == ["bw", "get", "password", "github-keno", "--nointeraction"]
    assert kwargs["timeout"] == 10
    assert not kwargs.get("shell")


def test_item_with_spaces_stays_one_argument():
    runner = FakeRunner()
    resolve_secret("bw:My Item.v2", environ={}, runner=runner)
    assert runner.calls[0][0][3] == "My Item.v2"


def test_bw_session_goes_through_the_child_environment_never_argv():
    runner = FakeRunner()
    resolve_secret("bw:item", environ={"BW_SESSION": SESSION, "PATH": "/usr/bin"}, runner=runner)
    argv, kwargs = runner.calls[0]
    assert kwargs["env"]["BW_SESSION"] == SESSION
    assert all(SESSION not in arg and arg != "--session" for arg in argv)


def test_default_runner_uses_subprocess_without_shell(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"], seen["kwargs"] = argv, kwargs
        return subprocess.CompletedProcess(argv, 0, stdout=FAKE + "\n", stderr="")

    monkeypatch.setattr(bwsecret.subprocess, "run", fake_run)
    assert resolve_secret("bw:item", environ={"BW_SESSION": SESSION}) == FAKE
    assert isinstance(seen["argv"], list) and seen["argv"][0] == "bw"
    assert not seen["kwargs"].get("shell")
    assert seen["kwargs"]["timeout"] == 10 and seen["kwargs"]["check"] is False
    assert seen["kwargs"]["env"]["BW_SESSION"] == SESSION


def test_missing_bw_binary_is_none(tmp_path):
    assert resolve_secret("bw:item", environ={"PATH": str(tmp_path)}) is None


def test_runner_file_not_found_is_none():
    assert resolve_secret("bw:item", environ={}, runner=FakeRunner(raises=FileNotFoundError("bw"))) is None


@pytest.mark.parametrize(
    ("returncode", "stdout"), [(1, "You are not logged in.\n"), (1, "Not found.\n"), (0, ""), (0, "\n")]
)
def test_locked_missing_or_empty_is_none(returncode, stdout):
    assert resolve_secret("bw:item", environ={}, runner=FakeRunner(returncode=returncode, stdout=stdout)) is None


def test_nonzero_exit_never_returns_its_output():
    runner = FakeRunner(returncode=1, stdout=FAKE + "\n")
    assert resolve_secret("bw:item", environ={}, runner=runner) is None


def test_timeout_is_none_and_leaks_nothing(caplog, capsys):
    caplog.set_level(logging.DEBUG)
    runner = FakeRunner(raises=subprocess.TimeoutExpired(["bw"], 10, output=FAKE))
    assert resolve_secret("bw:item", environ={}, runner=runner) is None
    out, err = capsys.readouterr()
    assert FAKE not in out + err + caplog.text


def test_bytes_output_is_decoded():
    assert resolve_secret("bw:item", environ={}, runner=FakeRunner(stdout=(FAKE + "\r\n").encode())) == FAKE


def test_success_is_cached_until_clear_cache():
    runner = FakeRunner()
    first = resolve_secret("bw:item", environ={}, runner=runner)
    second = resolve_secret("bw:item", environ={}, runner=runner)
    assert first == second == FAKE
    assert len(runner.calls) == 1
    clear_cache()
    resolve_secret("bw:item", environ={}, runner=runner)
    assert len(runner.calls) == 2


def test_failure_is_not_cached():
    assert resolve_secret("bw:item", environ={}, runner=FakeRunner(returncode=1, stdout="")) is None
    assert resolve_secret("bw:item", environ={}, runner=FakeRunner()) == FAKE


def test_secret_value_never_prints_its_value(caplog):
    value = resolve_secret("bw:item", environ={}, runner=FakeRunner())
    caplog.set_level(logging.DEBUG)
    logging.getLogger("test").warning("got %s %r", value, value)
    shown = [str(value), repr(value), f"{value}", f"{value!r}", f"{value:>30}", str([value]), caplog.text]
    assert all(FAKE not in s for s in shown)
    assert "<secret>" in str(value) and "<secret>" in repr(value)


@pytest.mark.parametrize(
    "ref",
    [
        "",
        "bw:",
        "env:",
        "file:/etc/passwd",
        "bw:item;rm -rf /",
        "bw:$(id)",
        "bw:item\n",
        "bw:--session",
        "bw:-x",
        "bw:" + "a" * 129,
        f"bw:{FAKE}|cat",
        f"ENV:{FAKE}",
        None,
        42,
    ],
)
def test_invalid_refs_are_rejected_without_echo(ref):
    with pytest.raises(ValueError) as excinfo:
        resolve_secret(ref, environ={}, runner=FakeRunner())
    assert FAKE not in str(excinfo.value) and "rm -rf" not in str(excinfo.value)
    assert excinfo.value.__cause__ is None
    with pytest.raises(ValueError):
        describe(ref)


def test_describe_is_a_safe_label():
    assert describe("env:MY_TOKEN") == "env:MY_TOKEN"
    assert describe("bw:My Item") == "bw:My Item"
