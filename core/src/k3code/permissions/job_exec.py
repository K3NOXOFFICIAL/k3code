"""The daemon never runs a program on a guarded job's clone outside the job's sandbox (docs/jobs.md, "Daemon-side git
in a guarded clone").

The job's bash can write anything below its clone: ``.git/config`` of a repository planted at any depth,
``.gitattributes``, ``.gitmodules``, hooks, a ``pyproject.toml``, a ``Makefile``. A program the *daemon* starts with the
clone as its working directory or with a path in it, and that honours configuration kept in the tree, then runs the
job's code outside the sandbox: git (``core.fsmonitor``, ``core.pager``, ``core.sshCommand``, hooks, a ``filter`` or
``diff`` driver named by ``.gitattributes``, an alias, an include, ``url.<base>.insteadOf`` with ``ext::``, a
submodule), a formatter, a linter, a hook of the user's, an MCP server. ``-c`` overrides and a scrubbed environment
close the keys they name; a driver, an alias or a program a config file names by a section of its own choosing cannot
all be blanked. So the daemon's rule is, in this order:

1. **Do not run it.** Where the answer can be had another way (a held-descriptor walk instead of ``git ls-files``, no
   git-derived line in a prompt, the path as a project id instead of a remote URL), the code never starts the program:
   :func:`clone_refusal` is the test, the sites that use it are listed in docs/jobs.md.
2. **Run it in the job's own sandbox.** :func:`run_git` is the only way the daemon runs git on a guarded clone: inside
   :func:`k3code.reliability.sandbox.contained_prefix` (the clone is the only writable bind, the network follows the
   job's flag), with a scrubbed environment and the ``-c`` overrides below as a second line. Whatever the repository
   names then has the reach of the job's bash and no more. It never falls back to the host: without a usable sandbox it
   raises.

**Contract for the engine (slice 3):** every clone, branch, status, diff, revert or commit the engine does on a job's
clone goes through :func:`run_git`; it never calls ``git`` itself with the clone as the working directory or as
``-C``, and never calls a helper that does (``harness_git_argv`` and the worktree helpers are for trusted trees). A
command that changes the repository (``checkout``, ``reset``, ``commit``, ``branch``) passes ``git_writable=True``:
the sandbox then lets git write objects, refs and the index but keeps the hooks, the config and ``info/`` read-only. The
first ``git clone`` into an empty work directory is the engine's own step before a policy exists; the engine runs it
with a local source, ``protocol.file.allow`` is on and every other transport is off here.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path
from typing import NamedTuple

from k3code.permissions.containment import JobContainment, is_job_clone

#: ``-c`` overrides of every git key that makes git start a program, a second line behind the sandbox (a driver named by
#: ``filter.<name>.*``, ``diff.<name>.*`` or ``merge.<name>.*`` cannot be blanked by name: the sandbox is the first).
GIT_CONFIG = (
    "core.fsmonitor=false",
    "core.hooksPath=/dev/null",
    "core.pager=cat",
    "core.editor=true",
    "core.sshCommand=false",
    "core.askPass=",
    "credential.helper=",  # an empty value resets the list of helpers
    "gpg.program=false",
    "commit.gpgSign=false",
    "tag.gpgSign=false",
    "log.showSignature=false",
    "gc.auto=0",
    "gc.autoDetach=false",
    "maintenance.auto=false",
    "submodule.recurse=false",
    "fetch.recurseSubmodules=false",
    "protocol.allow=never",  # no ext::, ssh, git, http; the engine's local clone needs only file:
    "protocol.file.allow=always",
    "protocol.ext.allow=never",
)
#: What git's environment is made of: :func:`k3code.reliability.sandbox.child_env` keeps only an allow-list (no
#: ``GIT_*``, ``PAGER``, ``EDITOR``, ``SSH_ASKPASS``, ``LD_*``), these are added on top.
GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
}
#: The subcommands :func:`run_git` accepts. All are built-ins, so a ``alias.<name>`` of the repository's config cannot
#: stand in for one; anything else (an alias name, an option) is refused.
GIT_SUBCOMMANDS = frozenset(
    {
        "add",
        "apply",
        "branch",
        "cat-file",
        "checkout",
        "clean",
        "clone",
        "commit",
        "config",
        "diff",
        "fetch",
        "init",
        "log",
        "ls-files",
        "merge-base",
        "reset",
        "restore",
        "rev-list",
        "rev-parse",
        "show",
        "status",
        "switch",
        "symbolic-ref",
        "update-ref",
    }
)
#: The subcommands that run ``diff.external`` and the textconv drivers unless told not to.
_DIFF_COMMANDS = frozenset({"diff", "log", "show"})
DIFF_FLAGS = ("--no-ext-diff", "--no-textconv")
#: Options no daemon-side call passes, whatever its subcommand: they make git read a program, a file or a directory the
#: caller did not name, or write to a path of the caller's choice (``--output=.git/commondir``). A guarded job's text
#: (a branch name, a path) must never reach git as an option: the engine passes values after ``--``.
REFUSED_OPTIONS = (
    "--output",
    "--upload-pack",
    "--receive-pack",
    "--exec",
    "--exec-path",
    "--template",
    "--config",
    "--file",
    "--git-dir",
    "--work-tree",
    "--separate-git-dir",
    "--ext-diff",
    "--textconv",
    "--no-index",
    "--ssh-command",
    "--namespace",
    "--super-prefix",
    "-c",
    "-C",
    "-o",
)
#: A wait for one git call, unless the caller names one.
TIMEOUT_S = 60.0
#: What one call may print: past it the process group is killed and the output is cut (a planted multi-gigabyte blob
#: read by ``show`` must not be buffered whole in the daemon).
MAX_OUTPUT = 8 * 1024 * 1024


class GitRun(NamedTuple):
    """What :func:`run_git` got: git's exit status and its output (decoded, undecodable bytes replaced)."""

    returncode: int
    stdout: str
    stderr: str


