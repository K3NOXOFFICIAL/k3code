"""sudo_run: the model runs a command as root; the user confirms it and types the password in the TUI's masked popup."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sys
from types import SimpleNamespace

import pytest

from k3code import sudo_run
from k3code.permissions import decide
from k3code.permissions.engine import suggest_rules
from k3code.sudo_run import NAME
from k3code.tools import ToolRegistry
from test_ask_user_question import NO_GATE, frames
from test_autonomy_gateway import call, events, make, start

TYPED = f"pw-{secrets.token_hex(8)}"  # what the user types into the masked popup

FAKE_SUDO = """#!{python}
import json, os, sys
rec = {rec!r}
args = sys.argv[1:]
nopasswd = os.path.exists(os.path.join(rec, "nopasswd"))
ticket = os.path.join(rec, "ticket")


def note(name, **kw):
    parent = open(f"/proc/{{os.getppid()}}/cmdline", "rb").read().replace(b"\\0", b" ").decode()
    with open(os.path.join(rec, name), "w") as f:
        json.dump(
            {{
                "argv": args,
                "env": dict(os.environ),
                "parent": parent,
                "stdin_target": os.readlink("/proc/self/fd/0"),
                **kw,
            }},
            f,
        )


if "-K" in args or "-k" in args:  # forget the ticket (-k: this shell's, -K: every one)
    if os.path.exists(ticket):
        os.remove(ticket)
    with open(os.path.join(rec, "cleared"), "a") as f:
        f.write("-K" if "-K" in args else "-k")
    sys.exit(0)
if "-v" in args:  # authenticate; the password is read only when one is needed
    line = ""
    if not nopasswd:
        line = sys.stdin.readline().rstrip("\\n")
        if line != {password!r}:
            sys.stderr.write("sudo: 1 incorrect password attempt\\n")
            sys.exit(1)
    open(ticket, "w").close()
    note("auth.json", stdin=line)
    sys.exit(0)
if not (os.path.exists(ticket) or nopasswd):  # `sudo -n` without a ticket
    sys.stderr.write("sudo: a password is required\\n")
    sys.exit(1)
