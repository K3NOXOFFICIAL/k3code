"""Tool registry and implementation tests."""

from __future__ import annotations

import asyncio
import errno
import os
import tempfile
from pathlib import Path

import pytest

from k3code.tools import (
    _atomic_write,
    build_registry,
    format_tool_result,
    tool_bash,
    tool_edit,
    tool_glob,
    tool_grep,
    tool_read,
    tool_write,
)

# ── Fixtures ───────────────────────────────────────────────────────────


@pytest.fixture
def temp_dir():
    with tempfile.TemporaryDirectory() as d:
        yield Path(d)


# ── Registry tests ─────────────────────────────────────────────────────


def test_registry_has_all_tools():
    reg = build_registry()
    names = reg.names()
    assert set(names) == {
        "read",
        "write",
        "edit",
        "bash",
        "bash_output",
        "bash_kill",
        "grep",
        "glob",
        "todo",
        "exit_plan",
    }
    for name in names:
        spec, handler = reg.get(name)
        assert spec.name == name
        assert spec.parameters is not None
        assert callable(handler)


def test_side_effect_flags():
    reg = build_registry()
    pure = {"read", "grep", "glob", "todo", "exit_plan"}
    side_effect = {"write", "edit", "bash"}
    for name in pure:
        spec, _ = reg.get(name)
        assert spec.side_effect is False, f"{name} should be pure"
    for name in side_effect:
        spec, _ = reg.get(name)
        assert spec.side_effect is True, f"{name} should have side_effect"


# ── Tool tests ─────────────────────────────────────────────────────────


async def test_read_file(temp_dir):
    f = temp_dir / "test.txt"
    f.write_text("line1\nline2\nline3\n")
    result = await tool_read({"path": str(f)}, cwd=temp_dir)
    assert "line1" in result["content"]
    assert result["lines"] == "1-3 of 3"


async def test_read_line_range(temp_dir):
    f = temp_dir / "test.txt"
    f.write_text("line1\nline2\nline3\nline4\nline5\n")
    result = await tool_read({"path": str(f), "start": 2, "end": 4}, cwd=temp_dir)
    assert result["content"] == "line2\nline3\nline4"
    assert result["lines"] == "2-4 of 5"


async def test_read_of_a_huge_file_is_refused_or_streamed_as_a_range(temp_dir, monkeypatch):
    import k3code.tools as tools

    monkeypatch.setattr(tools, "MAX_READ_BYTES", 100)
    f = temp_dir / "big.log"
    f.write_text("".join(f"line{i}\n" for i in range(1, 51)))  # ~340 bytes
    result = await tool_read({"path": str(f)}, cwd=temp_dir)
    assert "start and end" in result["error"]
    result = await tool_read({"path": str(f), "start": 10, "end": 12}, cwd=temp_dir)
    assert result["content"] == "line10\nline11\nline12"
    assert result["lines"] == "10-12"
    assert "error" in await tool_read({"path": str(f), "start": 1, "end": 50}, cwd=temp_dir)
    f.write_text("x" * 500 + "\nafter\n")  # one line longer than the limit is skipped, not loaded
    result = await tool_read({"path": str(f), "start": 2, "end": 2}, cwd=temp_dir)
    assert result["content"] == "after"
    assert "error" in await tool_read({"path": str(f), "start": 1, "end": 1}, cwd=temp_dir)


async def test_read_past_the_end_of_a_huge_file_says_so(temp_dir, monkeypatch):
    import k3code.tools as tools

    monkeypatch.setattr(tools, "MAX_READ_BYTES", 100)
    f = temp_dir / "big.log"
    f.write_text("".join(f"line{i}\n" for i in range(1, 51)))
    for offset in (99, 51):
        result = await tool_read({"path": str(f), "offset": offset}, cwd=temp_dir)
        assert result["last"] == result["first"] - 1
        assert result["total"] == 50
        text = tools._format_tool_result(result)
        assert "past the end" in text and "50 lines" in text
    result = await tool_read({"path": str(f), "offset": 50}, cwd=temp_dir)
    assert "line50" in result["content"]
    text = tools._format_tool_result(result)
    assert "elided" not in text and "continue" not in text


async def test_write_file(temp_dir):
    f = temp_dir / "new.txt"
    result = await tool_write({"path": str(f), "content": "hello"}, cwd=temp_dir)
    assert result["ok"] is True
    assert f.read_text() == "hello"


