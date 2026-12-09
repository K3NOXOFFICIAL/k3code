"""``sudo_run``: the model runs one shell command as root; the user types the sudo password in the TUI's masked popup.

Registered on the gateway's main loop only, next to ``ask_user_question`` (``GatewayServer._build_loop``): the headless
CLI, the planner and subagents have nobody to type a password. The permission engine asks the person before every call
(``needs_human`` and ``always_ask``: no allow rule, mode, hook approval or "always" skips it, and an unattended run is
refused before any prompt) and applies the hardline list to the command.

Wire (server→client ``sudo`` request)::

    {"command": "<the command, credential shapes masked>"}

The client answers ``{"value": "<password>"}``; ``{}`` or an empty value declines.

The command runs as ``sudo -S -k -p <marker> -- /bin/sh -c <command>`` without the bwrap sandbox (sudo cannot run in
it). The password goes to sudo's stdin only, and only once sudo printed its prompt (the random marker): with a NOPASSWD
rule sudo never asks, and then the command must not read the password from its stdin. The password is never logged,
stored, put in argv or the environment, or returned.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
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


def find_sudo() -> str | None:
    """The sudo executable in a system directory, or None."""
    for directory in SUDO_DIRS:
        candidate = Path(directory) / "sudo"
        if candidate.is_file() and os.access(candidate, os.X_OK):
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


async def run_as_root(command: str, password: str, *, cwd: Path, timeout: float) -> dict[str, Any]:
    """Run ``command`` with ``sudo -S``, writing ``password`` to sudo's stdin once sudo prompts for it."""
    sudo_bin = find_sudo()
    if sudo_bin is None:
        return {"error": f"sudo is not installed in {', '.join(SUDO_DIRS)}; the command did not run"}
    marker = f"[k3code-sudo-{secrets.token_hex(8)}]"
    key = marker.encode()
    try:
        proc = await asyncio.create_subprocess_exec(
            *(sudo_bin, "-S", "-k", "-p", marker, "--", "/bin/sh", "-c", command),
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
    prompted = False

    async def drain(stream: asyncio.StreamReader | None, cap: _Capture, watch: bool) -> None:
        """``tools._drain``, also writing the password once sudo's prompt (``marker``) shows up on ``stream``."""
        nonlocal prompted
        tail = b""
        while stream is not None and (chunk := await stream.read(64 * 1024)):
            cap.feed(chunk)
            if cap.total > MAX_OUTPUT_BYTES:
                cap.overflowed = True
                await _kill_group(proc)
                return
            if watch and not prompted:
                seen = tail + chunk
                if key in seen:
                    prompted = True  # one attempt only: a re-prompt after a wrong password reads EOF and fails
                    with contextlib.suppress(OSError):  # sudo gave up already
                        proc.stdin.write(password.encode() + b"\n")
                        await proc.stdin.drain()
                    proc.stdin.close()
                tail = seen[-len(key) :]

    try:
        readers = [drain(proc.stdout, out, False), drain(proc.stderr, err, True)]
        try:
            await asyncio.wait_for(asyncio.gather(*readers, proc.wait()), timeout=timeout)
        except TimeoutError:
            await _kill_group(proc)
            return {
                "error": f"The command timed out after {timeout:g}s and was killed",
                "stdout": out.text(),
                "stderr": err.text().replace(marker, ""),
                "exit_code": -1,
            }
    finally:
        if proc.returncode is None:  # /stop (CancelledError) or a daemon shutdown must not leave it running
            await asyncio.shield(_kill_group(proc))
        if not proc.stdin.is_closing():
            proc.stdin.close()
    stderr = err.text().replace(marker, "")
    if prompted and proc.returncode != 0 and "incorrect password attempt" in stderr:
        return {"error": AUTH_FAILED}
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
            return {"error": "The user did not type the sudo password in time; the command did not run."}
        except RuntimeError as exc:  # the client refused the request (one that cannot ask for a password)
            return {"error": f"The sudo password prompt could not be shown: {exc}. The command did not run."}
        password = str(result.get("value") or "") if isinstance(result, dict) else ""
        if not password:
            return {"error": DECLINED}
        return await run_as_root(command, password, cwd=Path(cwd) if cwd else Path.cwd(), timeout=timeout)

    tools.register(TOOL_SPEC, handler)
