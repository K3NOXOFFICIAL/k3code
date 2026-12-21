"""`k3code term`: the shell snippet, the per-window/named session map and the headless run it drives."""

from __future__ import annotations

import shutil
import stat
import subprocess

import pytest
from click.testing import CliRunner

from k3code import cli, term

HOSTILE = '"; rm -rf ~ #'


@pytest.fixture
def home(tmp_path, monkeypatch):
    k3home = tmp_path / "k3home"
    k3home.mkdir()
    (k3home / "config.yaml").write_text(
        "providers:\n- name: fake\n  kind: openai\n  base_url: http://fake\n  api_key_env: K3_TEST_KEY\n"
        "  models: {default: m}\n"
    )
    monkeypatch.setenv("K3CODE_HOME", str(k3home))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("K3_TEST_KEY", "x")
    monkeypatch.delenv(term.KEY_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    return k3home


@pytest.fixture
def runs(monkeypatch):
    calls: list[dict] = []

    async def fake_headless(prompt, **kw):
        calls.append({"prompt": prompt, **kw})
        return {"text": "ok\n"}

    monkeypatch.setattr(cli, "_run_headless", fake_headless)
    return calls


def _invoke(args, **kw):
    return CliRunner().invoke(cli.cli, args, catch_exceptions=False, **kw)


# ── init ──


@pytest.mark.parametrize("shell", term.SHELLS)
def test_init_defines_the_function_and_exports_the_key_once(home, shell):
    res = _invoke(["term", "init", shell])
    assert res.exit_code == 0, res.output
    out = res.output
    assert ("alias @k3='noglob _k3_term_k3'" if shell == "zsh" else "function @k3") in out
    assert out.count(term.KEY_ENV + (" " if shell == "fish" else "=")) == 1
    assert "term run --key" in out


def test_init_gives_each_window_its_own_key(home):
    first, second = (_invoke(["term", "init", "bash"]).output for _ in range(2))
    assert first != second


def test_init_with_a_name_shares_one_session_and_exports_nothing(home):
    out = _invoke(["term", "init", "zsh", "--name", "work"]).output
    assert "term run --name work" in out
    assert term.KEY_ENV + "=" not in out


@pytest.mark.parametrize("bad", ["a b", "../x", "$(x)", "", "..", "x" * 65, "a;b"])
def test_init_rejects_an_unsafe_name(home, bad):
    res = CliRunner().invoke(cli.cli, ["term", "init", "bash", "--name", bad])
    assert res.exit_code == 2
    assert "invalid name" in res.output


@pytest.mark.parametrize("bad", ["a b", "$(x)", "@", "1x", "x;y"])
def test_init_rejects_an_unsafe_prefix(home, bad):
    res = CliRunner().invoke(cli.cli, ["term", "init", "bash", "--prefix", bad])
    assert res.exit_code == 2
    assert "invalid prefix" in res.output


@pytest.mark.parametrize("shell", term.SHELLS)
def test_init_output_is_valid_shell_syntax(home, tmp_path, shell):
    exe = shutil.which(shell)
    if exe is None:
        pytest.skip(f"{shell} is not installed")
    script = tmp_path / f"snippet.{shell}"
    script.write_text(_invoke(["term", "init", shell]).output)
    res = subprocess.run([exe, "-n", str(script)], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr


def test_bash_function_passes_the_prompt_as_one_argument_and_reuses_the_key(home, tmp_path):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not installed")
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "k3code"
    stub.write_text('#!/bin/sh\nfor a in "$@"; do printf "<%s>" "$a"; done; echo\n')
    stub.chmod(0o755)
    script = tmp_path / "snippet.bash"
    script.write_text(_invoke(["term", "init", "bash"]).output)
    env = {"PATH": f"{stub_dir}:/usr/bin:/bin", "HOME": str(tmp_path)}
    cmd = f". {script}; @k3 {HOSTILE!r} two; @k3 again"
    res = subprocess.run([bash, "--noprofile", "--norc", "-c", cmd], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    first, second = res.stdout.splitlines()
    key = first.split("><")[3]
    assert first == f"<term><run><--key><{key}><--><{HOSTILE} two>"
    assert second == f"<term><run><--key><{key}><--><again>"


# ── run ──


def test_run_creates_then_continues_the_same_session_for_a_key(home, runs):
    assert _invoke(["term", "run", "--key", "w1", "--", "first"]).exit_code == 0
    assert _invoke(["term", "run", "--key", "w1", "--", "second"]).exit_code == 0
    assert runs[0]["session"] == runs[1]["session"]
    assert runs[0]["session"].startswith("term-")
    # continue, never crash recovery: --resume re-runs open calls and drops the new prompt
    assert [(r["resume"], r["continue_session"]) for r in runs] == [(False, True), (False, True)]


def test_run_uses_another_session_for_another_key_or_name(home, runs):
    _invoke(["term", "run", "--key", "w1", "--", "a"])
    _invoke(["term", "run", "--key", "w2", "--", "b"])
    _invoke(["term", "run", "--name", "w1", "--", "c"])
    assert len({r["session"] for r in runs}) == 3


def test_run_reads_the_window_key_from_the_environment(home, runs, monkeypatch):
    monkeypatch.setenv(term.KEY_ENV, "envkey")
    _invoke(["term", "run", "--", "a"])
    _invoke(["term", "run", "--key", "envkey", "--", "b"])
    assert runs[0]["session"] == runs[1]["session"]


def test_run_without_a_key_or_name_is_a_usage_error(home, runs):
    res = CliRunner().invoke(cli.cli, ["term", "run", "--", "hi"])
    assert res.exit_code == 2
    assert "no terminal session" in res.output
    assert runs == []


def test_run_rejects_a_traversal_key(home, runs):
    res = CliRunner().invoke(cli.cli, ["term", "run", "--key", "../x", "--", "hi"])
    assert res.exit_code == 2
    assert runs == []


def test_run_passes_a_hostile_prompt_verbatim_as_one_argument(home, runs):
    _invoke(["term", "run", "--key", "w1", "--", HOSTILE])
    assert runs[0]["prompt"] == HOSTILE


def test_run_reads_the_prompt_from_piped_stdin(home, runs):
    res = _invoke(["term", "run", "--key", "w1"], input="from stdin\n")
    assert res.exit_code == 0, res.output
    assert runs[0]["prompt"] == "from stdin"


def test_a_lone_dash_is_the_prompt_and_stdin_is_not_read(home, runs):
    res = _invoke(["term", "run", "--key", "w1", "--", "-"], input="")
    assert res.exit_code == 0, res.output
    assert runs[0]["prompt"] == "-"


def test_run_forwards_the_exit_code(home, monkeypatch):
    async def failing(prompt, **kw):
        return {"error": "gave_up", "message": "offline"}

    monkeypatch.setattr(cli, "_run_headless", failing)
    res = CliRunner().invoke(cli.cli, ["term", "run", "--key", "w1", "--", "hi"])
    assert res.exit_code == 75


def test_the_map_file_is_owner_only(home, runs):
    _invoke(["term", "run", "--key", "w1", "--", "hi"])
    path = home / "term" / "sessions.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_a_foreign_session_id_in_the_map_is_ignored(home, runs):
    (home / "term").mkdir(mode=0o700)
    (home / "term" / "sessions.json").write_text('{"key:w1": "../../etc/passwd"}')
    _invoke(["term", "run", "--key", "w1", "--", "hi"])
    assert runs[0]["session"].startswith("term-")
    assert runs[0]["resume"] is False


def test_an_unreadable_map_is_moved_aside_not_overwritten(home, runs):
    (home / "term").mkdir(mode=0o700)
    (home / "term" / "sessions.json").write_text('{"key:w1": "term-0123456789ab",')
    _invoke(["term", "run", "--key", "w2", "--", "hi"])
    corrupt = home / "term" / "sessions.json.corrupt"
    assert corrupt.read_text() == '{"key:w1": "term-0123456789ab",'
    assert stat.S_IMODE(corrupt.stat().st_mode) == 0o600
    assert term.lookup("key:w2") == runs[0]["session"]


def test_two_windows_starting_at_once_both_keep_their_session(home, monkeypatch):
    import threading
    import time

    real_load = term._load

    def slow_load():
        found = real_load()
        time.sleep(0.2)  # widen the read-modify-write window: without the lock both writers start from {}
        return found

    monkeypatch.setattr(term, "_load", slow_load)
    threads = [threading.Thread(target=term.resolve, args=(f"key:w{i}",)) for i in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    monkeypatch.setattr(term, "_load", real_load)
    assert term.lookup("key:w1") and term.lookup("key:w2")
    assert stat.S_IMODE((home / "term" / "sessions.json.lock").stat().st_mode) == 0o600


ZSH_SNIPPET = """# k3code shell integration (zsh); load it with: eval "$(k3code term init zsh)"
function _k3_term_ask_me {
    local IFS=' '
    command k3code term run --name proj -- "$*"
}
alias ask-me='noglob _k3_term_ask_me'
"""

FISH_SNIPPET = """# k3code shell integration (fish); load it with: k3code term init fish | source
function @k3
    command k3code term run --name proj -- "$argv"
end
"""


def test_zsh_snippet_turns_off_globbing_for_the_words():
    assert term.snippet("zsh", name="proj", prefix="ask-me") == ZSH_SNIPPET


def test_fish_snippet_text():
    assert term.snippet("fish", name="proj") == FISH_SNIPPET


# ── info ──


def test_info_is_silent_when_there_is_no_session(home, monkeypatch):
    assert _invoke(["term", "info"]).output == ""
    monkeypatch.setenv(term.KEY_ENV, "w1")
    res = _invoke(["term", "info"])
    assert (res.exit_code, res.output) == (0, "")


def test_info_names_the_session_and_counts_its_messages(home, runs, monkeypatch):
    monkeypatch.setenv(term.KEY_ENV, "w1")
    _invoke(["term", "run", "--", "hi"])
    sid = runs[0]["session"]
    (home / "journal").mkdir(exist_ok=True)
    (home / "journal" / f"{sid}.messages.json").write_text('{"role":"system"}\n{"role":"user"}\n')
    assert _invoke(["term", "info"]).output == f"k3:{sid.removeprefix('term-')[:6]} (2 msgs)\n"
    _invoke(["term", "run", "--name", "proj", "--", "hi"])
    assert _invoke(["term", "info", "--name", "proj"]).output == "k3:proj (0 msgs)\n"


def test_named_snippet_is_never_built_from_an_unchecked_name():
    with pytest.raises(ValueError):
        term.snippet("bash", name="x'; rm -rf ~; '")
    assert term.map_key(name=None, key="a.b-c_d") == "key:a.b-c_d"