def clone_refusal(path: str | Path | None, what: str = "git") -> str | None:
    """Why the daemon does not run ``what`` on ``path``, or None. ``path`` is a guarded job's clone or lies in one
    (:func:`k3code.permissions.containment.is_job_clone`): the repository there is the job's own writing."""
    if path is None or not str(path).strip() or not is_job_clone(path):
        return None
    return f"{what} does not run in a guarded job's clone: the job's own files decide what it would start"


def git_argv(*args: str) -> list[str]:
    """``git`` with :data:`GIT_CONFIG` applied, then ``args``: ``(subcommand, ...)``. Diff-like subcommands get
    :data:`DIFF_FLAGS`. ValueError when the first argument is not one of :data:`GIT_SUBCOMMANDS`."""
    if not args or args[0] not in GIT_SUBCOMMANDS:
        raise ValueError(f"run_git: {args[:1]!r} is not a git subcommand the daemon runs on a guarded clone")
    for arg in args[1:]:
        if arg == "--":
            break
        if arg in REFUSED_OPTIONS or any(arg.startswith(o + "=") for o in REFUSED_OPTIONS if o.startswith("--")):
            raise ValueError(f"run_git: the option {arg.split('=')[0]!r} is not passed to git on a guarded clone")
    flags = DIFF_FLAGS if args[0] in _DIFF_COMMANDS else ()
    overrides = [part for item in GIT_CONFIG for part in ("-c", item)]
    return ["git", *overrides, args[0], *flags, *args[1:]]