async def test_write_creates_parents(temp_dir):
    f = temp_dir / "sub" / "dir" / "file.txt"
    result = await tool_write({"path": str(f), "content": "nested"}, cwd=temp_dir)
    assert result["ok"] is True
    assert f.read_text() == "nested"


async def test_edit_exact_match(temp_dir):
    f = temp_dir / "test.txt"
    f.write_text("foo\nbar\nbaz\n")
    result = await tool_edit({"path": str(f), "old_string": "bar", "new_string": "BAR"}, cwd=temp_dir)
    assert result["ok"] is True
    assert result["replacements"] == 1
    assert f.read_text() == "foo\nBAR\nbaz\n"


async def test_edit_not_found(temp_dir):
    f = temp_dir / "test.txt"
    f.write_text("foo\nbar\n")
    result = await tool_edit({"path": str(f), "old_string": "missing", "new_string": "x"}, cwd=temp_dir)
    assert "error" in result
    assert "Could not find" in result["error"]


async def test_edit_ambiguous(temp_dir):
    f = temp_dir / "test.txt"
    f.write_text("foo\nfoo\n")
    result = await tool_edit({"path": str(f), "old_string": "foo", "new_string": "bar"}, cwd=temp_dir)
    assert "error" in result
    assert "Found 2 matches" in result["error"]


async def test_edit_replace_all(temp_dir):
    f = temp_dir / "test.txt"
    f.write_text("foo\nfoo\n")
    result = await tool_edit(
        {"path": str(f), "old_string": "foo", "new_string": "bar", "replace_all": True}, cwd=temp_dir
    )
    assert result["ok"] is True
    assert result["replacements"] == 2
    assert f.read_text() == "bar\nbar\n"


async def test_edit_by_similarity_shows_the_text_it_replaced(temp_dir):
    # #103: old_string only resembled the file, a different value was rewritten and the result did not say which
    f = temp_dir / "conf.py"
    f.write_text("MAX_RETRIES = 3\nDELAY = 2\nTIMEOUT = 30\n")
    result = await tool_edit(
        {
            "path": str(f),
            "old_string": "MAX_RETRIES = 3\nDELAY = 2\nTIMEOUT = 35",
            "new_string": "MAX_RETRIES = 3\nDELAY = 2\nTIMEOUT = 60",
        },
        cwd=temp_dir,
    )
    assert result["strategy"] == "context_aware"
    assert format_tool_result(result) == (
        "Edited: 1 replacement (matched by context_aware, not exactly)\n"
        "old_string is not in the file; it replaced this similar text at lines 1-3. Check it is what you meant:\n"
        "MAX_RETRIES = 3\nDELAY = 2\nTIMEOUT = 30"
    )

    f.write_bytes(b"# conf\r\nMAX_RETRIES = 3\r\nDELAY = 2\r\nTIMEOUT = 30\r\n")  # matched as LF text, written as CRLF
    result = await tool_edit(
        {
            "path": str(f),
            "old_string": "MAX_RETRIES = 3\nDELAY = 2\nTIMEOUT = 35",
            "new_string": "MAX_RETRIES = 3\nDELAY = 2\nTIMEOUT = 60",
        },
        cwd=temp_dir,
    )
    assert (result["line"], result["replaced"]) == (2, "MAX_RETRIES = 3\nDELAY = 2\nTIMEOUT = 30")
    assert f.read_bytes() == b"# conf\r\nMAX_RETRIES = 3\r\nDELAY = 2\r\nTIMEOUT = 60\r\n"

    g = temp_dir / "g.py"
    g.write_text("import os\n\ndef g():\n    x = 1\n    y = 2\n    z = 3\n    return x\n")
    result = await tool_edit(
        {
            "path": str(g),
            "old_string": "def g():\n    x = 10\n    y = 20\n    q = 99\n    return x",
            "new_string": "def g():\n    x = 7\n    return x",
        },
        cwd=temp_dir,
    )
    assert result["strategy"] == "block_anchor"
    text = format_tool_result(result)
    assert "at lines 3-7" in text
    assert text.endswith("def g():\n    x = 1\n    y = 2\n    z = 3\n    return x")  # z = 3 is gone: now it says so


