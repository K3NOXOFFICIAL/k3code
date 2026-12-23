"""``sudo_run``: the model runs one shell command as root; the user types the sudo password in the TUI's masked popup.

Registered on the gateway's main loop only, next to ``ask_user_question`` (``GatewayServer._build_loop``): the headless
CLI, the planner and subagents have nobody to type a password. The permission engine asks the person before every call
(``needs_human`` and ``always_ask``: no allow rule, mode, hook approval or "always" skips it, and an unattended run is
refused before any prompt) and applies the hardline list to the command.

Wire (server→client ``sudo`` request)::

    {"command": "<the command, credential shapes masked>"}

The client answers ``{"value": "<password>"}``; ``{}`` or an empty value declines.

The command runs without the bwrap sandbox (sudo cannot run in it), in two sudo calls made by one throwaway shell
(``SCRIPT``). The first, ``sudo -S -v``, authenticates with the password on its stdin and runs NO user command: so
the password is only ever offered to sudo, never to the confirmed command, whatever that command prints (a
prompt-marker scheme could be tricked by a command that reads sudo's argv and echoes the marker). The shell then
closes its stdin, which destroys the password if sudo never read it (a NOPASSWD rule, a cached ticket). The second
call, ``sudo -n``, runs the command on the ticket the first one made. With no terminal the ticket belongs to that
shell's pid, so no other process of ours can use it, and ``sudo -k`` removes it at the end. The password is never
logged, stored, put in argv or the environment, or returned.

Known limit: until the shell closes its stdin (a few milliseconds, or all of call 1 under NOPASSWD) another process of
the same user could open ``/proc/<shell>/fd/0`` and read the password first. Such a process already runs as the user
on the host (the sandbox is off or it escaped it), so it could equally log the keystrokes of the popup's terminal.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from k3code.ask_user import _field
from k3code.providers.types import ToolSpec
from k3code.redact import scrub_text
from k3code.reliability.sandbox import child_env
from k3code.tools import MAX_OUTPUT_BYTES, _Capture, _kill_group

NAME = "sudo_run"
DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 600
MAX_COMMAND = 4000
MAX_REASON = 500
#: Where sudo is looked for: root-owned system directories only, never ``PATH``. The password goes to this binary, and
#: a model that can write files could otherwise plant its own ``sudo`` in a directory on ``PATH`` (e.g. ~/.local/bin).
SUDO_DIRS = ("/usr/bin", "/bin", "/usr/local/bin")
#: ``$1`` is the sudo binary, ``$2`` the command, ``$3`` a random token. Both sudo calls share this shell as their
#: parent, so they share one throwaway timestamp; ``exec 0</dev/null`` drops the password pipe before the command can
#: run; when sudo refuses to authenticate, the token on stderr (never an exit code, which the command could also
#: return) tells the caller that the command did not run; ``sudo -k`` drops only this shell's ticket.
SCRIPT = (
    '"$1" -S -p "" -v || { echo "$3" >&2; exit 1; }\n'
    "exec 0</dev/null\n"
    '"$1" -n -- /bin/sh -c "$2"\n'
    "rc=$?\n"
    '"$1" -k >/dev/null 2>&1\n'
    "exit $rc\n"
)


def _is_trusted(path: Path) -> bool:
    """A regular, root-owned, setuid, executable file: one a non-root user (or the model) could not have planted."""
    try:
        st = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_uid == 0 and bool(st.st_mode & stat.S_ISUID) and os.access(path, os.X_OK)


def find_sudo() -> str | None:
    """The sudo executable in a system directory, or None."""
    for directory in SUDO_DIRS:
        candidate = Path(directory) / "sudo"
        if _is_trusted(candidate):
            return str(candidate)
    return None


TOOL_SPEC = ToolSpec(
    name=NAME,
    description=(
        "Run one shell command as root. The user confirms the command and types the sudo password; you never see it. "
        "Use it only when the task truly needs root (installing a system package, editing a file under /etc, "
        "managing a system service); do everything else with bash. Plain `sudo` in bash fails: there is no terminal "
        "to type the password in. Never retry a declined or failed call on your own: ask the user."
    ),
    parameters={
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "The command, run as root with /bin/sh -c (one line)"},
            "reason": {"type": "string", "description": "Why it needs root, in one sentence"},
            "timeout": {
                "type": "integer",
                "description": f"Seconds before the command is killed (default {DEFAULT_TIMEOUT}, max {MAX_TIMEOUT})",
            },
        },
        "required": ["command", "reason"],
    },
    side_effect=True,
)

UNATTENDED = (
    "Nobody can type a sudo password in this run: it is unattended (background, scheduled, loop, automation or goal "
    "continuation). The command did not run. Do not retry: say what needs root and continue without it."
)
DECLINED = "The user declined sudo; the command did not run. Do not retry it: ask the user how to go on."
AUTH_FAILED = "sudo: incorrect password; the command did not run. Do not retry it: ask the user how to go on."
NO_TICKET = (
    "sudo did not keep the password for the second step on this system (timestamp_timeout is 0?); the command did "
    "not run. Do not retry it: ask the user how to go on."
)


async def _forget(sudo_bin: str) -> None:
    """After a kill or timeout the shell never reached its own ``sudo -k``: drop every cached ticket of the user."""
    with contextlib.suppress(Exception):
        proc = await asyncio.create_subprocess_exec(
            sudo_bin,
            "-K",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=child_env(),
        )
        await asyncio.wait_for(proc.wait(), 10)


async def run_as_root(command: str, password: str, *, cwd: Path, timeout: float) -> dict[str, Any]:
    """Run ``command`` as root: ``SCRIPT`` authenticates with ``password`` on stdin, then runs it with ``sudo -n``."""
    sudo_bin = find_sudo()
    if sudo_bin is None:
        return {"error": f"sudo is not installed in {', '.join(SUDO_DIRS)}; the command did not run"}
    token = f"k3code-sudo-refused-{secrets.token_hex(8)}"
    try:
        proc = await asyncio.create_subprocess_exec(
            *("/bin/sh", "-c", SCRIPT, "sh", sudo_bin, command, token),
            cwd=cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,  # its own process group, so a timeout kills the whole tree
            env=child_env(),  # the daemon's provider keys never reach a tool
        )
    except OSError as e:
        return {"error": f"sudo could not start: {e.strerror or type(e).__name__}"}
    assert proc.stdin is not None
    out, err = _Capture(), _Capture()

    async def drain(stream: asyncio.StreamReader | None, cap: _Capture) -> None:
        while stream is not None and (chunk := await stream.read(64 * 1024)):
            cap.feed(chunk)
            if cap.total > MAX_OUTPUT_BYTES:
                cap.overflowed = True
                await _kill_group(proc)
                return

    try:
        with contextlib.suppress(OSError):  # the shell may have given up already
            proc.stdin.write(password.encode() + b"\n")
            await proc.stdin.drain()
        with contextlib.suppress(OSError):
            proc.stdin.close()
        try:
            await asyncio.wait_for(
                asyncio.gather(drain(proc.stdout, out), drain(proc.stderr, err), proc.wait()), timeout
            )
        except TimeoutError:
            await _kill_group(proc)
            await _forget(sudo_bin)
            return {
                "error": f"The command timed out after {timeout:g}s and was killed",
                "stdout": out.text(),
                "stderr": err.text(),
                "exit_code": -1,
            }
    finally:
        if proc.returncode is None:  # /stop (CancelledError) or a daemon shutdown must not leave it running
            await asyncio.shield(_kill_group(proc))
            await asyncio.shield(_forget(sudo_bin))
        if not proc.stdin.is_closing():
            proc.stdin.close()
    stderr = err.text()
    if token in stderr:  # the first call refused to authenticate: nothing ran
        reason = stderr.replace(token, "").strip()
        if "incorrect password attempt" in reason:
            return {"error": AUTH_FAILED}
        return {
            "error": f"sudo refused: {(reason.splitlines() or ['no reason given'])[0][:200]}. The command did not run."
        }
    if proc.returncode == 1 and "a password is required" in stderr and not out.text():
        return {"error": NO_TICKET}
    if out.overflowed or err.overflowed:
        return {
            "error": f"Output limit exceeded ({MAX_OUTPUT_BYTES // (1024 * 1024)} MB): command killed",
            "stdout": out.text(),
            "stderr": stderr,
            "exit_code": -9,
        }
    return {"stdout": out.text(), "stderr": stderr, "exit_code": proc.returncode}


def register(tools: Any, server: Any, session: Any) -> None:
    """Add ``sudo_run`` to a gateway loop's registry (``tools``), asking ``session``'s clients for the password through
    ``server``. Registered on every loop, attended or not, so the tools array never changes mid-session."""

    async def handler(args: dict[str, Any], *, cwd: Any = None, **_: Any) -> dict[str, Any]:
        from k3code.gateway.server import ApprovalTimeout  # the gateway imports this module

        if session.unattended:  # read per call: Ctrl+B, a goal or an automation can flip it mid-session
            return {"error": UNATTENDED}
        try:
            command = _field(NAME, "command", args.get("command"), MAX_COMMAND)
            _field(NAME, "reason", args.get("reason"), MAX_REASON)
            timeout = max(1, min(int(args.get("timeout") or DEFAULT_TIMEOUT), MAX_TIMEOUT))
        except (TypeError, ValueError) as e:
            return {"error": str(e)}
        if not command:
            return {"error": f"{NAME}: command is empty"}
        try:
            result = await server._ask_client("sudo", {"command": scrub_text(command)}, session.session_id)
        except ApprovalTimeout:
            return {
                "error": "The user did not type the sudo password in time; the command did not run. Do not retry it or "
                "work around it: continue with other work that does not need it."
            }
        except RuntimeError as exc:  # the client refused the request (one that cannot ask for a password)
            return {"error": f"The sudo password prompt could not be shown: {exc}. The command did not run."}
        password = str(result.get("value") or "") if isinstance(result, dict) else ""
        if not password:
            return {"error": DECLINED}
        return await run_as_root(command, password, cwd=Path(cwd) if cwd else Path.cwd(), timeout=timeout)

    tools.register(TOOL_SPEC, handler)