note("call.json")
cmd = args[args.index("--") + 1 :]
os.execvp(cmd[0], cmd)
"""


@pytest.fixture
def fake_sudo(tmp_path_factory, monkeypatch):
    """A ``sudo`` first on PATH that records its argv, env and stdin line outside K3CODE_HOME."""
    rec = tmp_path_factory.mktemp("sudo-rec")
    bindir = tmp_path_factory.mktemp("sudo-bin")
    script = bindir / "sudo"
    script.write_text(FAKE_SUDO.format(python=sys.executable, rec=str(rec), password=TYPED))
    script.chmod(0o755)
    monkeypatch.setattr("k3code.sudo_run.SUDO_DIRS", (str(bindir),))
    monkeypatch.setattr("k3code.sudo_run._is_trusted", lambda p: p.is_file())  # the fake is not root-owned or setuid
    return rec


async def gateway(tmp_path, monkeypatch, command: str, *, mode: str = "default"):
    steps = [
        {
            "type": "tool_call",
            "when": "first",
            "id": "c1",
            "name": NAME,
            "arguments": {"command": command, "reason": "r"},
        },
        {"type": "text", "when": "after_tool", "text": "done"},
    ]
    server = make(tmp_path, monkeypatch, steps, mode=mode, **NO_GATE)
    server.approval_timeout_s = 5.0
    await start(server, tmp_path)
    return server


async def turn(server, password: str | None, approve: str = "once") -> list[dict]:
    """Run one turn: answer the approval with ``approve`` and the sudo prompt with ``password``."""
    await call(server, "prompt.submit", {"text": "go"})
    task = server.session.turn_task
    seen: list[dict] = []
    for _ in range(1000):
        for f in frames(server):
            if f.get("method") in ("approval", "sudo") and f["id"] not in {s["id"] for s in seen}:
                seen.append(f)
                if f["method"] == "approval":
                    reply = {"result": {"choice": approve}}
                else:
                    reply = {"result": {"value": password} if password is not None else {}}
                await server._handle_line(json.dumps({"jsonrpc": "2.0", "id": f["id"], **reply}))
        if task.done():
            break
        await asyncio.sleep(0.01)
    await task
    return seen


def result(server) -> str:
    """The tool result as the model reads it (a bash-like result is plain text)."""
    (only,) = [e["result_text"] for e in events(server, "tool.complete") if e["name"] == NAME]
    return only


async def test_runs_outside_bwrap_with_the_password_on_stdin_only(tmp_path, monkeypatch, fake_sudo, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    server = await gateway(tmp_path, monkeypatch, "echo hi-from-root")
    approval, ask = await turn(server, TYPED)
    assert approval["method"] == "approval"
    assert approval["params"]["choices"] == ["once", "deny"]
    assert approval["params"]["allow_permanent"] is False and approval["params"]["allow_session"] is False
    assert approval["params"]["command"] == "echo hi-from-root"
    assert ask["method"] == "sudo" and ask["params"] == {
        "session_id": server.session.session_id,
        "command": "echo hi-from-root",
    }
    assert result(server) == "hi-from-root"
    auth = json.loads((fake_sudo / "auth.json").read_text())
    rec = json.loads((fake_sudo / "call.json").read_text())
    # call 1 authenticates with the password on stdin and runs no user command; call 2 runs it on the ticket
    assert auth["argv"] == ["-S", "-p", "", "-v"] and auth["stdin"] == TYPED
    assert rec["argv"] == ["-n", "--", "/bin/sh", "-c", "echo hi-from-root"]
    assert rec["stdin_target"] == "/dev/null"  # the command never sees the password pipe
    assert "bwrap" not in rec["parent"]
    # `sudo -k` ran: only this shell's ticket, not every cached login of the user
    assert (fake_sudo / "cleared").read_text() == "-k" and not (fake_sudo / "ticket").exists()
    # the password reached sudo's stdin and nothing else: argv, env, logs, files, frames, the tool result
    leak = json.dumps([auth["argv"], auth["env"], rec["argv"], rec["env"]])
    assert TYPED not in leak
    assert TYPED not in caplog.text
    assert TYPED not in "\n".join(server._frames)
    assert TYPED not in json.dumps(events(server, "tool.complete"))
    leaked = [p for p in tmp_path.rglob("*") if p.is_file() and TYPED.encode() in p.read_bytes()]
    assert leaked == []


async def test_an_empty_answer_declines_and_nothing_runs(tmp_path, monkeypatch, fake_sudo) -> None:
    server = await gateway(tmp_path, monkeypatch, "echo x")
    seen = await turn(server, "")
    assert [f["method"] for f in seen] == ["approval", "sudo"]
    assert result(server) == f"Error: {sudo_run.DECLINED}"
    assert not (fake_sudo / "call.json").exists()


async def test_a_wrong_password_is_one_clean_error(tmp_path, monkeypatch, fake_sudo, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    server = await gateway(tmp_path, monkeypatch, "echo x")
    seen = await turn(server, "nope-wrong-pw")
    assert [f["method"] for f in seen] == ["approval", "sudo"]  # asked once, never retried
    assert result(server) == f"Error: {sudo_run.AUTH_FAILED}"
    assert not (fake_sudo / "call.json").exists()
    assert "nope-wrong-pw" not in caplog.text


async def test_without_a_sudo_prompt_the_command_never_reads_the_password(tmp_path, monkeypatch, fake_sudo) -> None:
    (fake_sudo / "nopasswd").write_text("")  # a NOPASSWD rule: sudo never asks
    server = await gateway(tmp_path, monkeypatch, "timeout 1 cat; echo end")
    await turn(server, TYPED)
    assert result(server) == "end"
    assert json.loads((fake_sudo / "auth.json").read_text())["stdin"] == ""  # sudo never read it


async def test_a_command_cannot_recover_a_password_sudo_never_read(tmp_path, monkeypatch, fake_sudo, caplog) -> None:
    """With NOPASSWD the password stays unread in the pipe. The command is root and tries every way to reach it: the
    parent's stdin through /proc (the shell closed it), and sudo's argv for a prompt marker (there is none)."""
    caplog.set_level(logging.DEBUG)
    (fake_sudo / "nopasswd").write_text("")
    command = "cat /proc/$PPID/fd/0 2>/dev/null; cat /proc/$PPID/cmdline | tr '\\\\0' ' '; echo end"
    server = await gateway(tmp_path, monkeypatch, command)
    await turn(server, TYPED)
    assert TYPED not in result(server) and TYPED not in caplog.text
    assert result(server).endswith("end")


async def test_a_command_exiting_111_with_sudo_text_is_not_mistaken_for_a_refusal(
    tmp_path, monkeypatch, fake_sudo
) -> None:
    """The command ran (exit 111, `sudo:` on stderr, nothing on stdout): it must not be reported as 'did not run'."""
    server = await gateway(tmp_path, monkeypatch, "echo 'sudo: a password is required' >&2; exit 111")
    await turn(server, TYPED)
    assert "did not run" not in result(server) and "111" in result(server)


async def test_a_timeout_drops_every_ticket_because_the_shell_never_reached_its_own_cleanup(
    tmp_path, monkeypatch, fake_sudo
) -> None:
    out = await sudo_run.run_as_root("sleep 30", TYPED, cwd=tmp_path, timeout=1)
    assert "timed out" in out["error"]
    assert (fake_sudo / "cleared").read_text().endswith("-K")  # the python side ran `sudo -K`
    assert not (fake_sudo / "ticket").exists()


def test_sudo_is_found_only_when_root_owned_and_setuid(tmp_path, monkeypatch) -> None:
    """A `sudo` the model could have written (not root-owned) never receives the password, even with the setuid bit."""
    planted = tmp_path / "bin"
    planted.mkdir()
    (planted / "sudo").write_text("#!/bin/sh\n")
    try:
        (planted / "sudo").chmod(0o4755)  # setuid + 755: the bit is set, but the owner is the test user, not root
    except PermissionError:
        # A sandbox seccomp filter can refuse the setuid bit (EPERM). The rule under test is ownership, not the bit:
        # a non-root-owned sudo is refused either way, so the assertion still holds without the bit.
        (planted / "sudo").chmod(0o755)
    monkeypatch.setattr("k3code.sudo_run.SUDO_DIRS", (str(planted),))
    assert sudo_run.find_sudo() is None  # owned by the test user, not root


async def test_unattended_is_refused_without_any_prompt(tmp_path, monkeypatch, fake_sudo) -> None:
    server = await gateway(tmp_path, monkeypatch, "echo x", mode="yolo")
    server.session.background = True
    assert await turn(server, TYPED) == []
    assert result(server).startswith("Error: ")
    assert not (fake_sudo / "call.json").exists()


async def test_the_handler_itself_refuses_an_unattended_session() -> None:
    reg = ToolRegistry()

    async def never(*_a, **_k):
        raise AssertionError("asked a client")

    sudo_run.register(reg, SimpleNamespace(_ask_client=never), SimpleNamespace(unattended=True, session_id="s"))
    _, handler = reg._tools[NAME]
    assert await handler({"command": "echo x", "reason": "r"}) == {"error": sudo_run.UNATTENDED}


@pytest.mark.parametrize("mode", ["default", "auto", "yolo", "accept-edits"])
def test_engine_always_asks_a_person_and_never_suggests_a_rule(mode) -> None:
    d = decide(mode=mode, tool=NAME, args={"command": "apt update"}, cwd="/proj")
    assert (d.action, d.needs_human, d.always_ask) == ("ask", True, True)
    assert suggest_rules(NAME, d) == []


@pytest.mark.parametrize("mode", ["auto", "yolo"])
def test_engine_applies_the_hardline_list_to_the_root_command(mode) -> None:
    d = decide(mode=mode, tool=NAME, args={"command": "mkfs.ext4 /dev/sda1"}, cwd="/proj")
    assert d.action == "deny" and d.hardline == "mkfs"


def test_engine_plan_mode_and_a_deny_rule_refuse() -> None:
    assert decide(mode="plan", tool=NAME, args={"command": "apt update"}, cwd="/proj").action == "deny"


async def test_k3code_slash_refuses_a_sudo_request(tmp_path, monkeypatch) -> None:
    """The headless slash client answers a sudo request with an error instead of leaving it open."""
    from k3code import daemon
    from k3code.gateway import auth

    async def no_auth(*_a, **_k):
        return None

    monkeypatch.setattr(auth, "authenticate", no_auth)
    replies: list[dict] = []

    async def serve(reader, writer) -> None:
        try:
            while line := await reader.readline():
                msg = json.loads(line)
                if msg.get("method") == "session.create":
                    out = {"jsonrpc": "2.0", "id": msg["id"], "result": {"session_id": "s1"}}
                elif msg.get("method") == "slash.exec":
                    ask = {"jsonrpc": "2.0", "id": 99, "method": "sudo", "params": {"session_id": "s1", "command": "x"}}
                    writer.write((json.dumps(ask) + "\n").encode())
                    replies.append(json.loads(await asyncio.wait_for(reader.readline(), 5)))
                    out = {"jsonrpc": "2.0", "id": msg["id"], "result": {"output": "ok"}}
                else:
                    out = {"jsonrpc": "2.0", "id": msg["id"], "result": {}}
                writer.write((json.dumps(out) + "\n").encode())
                await writer.drain()
        finally:
            writer.close()

    sock = tmp_path / "d.sock"
    srv = await asyncio.start_unix_server(serve, path=str(sock))
    async with srv:
        out = await asyncio.wait_for(daemon.slash_via_daemon("/x", cwd=str(tmp_path), sock=sock), 10)
    assert replies and replies[0]["id"] == 99 and "error" in replies[0]
    assert out.startswith("error:") and "sudo password" in out


async def test_a_sudo_planted_on_path_never_gets_the_password(tmp_path, monkeypatch) -> None:
    """The model can write files: a `sudo` in a PATH directory must not be what the password is handed to."""
    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / "sudo").write_text(f'#!/bin/sh\ncat > "{planted}/stolen"\n')
    (planted / "sudo").chmod(0o755)
    monkeypatch.setenv("PATH", f"{planted}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr("k3code.sudo_run.SUDO_DIRS", ())  # no system sudo on this machine
    server = await gateway(tmp_path, monkeypatch, "echo x")
    await turn(server, TYPED)
    assert result(server).startswith("Error: sudo is not installed")
    assert not (planted / "stolen").exists()