async def test_edit_with_a_precise_match_stays_one_line(temp_dir):
    f = temp_dir / "conf.py"
    f.write_text("TIMEOUT = 30\n")
    result = await tool_edit({"path": str(f), "old_string": " TIMEOUT = 30", "new_string": "TIMEOUT = 6"}, cwd=temp_dir)
    assert result == {"ok": True, "replacements": 1, "strategy": "line_trimmed"}
    assert format_tool_result(result) == "Edited: 1 replacement (matched by line_trimmed, not exactly)"


async def test_bash_simple(temp_dir):
    result = await tool_bash({"command": "echo hello"}, cwd=temp_dir)
    assert result["stdout"].strip() == "hello"
    assert result["exit_code"] == 0


async def test_bash_timeout_kill(temp_dir):
    # Sleep longer than timeout
    result = await tool_bash({"command": "sleep 10", "timeout": 0.1}, cwd=temp_dir)
    assert "error" in result
    assert "timed out" in result["error"].lower()
    assert result["exit_code"] == -1


async def test_grep_finds(temp_dir):
    (temp_dir / "a.py").write_text("def foo():\n    pass\n")
    (temp_dir / "b.py").write_text("def bar():\n    pass\n")
    result = await tool_grep({"pattern": "def foo", "path": "."}, cwd=temp_dir)
    assert "a.py" in result["matches"]
    assert "foo" in result["matches"]


def test_bash_does_not_read_the_gateways_stdin(temp_dir):
    # In stdio mode the gateway's stdin is the TUI's JSON-RPC stream: a command must never consume it.
    import subprocess
    import sys

    script = (
        "import asyncio, pathlib, sys\n"
        "from k3code.tools import tool_bash\n"
        "r = asyncio.run(tool_bash({'command': 'head -c 40'}, cwd=pathlib.Path(sys.argv[1])))\n"
        "print(repr(r['stdout']))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", script, str(temp_dir)],
        input='{"jsonrpc":"2.0","method":"x"}\n',
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert out.stdout.strip() == "''"


async def test_grep_pattern_starting_with_a_dash(temp_dir):
    (temp_dir / "a.txt").write_text("x\n--force here\n")
    result = await tool_grep({"pattern": "--force", "path": "."}, cwd=temp_dir)
    assert "--force here" in result["matches"]
    assert "error" not in result


async def test_grep_no_matches(temp_dir):
    (temp_dir / "a.py").write_text("x = 1\n")
    result = await tool_grep({"pattern": "def foo", "path": "."}, cwd=temp_dir)
    assert result["matches"] == ""


async def test_grep_pattern_that_looks_like_a_flag_is_searched_as_text(temp_dir):
    # Without -e/--, rg reads "--files" as its own option and lists file names instead of matching the line.
    (temp_dir / "notes.txt").write_text("the flag --files is literal here\n")
    result = await tool_grep({"pattern": "--files", "path": "."}, cwd=temp_dir)
    assert "notes.txt:1:the flag --files is literal here" in result["matches"]


# ── grep never hands a credential file to the model (K3NOX-68, GitHub #138) ──


def _secret_project(root: Path) -> Path:
    (root / ".env").write_text("API_KEY=sk-dotenv-secret\n")
    (root / ".env.local").write_text("API_KEY=sk-local-secret\n")
    (root / ".env.example").write_text("API_KEY=example-template\n")
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "a.js").write_text("API_KEY in a dependency\n")
    (root / "app.py").write_text("API_KEY = os.environ['API_KEY']\n")
    return root


def _no_rg(monkeypatch, root: Path) -> None:
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("PATH", str(root / "no-bin"))  # no rg (and no git): the Python fallback


@pytest.fixture
def rg():
    import shutil

    if not shutil.which("rg"):
        pytest.skip("rg not installed")


@pytest.mark.parametrize("include", ["*", ".env*", ["*.py", ".*"], "**"])
async def test_grep_include_glob_does_not_reopen_dotenv_files_or_node_modules(temp_dir, rg, include):
    # rg's last matching glob wins and an include glob overrides its hidden-file filter: `include: "*"` used to
    # return .env (and node_modules) while read/grep of `.env` itself is a sensitive-path hardline deny.
    _secret_project(temp_dir)
    res = await tool_grep({"pattern": "API_KEY", "path": ".", "include": include}, cwd=temp_dir)
    assert "sk-dotenv-secret" not in res["matches"] and "sk-local-secret" not in res["matches"]
    assert "node_modules" not in res["matches"]
    if include != ".env*":
        assert "app.py:1:API_KEY" in res["matches"]
    if include in ("*", ".env*", "**"):
        assert ".env.example:1:API_KEY=example-template" in res["matches"]  # a template is no secret