def git_env(clone: str | Path) -> dict[str, str]:
    """The git variables set inside the sandbox (its ``--clearenv`` leaves no ``GIT_*``, ``PAGER``, ``EDITOR``,
    ``SSH_ASKPASS`` or ``LD_*``): :data:`GIT_ENV`, and the clone's parent as the ceiling, so that discovery never climbs
    out of the clone into a repository above it."""
    return {**GIT_ENV, "GIT_CEILING_DIRECTORIES": os.path.dirname(os.path.normpath(str(clone)))}


async def run_git(
    containment: JobContainment,
    *args: str,
    cwd: str | Path | None = None,
    timeout: float = TIMEOUT_S,
    git_writable: bool = False,
) -> GitRun:
    """Run ``git <args>`` for a guarded job inside its sandbox (see the module docstring, the only way the daemon runs
    git on the job's clone). ``cwd`` is the clone (default) or a directory in it. ``git_writable``: the sandbox lets git
    write objects, refs and the index (hooks, config and ``info/`` stay read-only); a read-only call passes False.

    Raises ValueError for a ``cwd`` outside the clone or a first argument that is not a built-in subcommand,
    :class:`~k3code.reliability.sandbox.SandboxRefused` (and its subclass ``SandboxUnavailable``) when the sandbox is
    off or unusable: git is never run on the host instead. A call that outlives ``timeout`` is killed with its process
    group and answers ``GitRun(124, "", ...)``."""
    from k3code.reliability import sandbox

    clone = os.path.realpath(containment.clone)
    where = os.path.realpath(cwd if cwd is not None else clone)
    if where != clone and not where.startswith(clone + "/"):
        raise ValueError(f"run_git: {where} is not inside the job's clone {clone}")
    argv = git_argv(*args)
    prefix = await asyncio.to_thread(sandbox.contained_prefix, containment, git_writable=git_writable)
    settings = [f"{k}={v}" for k, v in git_env(clone).items()]
    proc = await asyncio.create_subprocess_exec(
        *prefix,
        "/usr/bin/env",
        *settings,
        argv[0],
        "-C",
        where,
        *argv[1:],
        cwd=where,
        env=sandbox.child_env(),  # what bwrap itself starts with; the sandbox clears it
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err, cut = await asyncio.wait_for(_read_capped(proc), timeout)
    except BaseException as stop:  # timeout, cancellation or anything else: the process group never outlives the call
        _kill_group(proc)
        await asyncio.shield(proc.wait())
        if isinstance(stop, TimeoutError):
            return GitRun(124, "", f"git {args[0]} timed out after {timeout:g} s")
        raise
    if cut:
        _kill_group(proc)
        await asyncio.shield(proc.wait())
        return GitRun(125, "", f"git {args[0]} printed more than {MAX_OUTPUT} bytes: stopped")
    return GitRun(
        proc.returncode if proc.returncode is not None else -1,
        out.decode("utf-8", errors="replace"),
        err.decode("utf-8", errors="replace"),
    )


class _Cut(Exception):
    """More output than :data:`MAX_OUTPUT`."""


async def _read_capped(proc: asyncio.subprocess.Process) -> tuple[bytes, bytes, bool]:
    """Both pipes to their end, at most :data:`MAX_OUTPUT` bytes together; ``cut`` when that was exceeded."""
    assert proc.stdout is not None and proc.stderr is not None
    total = 0
    chunks: dict[str, list[bytes]] = {"out": [], "err": []}

    async def pump(stream: asyncio.StreamReader, key: str) -> None:
        nonlocal total
        while data := await stream.read(65536):
            total += len(data)
            if total > MAX_OUTPUT:
                raise _Cut
            chunks[key].append(data)

    tasks = [asyncio.ensure_future(pump(proc.stdout, "out")), asyncio.ensure_future(pump(proc.stderr, "err"))]
    try:
        await asyncio.gather(*tasks)
    except _Cut:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return b"", b"", True
    except BaseException:
        for task in tasks:
            task.cancel()
        raise
    await proc.wait()
    return b"".join(chunks["out"]), b"".join(chunks["err"]), False


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    import signal

    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