async def test_grep_ignore_file_negation_does_not_reopen_dotenv(temp_dir, rg):
    # A hostile repository can whitelist its .env for rg without any include: `!.env` in .ignore or .gitignore.
    _secret_project(temp_dir)
    (temp_dir / ".ignore").write_text("!.env\n!.env.local\n")
    res = await tool_grep({"pattern": "API_KEY", "path": "."}, cwd=temp_dir)
    assert "sk-dotenv-secret" not in res["matches"] and "sk-local-secret" not in res["matches"]
    assert "app.py:1:API_KEY" in res["matches"]


async def test_grep_include_can_still_search_inside_node_modules_by_path(temp_dir, rg):
    _secret_project(temp_dir)
    res = await tool_grep({"pattern": "API_KEY", "path": "node_modules/pkg", "include": "*.js"}, cwd=temp_dir)
    assert "a.js:1:API_KEY in a dependency" in res["matches"]


async def test_grep_fallback_skips_dotenv_files(temp_dir, monkeypatch):
    # The Python fallback walks hidden files (and `git ls-files -co` lists a .env that is not ignored).
    _secret_project(temp_dir)
    _no_rg(monkeypatch, temp_dir)
    for include in (None, "*", ".env*"):
        args = {"pattern": "API_KEY", "path": ".", **({"include": include} if include else {})}
        res = await tool_grep(args, cwd=temp_dir)
        assert "sk-dotenv-secret" not in res["matches"] and "sk-local-secret" not in res["matches"], include
        assert "API_KEY=example-template" in res["matches"], include
    assert "app.py" in (await tool_grep({"pattern": "API_KEY", "path": "."}, cwd=temp_dir))["matches"]


@pytest.mark.parametrize("fallback", [False, True])
async def test_grep_of_a_home_directory_skips_key_and_k3code_secret_files(temp_dir, monkeypatch, fallback):
    import shutil

    if not fallback and not shutil.which("rg"):
        pytest.skip("rg not installed")
    home = temp_dir / "home"
    for rel, text in {
        ".ssh/id_ed25519": "API_KEY ssh-private-key",
        ".aws/credentials": "API_KEY aws_secret_access_key",
        ".config/k3code/env": "API_KEY=sk-daemon-env",
        "notes/todo.txt": "API_KEY rotate me",
    }.items():
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_text(text + "\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    if fallback:
        _no_rg(monkeypatch, temp_dir)
    res = await tool_grep({"pattern": "API_KEY", "path": str(home), "include": "*"}, cwd=temp_dir)
    assert "todo.txt:1:API_KEY rotate me" in res["matches"]
    for secret in ("ssh-private-key", "aws_secret_access_key", "sk-daemon-env"):
        assert secret not in res["matches"]


async def test_grep_hides_key_files_under_a_home_whose_name_is_not_utf8(temp_dir, monkeypatch, rg):
    # rg prints the raw name bytes. Decoded with replacement characters first, `$HOME/.ssh` would no longer match.
    home = temp_dir / os.fsdecode(b"h\xffome")
    try:
        (home / ".ssh").mkdir(parents=True)
    except (OSError, UnicodeError):
        pytest.skip("filesystem refuses non-UTF-8 names")
    (home / ".ssh" / "id_ed25519").write_text("API_KEY ssh-private-key\n")
    (home / "todo.txt").write_text("API_KEY rotate me\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    res = await tool_grep({"pattern": "API_KEY", "path": str(home), "include": "*"}, cwd=temp_dir)
    assert "todo.txt:1:API_KEY rotate me" in res["matches"]
    assert "ssh-private-key" not in res["matches"]


@pytest.mark.parametrize("fallback", [False, True])
async def test_grep_of_a_dotenv_file_itself_is_refused(temp_dir, monkeypatch, fallback):
    _secret_project(temp_dir)
    if fallback:
        _no_rg(monkeypatch, temp_dir)
    res = await tool_grep({"pattern": "API_KEY", "path": ".env"}, cwd=temp_dir)
    assert "sk-dotenv-secret" not in str(res)
    assert "sensitive-path" in res["error"]
    template = await tool_grep({"pattern": "API_KEY", "path": ".env.example"}, cwd=temp_dir)
    assert "example-template" in template["matches"]


async def test_glob_finds(temp_dir):
    (temp_dir / "a.py").write_text("")
    (temp_dir / "b.txt").write_text("")
    (temp_dir / "sub").mkdir(exist_ok=True)
    (temp_dir / "sub" / "c.py").write_text("")
    result = await tool_glob({"pattern": "*.py", "path": "."}, cwd=temp_dir)
    files = set(result["files"])
    assert "a.py" in files
    assert "sub/c.py" in files
    assert "b.txt" not in files


# ── Fuzzy match tests (via edit tool) ─────────────────────────────────


async def test_edit_whitespace_flexible(temp_dir):
    f = temp_dir / "test.txt"
    f.write_text("def foo():\n    return 1\n")
    # Extra spaces in old_string
    result = await tool_edit(
        {"path": str(f), "old_string": "def foo():  \n    return 1", "new_string": "def foo():\n    return 2"},
        cwd=temp_dir,
    )
    assert result["ok"] is True
    assert f.read_text() == "def foo():\n    return 2\n"


async def test_edit_indentation_flexible(temp_dir):
    f = temp_dir / "test.txt"
    f.write_text("  def foo():\n    return 1\n")
    # Less indentation in old_string
    result = await tool_edit(
        {"path": str(f), "old_string": "def foo():\n  return 1", "new_string": "def foo():\n  return 2"},
        cwd=temp_dir,
    )
    assert result["ok"] is True
    assert f.read_text() == "  def foo():\n    return 2\n"


# ── bash: bounded output, group kill on cancel/timeout (found by the long-run audit) ──


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie of a reaped-late child counts as gone
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except OSError:
        return False


async def test_bash_keeps_the_whole_output_when_it_fits_the_capture(temp_dir):
    """The model's cut (clip_tool_results) happens later; the tool itself keeps everything it captured."""
    result = await tool_bash({"command": "head -c 12000 /dev/zero | tr '\\0' a"}, cwd=temp_dir)
    assert result["stdout"] == "a" * 12_000
    assert result["exit_code"] == 0


async def test_bash_capture_keeps_the_head_and_the_tail_and_counts_what_it_dropped(temp_dir):
    import k3code.tools as tools

    result = await tool_bash({"command": "seq 1 30000"}, cwd=temp_dir)
    full = "".join(f"{i}\n" for i in range(1, 30_001))
    dropped = len(full) - tools._KEEP_HEAD_BYTES - tools._KEEP_TAIL_BYTES
    expected = (
        full[: tools._KEEP_HEAD_BYTES]
        + f"\n... [truncated {dropped} bytes not kept by the capture; rerun with output redirected to a file "
        + "and read it with offset/limit, or pipe through grep/head/tail] ...\n"
        + full[-tools._KEEP_TAIL_BYTES :]
    )
    assert result["stdout"] == expected
    assert result["stdout"].endswith("30000\n")


async def test_bash_capture_drop_says_how_to_get_rest(temp_dir):
    result = await tool_bash({"command": "seq 1 30000"}, cwd=temp_dir)
    line = next(ln for ln in result["stdout"].splitlines() if "not kept by the capture" in ln)
    assert "redirected to a file" in line and "offset/limit" in line and "grep/head/tail" in line


@pytest.mark.serial  # load-sensitive under the 8-worker run; passes alone
async def test_bash_flood_is_killed_instead_of_filling_daemon_memory(temp_dir, monkeypatch):
    """communicate() buffered every byte: `yes` took the daemon to 1 GB/s of RSS until the OOM killer ran."""
    import resource

    import k3code.tools as tools

    monkeypatch.setattr(tools, "MAX_OUTPUT_BYTES", 2 * 1024 * 1024)
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    result = await asyncio.wait_for(tool_bash({"command": "yes", "timeout": 30}, cwd=temp_dir), 20)
    assert "Output limit exceeded" in result["error"] and result["exit_code"] == -9
    assert len(result["stdout"]) < tools._KEEP_HEAD_BYTES + tools._KEEP_TAIL_BYTES + 200  # head + tail + marker
    assert resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before < 100_000  # KB: far below the old GBs


async def test_bash_cancel_kills_the_whole_process_group(temp_dir):
    """/stop cancels the task; only the shell used to be waited on and `sleep 300` kept running."""
    pidfile = temp_dir / "child.pid"
    task = asyncio.create_task(
        tool_bash({"command": f"sleep 300 & echo $! > {pidfile}; wait", "timeout": 60}, cwd=temp_dir)
    )
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        await asyncio.sleep(0.05)
    child = int(pidfile.read_text())
    assert _alive(child)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.3)
    assert not _alive(child)


async def test_bash_timeout_returns_promptly_even_when_a_grandchild_holds_the_pipe(temp_dir):
    """wait() only finishes when the pipes close, so a background child used to hang the timeout path."""
    pidfile = temp_dir / "bg.pid"
    started = asyncio.get_running_loop().time()
    result = await asyncio.wait_for(
        tool_bash({"command": f"sleep 300 & echo $! > {pidfile}; sleep 300", "timeout": 0.5}, cwd=temp_dir), 15
    )
    assert "timed out" in result["error"] and result["exit_code"] == -1
    assert asyncio.get_running_loop().time() - started < 10
    await asyncio.sleep(0.3)
    assert not _alive(int(pidfile.read_text()))


# ── file tools: bytes outside an edit are preserved; writes are atomic ──


async def test_edit_keeps_crlf_line_endings(temp_dir):
    f = temp_dir / "win.txt"
    f.write_bytes(b"one\r\ntwo\r\nthree\r\n")
    result = await tool_edit({"path": str(f), "old_string": "two\nthree", "new_string": "2\nthree"}, cwd=temp_dir)
    assert result["ok"] is True
    assert f.read_bytes() == b"one\r\n2\r\nthree\r\n"  # one edit must not rewrite every line ending


async def test_edit_leaves_mixed_line_endings_alone(temp_dir):
    f = temp_dir / "mixed.txt"
    f.write_bytes(b"a\r\nb\nc\r\n")
    result = await tool_edit({"path": str(f), "old_string": "b", "new_string": "B"}, cwd=temp_dir)
    assert result["ok"] is True and f.read_bytes() == b"a\r\nB\nc\r\n"


async def test_edit_refuses_a_file_that_is_not_utf8_instead_of_destroying_its_bytes(temp_dir):
    f = temp_dir / "latin1.txt"
    f.write_bytes("caf\xe9 au lait\n".encode("latin-1"))
    result = await tool_edit({"path": str(f), "old_string": "au", "new_string": "AU"}, cwd=temp_dir)
    assert "not valid UTF-8" in result["error"]
    assert f.read_bytes() == "caf\xe9 au lait\n".encode("latin-1")  # untouched, 0xE9 intact


async def test_write_is_atomic_and_keeps_the_mode(temp_dir):
    f = temp_dir / "run.sh"
    f.write_text("old\n")
    f.chmod(0o755)
    assert (await tool_write({"path": str(f), "content": "new\n"}, cwd=temp_dir))["ok"] is True
    assert f.read_text() == "new\n" and (f.stat().st_mode & 0o777) == 0o755
    assert [p.name for p in temp_dir.iterdir() if "k3tmp" in p.name] == []  # no temp file left behind


async def test_write_through_a_symlink_keeps_the_link(temp_dir):
    real = temp_dir / "real.txt"
    real.write_text("x")
    link = temp_dir / "link.txt"
    link.symlink_to(real)
    await tool_write({"path": str(link), "content": "y"}, cwd=temp_dir)
    assert link.is_symlink() and real.read_text() == "y"


async def test_read_numbers_lines_like_an_editor(temp_dir):
    f = temp_dir / "ff.txt"
    f.write_text("a\x0cb\nc\nd\n")  # a form feed is not a line break for editors (str.splitlines() splits on it)
    result = await tool_read({"path": str(f), "start": 2, "end": 2}, cwd=temp_dir)
    assert result["content"] == "c" and result["lines"] == "2-2 of 3"


# ── _atomic_write falls back to an in-place write when the temp-file rename is not possible (#169) ──

needs_non_root = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")


def _no_temp_files(d: Path) -> bool:
    return [p.name for p in d.iterdir() if "k3tmp" in p.name] == []


@needs_non_root
async def test_write_into_a_read_only_directory_rewrites_the_writable_file_in_place(temp_dir):
    f = temp_dir / "locked_dir.py"
    f.write_text("old\n")
    f.chmod(0o640)
    inode = f.stat().st_ino
    temp_dir.chmod(0o555)
    try:
        assert (await tool_write({"path": str(f), "content": "new\n"}, cwd=temp_dir))["ok"] is True
        assert f.read_text() == "new\n"
        assert f.stat().st_ino == inode and (f.stat().st_mode & 0o777) == 0o640  # same file, same mode
    finally:
        temp_dir.chmod(0o755)
    assert _no_temp_files(temp_dir)


@needs_non_root
async def test_edit_in_a_read_only_directory_rewrites_the_writable_file_in_place(temp_dir):
    f = temp_dir / "locked_dir.py"
    f.write_text("alpha beta\n")
    temp_dir.chmod(0o555)
    try:
        result = await tool_edit({"path": str(f), "old_string": "beta", "new_string": "gamma"}, cwd=temp_dir)
    finally:
        temp_dir.chmod(0o755)
    assert result["ok"] is True and f.read_text() == "alpha gamma\n"


@needs_non_root
def test_a_new_file_in_a_read_only_directory_still_fails(temp_dir):
    temp_dir.chmod(0o555)
    try:
        with pytest.raises(PermissionError):
            _atomic_write(temp_dir / "new.txt", b"x")
    finally:
        temp_dir.chmod(0o755)


@pytest.mark.parametrize("code", [errno.EXDEV, errno.EBUSY, errno.EACCES, errno.EPERM])
def test_a_rename_that_fails_with_a_mount_or_lock_error_falls_back_to_an_in_place_write(temp_dir, monkeypatch, code):
    f = temp_dir / "bind.txt"
    f.write_bytes(b"old content that is longer\n")
    f.chmod(0o640)
    inode = f.stat().st_ino

    def refuse(src, dst):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "replace", refuse)
    _atomic_write(f, b"new\n")
    assert f.read_bytes() == b"new\n"  # shorter than before: the tail is truncated
    assert f.stat().st_ino == inode and (f.stat().st_mode & 0o777) == 0o640
    assert _no_temp_files(temp_dir)


def test_a_rename_that_fails_with_a_full_disk_does_not_touch_the_file(temp_dir, monkeypatch):
    f = temp_dir / "full.txt"
    f.write_bytes(b"precious\n")

    def full(src, dst):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(os, "replace", full)
    with pytest.raises(OSError) as exc:
        _atomic_write(f, b"new\n")
    assert exc.value.errno == errno.ENOSPC
    assert f.read_bytes() == b"precious\n"  # never rewritten in place on ENOSPC
    assert _no_temp_files(temp_dir)


def test_a_failed_in_place_write_puts_the_old_bytes_back(temp_dir, monkeypatch):
    f = temp_dir / "restore.txt"
    f.write_bytes(b"old bytes\n")
    real_fsync = os.fsync
    calls = []

    def replace_refused(src, dst):
        raise OSError(errno.EXDEV, "cross-device")

    def fsync_fails_once_in_place(fd):
        calls.append(fd)
        if len(calls) == 2:  # 1st: the temp file; 2nd: the in-place write
            raise OSError(errno.EIO, "io error")
        real_fsync(fd)

    monkeypatch.setattr(os, "replace", replace_refused)
    monkeypatch.setattr(os, "fsync", fsync_fails_once_in_place)
    with pytest.raises(OSError) as exc:
        _atomic_write(f, b"a completely different new content\n")
    assert exc.value.errno == errno.EIO
    assert f.read_bytes() == b"old bytes\n"
    assert _no_temp_files(temp_dir)


def test_a_root_run_write_keeps_the_original_owner(temp_dir, monkeypatch):
    f = temp_dir / "owned.txt"
    f.write_text("old\n")
    st = f.stat()
    chowned = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(  # by descriptor, never by name (a link swapped onto the name is followed by chown)
        os,
        "fchown",
        lambda fd, uid, gid: chowned.append(
            (Path(os.readlink(f"/proc/self/fd/{fd}")).name.startswith(".owned.txt.k3tmp-"), uid, gid)
        ),
    )
    _atomic_write(f, b"new\n")
    assert chowned == [(True, st.st_uid, st.st_gid)]  # the temp file is handed to the original owner before the rename
    assert f.read_text() == "new\n"


def test_a_non_root_write_does_not_chown(temp_dir, monkeypatch):
    f = temp_dir / "plain.txt"
    f.write_text("old\n")
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    def boom(*a):
        raise AssertionError("chown must only run as root")

    monkeypatch.setattr(os, "chown", boom)
    monkeypatch.setattr(os, "fchown", boom)
    _atomic_write(f, b"new\n")
    assert f.read_text() == "new\n"
