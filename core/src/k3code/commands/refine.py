"""/refine: drive the optional external ``gear`` CLI (rsi-gear, github.com/rsi-gear/gear) on a dedicated branch.

gear is untrusted third-party code and is NOT bundled: k3code only looks for it on PATH, never installs it and never
follows install instructions it prints. The install steps below are shown as text for the user to review and run."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from k3code import paths, redact
from k3code.commands import CommandDef
from k3code.commands._util import reply, session_cwd, split_args
from k3code.reliability import sandbox

USAGE = (
    "/refine [status]: is the optional `gear` CLI (rsi-gear) installed, and which version\n"
    "/refine run [--branch NAME] [--dry-run] [--yes] [--timeout S] [--env NAME]... -- <gear refine args...>\n"
    "/refine report [branch]: the log tail and diff stat of a finished run\n"
    "gear is optional and not bundled. A run only ever works on a new branch in its own worktree."
)

VERSION_TIMEOUT = 10
GEAR = "gear"
INSTALL_TEXT = (
    "gear (rsi-gear) is not installed. It is optional and k3code never installs it. To install it yourself:\n"
    "  npm install -g rsi-gear\n"
    "Review it first: https://github.com/rsi-gear/gear (third-party code; it needs Node >=22.19).\n"
    "Then /refine status shows it."
)
VERSION_LINE_MAX = 200
DEFAULT_TIMEOUT = 1800
PROTECTED_BRANCHES = ("main", "master", "head")  # compared lower-case
BASE_ENV = ("PATH", "HOME", "LANG", "TERM")  # the only variables a gear run inherits
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
GIT_TIMEOUT = 60
LOG_MAX_CHARS = 1_000_000  # the tail of a longer output is kept
KILL_GRACE = 5
REPORT_LINES = 40
META_KEYS = ("branch", "base", "repo", "worktree", "log")


class RefineUsageError(ValueError):
    """The command line is wrong; the message is shown to the user as it is."""


@dataclass(frozen=True)
class RunSpec:
    branch: str  # "" until a default is chosen
    dry_run: bool
    yes: bool
    timeout: int
    env_names: tuple[str, ...]
    gear_args: tuple[str, ...]


def parse_run(tokens: list[str]) -> RunSpec:
    """The words after ``/refine run``: our flags, then ``--``, then the gear arguments. Raises RefineUsageError."""
    head, _, gear_args = _split_double_dash(tokens)
    branch, dry_run, yes, timeout, env_names = "", False, False, DEFAULT_TIMEOUT, []
    i = 0
    while i < len(head):
        flag, eq, inline = head[i].partition("=")
        i += 1
        if flag in ("--dry-run", "--yes") and not eq:
            dry_run, yes = dry_run or flag == "--dry-run", yes or flag == "--yes"
        elif flag in ("--branch", "--timeout", "--env"):
            if eq:
                value = inline
            elif i < len(head):
                value, i = head[i], i + 1
            else:
                raise RefineUsageError(f"{flag} needs a value")
            if flag == "--branch":
                branch = value
            elif flag == "--timeout":
                timeout = _timeout(value)
            else:
                env_names.append(_env_name(value))
        else:
            raise RefineUsageError(f"unknown flag {flag!r} (gear's own arguments go after `--`)")
    return RunSpec(branch, dry_run, yes, timeout, tuple(dict.fromkeys(env_names)), tuple(gear_args))


def _split_double_dash(tokens: list[str]) -> tuple[list[str], bool, list[str]]:
    if "--" not in tokens:
        return tokens, False, []
    at = tokens.index("--")
    return tokens[:at], True, tokens[at + 1 :]


def _timeout(raw: str) -> int:
    if not raw.isdigit() or int(raw) < 1:
        raise RefineUsageError(f"--timeout needs a positive number of seconds, not {raw!r}")
    return int(raw)


def _env_name(raw: str) -> str:
    if not ENV_NAME.match(raw):
        raise RefineUsageError(f"--env takes a variable NAME, not {raw!r}: it is not a valid name (never a value)")
    if raw in paths.GATEWAY_ENV_VARS:
        raise RefineUsageError(f"--env {raw}: that variable is never passed to a child process")
    return raw


def child_env(extra: tuple[str, ...]) -> dict[str, str]:
    """PATH, HOME, LANG, TERM and the named extras, nothing else. Names that are not set are left out."""
    return {n: os.environ[n] for n in (*BASE_ENV, *extra) if n in os.environ}


def _git(cwd: Path | str, *args: str) -> tuple[int, str]:
    """git as an arg list in ``cwd``: (exit code, text). Never raises. On a zero exit the text is stdout alone, so a
    value the caller parses (a repository root, a commit SHA) is never polluted by a warning git prints on stderr; on
    a non-zero exit the text is stderr (or stdout when stderr is empty), so an error message keeps its detail."""
    try:
        done = subprocess.run(
            sandbox.harness_git_argv(*args),  # hooks and fsmonitor off: the repo is not trusted
            cwd=cwd,
            env=sandbox.harness_git_env(),  # no provider keys, no gateway socket, no user git config
            capture_output=True,
            text=True,
            errors="replace",
            timeout=GIT_TIMEOUT,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return 1, f"git failed: {type(e).__name__}"
    rc = done.returncode
    stdout = (done.stdout or "").strip()
    stderr = (done.stderr or "").strip()
    return rc, (stderr or stdout) if rc != 0 else stdout


def _slug(branch: str) -> str:
    return branch.replace("/", "-")


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(text)


def _run_gear(argv: list[str], cwd: Path, env: dict[str, str], timeout: int) -> tuple[str, int | None]:
    """Run ``argv`` in its own process group; on timeout kill that group (the child it started and its descendants,
    nothing else). Returns (merged output, exit code or None on timeout)."""
    proc = subprocess.Popen(  # noqa: S603 - an arg list, no shell
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    timed_out = False
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)  # pgid == pid: start_new_session made this group
        try:
            out, _ = proc.communicate(timeout=KILL_GRACE)
        except subprocess.TimeoutExpired:  # something outside the group still holds the pipe
            proc.kill()
            out = b""
    return out.decode("utf-8", errors="replace"), None if timed_out else proc.returncode


def gear_version(path: str, timeout: float) -> str:
    """``gear --version`` as one line: an arg list, no shell, never raises."""
    try:
        done = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"version check timed out after {timeout:g} s"
    except Exception as e:  # noqa: BLE001 - a broken gear must not break the command
        return f"version check failed: {type(e).__name__}"
    lines = (done.stdout or done.stderr or "").strip().splitlines()
    line = redact.scrub_text(lines[0])[:VERSION_LINE_MAX] if lines else ""
    return line or f"version check printed nothing (exit {done.returncode})"


class RefineCommand(CommandDef):
    def __init__(
        self,
        *,
        which: Callable[[str], str | None] = shutil.which,
        version_timeout: float = VERSION_TIMEOUT,
    ) -> None:
        super().__init__(name="refine", help=USAGE)
        self._which = which
        self._version_timeout = version_timeout

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._handle, ctx, session_id, split_args(arg))

    def _handle(self, ctx: Any, session_id: str | None, args: list[str]) -> dict[str, Any]:
        sub = args[0] if args else "status"
        if sub == "status":
            return reply(self._status())
        if sub == "run":
            try:
                spec = parse_run(args[1:])
            except RefineUsageError as e:
                return reply(f"/refine run: {e}\n{USAGE}")
            return reply(self._run(session_cwd(ctx, session_id), spec))
        if sub == "report":
            if len(args) > 2:
                return reply(f"/refine report takes at most one branch.\n{USAGE}")
            return reply(self._report(args[1] if len(args) == 2 else ""))
        return reply(f"Unknown /refine subcommand {sub!r}.\n{USAGE}")

    def _status(self) -> str:
        path = self._which(GEAR)
        if not path:
            return "gear: not found on PATH.\n" + INSTALL_TEXT
        return f"gear: {path}\nversion: {gear_version(path, self._version_timeout)}"

    # ── run ──

    def _run(self, cwd: Path, spec: RunSpec) -> str:
        code, top = _git(cwd, "rev-parse", "--show-toplevel")
        if code:
            return f"/refine run: {cwd} is not inside a git repository."
        repo = Path(top)
        code, base = _git(repo, "rev-parse", "HEAD")
        if code:
            return "/refine run: the repository has no commit to branch from."
        branch = spec.branch or datetime.now(UTC).strftime("gear/%Y%m%dT%H%M%SZ")
        problem = self._branch_problem(repo, branch)
        if problem:
            return f"/refine run: refusing branch {branch!r}: {problem}"
        root = paths.home() / "refine"
        worktree = root / "worktrees" / _slug(branch)
        gear = self._which(GEAR)
        if spec.yes and not spec.dry_run:
            if not gear:
                return "gear: not found on PATH, nothing was created.\n" + INSTALL_TEXT
            if worktree.exists():
                return f"/refine run: {worktree} already exists; pick another --branch."
            return self._execute(spec, repo, base, branch, worktree, root, gear)
        return _confirmation(spec, repo, base, branch, worktree, root, gear)

    def _branch_problem(self, repo: Path, branch: str) -> str:
        if branch.lower() in PROTECTED_BRANCHES:
            return "runs never use main, master or HEAD"
        if _git(repo, "check-ref-format", "--branch", branch)[0] or branch.startswith("-"):
            return "not a valid branch name"
        if _git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")[0] == 0:
            return "that branch already exists; a run needs a new one"
        return ""

    def _execute(self, spec: RunSpec, repo: Path, base: str, branch: str, worktree: Path, root: Path, gear: str) -> str:
        paths.ensure_private_dir(root / "worktrees")
        code, out = _git(repo, "worktree", "add", "-b", branch, str(worktree), base)
        if code:
            return f"/refine run: git worktree add failed, nothing was run:\n{redact.scrub_text(out)}"
        log = root / f"{_slug(branch)}.log"
        meta = {"branch": branch, "base": base, "repo": str(repo), "worktree": str(worktree), "log": str(log)}
        _write_private(root / f"{_slug(branch)}.json", json.dumps(meta))
        argv = [gear, "refine", *spec.gear_args]
        try:
            output, exit_code = _run_gear(argv, worktree, child_env(spec.env_names), spec.timeout)
        except OSError as e:
            output, exit_code = f"could not start gear: {type(e).__name__}", -1
        verdict = f"timed out after {spec.timeout} s and was killed" if exit_code is None else f"exit code {exit_code}"
        text = redact.scrub_text(output)[-LOG_MAX_CHARS:]
        _write_private(log, f"{text}\n[k3code refine] gear {verdict}\n")
        return "\n".join(
            [
                f"gear refine {verdict}.",
                f"branch:   {branch} (base {base[:12]})",
                f"worktree: {worktree}",
                f"log:      {log}",
                "diff stat vs base:",
                _diff_stat(worktree, base),
                "Nothing was merged, applied or pushed. Review the branch, then merge it yourself if you want it.",
            ]
        )

    # ── report ──

    def _report(self, branch: str) -> str:
        root = paths.home() / "refine"
        meta = _load_meta(root, branch)
        if meta is None:
            return f"No refine run recorded{f' for {branch!r}' if branch else ''}. Start one with /refine run."
        worktree, base = Path(meta["worktree"]), meta["base"]
        try:
            with Path(meta["log"]).open(encoding="utf-8", errors="replace") as f:
                tail = [line.rstrip("\n") for line in deque(f, maxlen=REPORT_LINES)]
        except OSError:
            tail = ["(no log)"]
        if worktree.is_dir():
            stat = _diff_stat(worktree, base)
        else:  # the worktree was removed: the committed work is still on the branch
            _, stat = _git(Path(meta["repo"]), "diff", "--stat", base, meta["branch"])
        return "\n".join(
            [
                f"branch:   {meta['branch']} (base {base[:12]})",
                f"worktree: {worktree}",
                f"log:      {meta['log']} (last {REPORT_LINES} lines)",
                *tail,
                "diff stat vs base:",
                stat or "(no change)",
            ]
        )


def _load_meta(root: Path, branch: str) -> dict[str, str] | None:
    """The record a run saved: the named branch's, or the newest one. ``None`` when there is none."""
    if branch:
        if "/" in _slug(branch) or ".." in branch:
            return None
        candidates = [root / f"{_slug(branch)}.json"]
    else:
        candidates = sorted(root.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:1]
    for path in candidates:
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(meta, dict) and all(isinstance(meta.get(k), str) for k in META_KEYS):
            return meta
    return None


def _diff_stat(worktree: Path, base: str) -> str:
    """``git diff --stat`` of the worktree against ``base``, plus the files git does not track yet."""
    _, stat = _git(worktree, "diff", "--stat", base)
    _, untracked = _git(worktree, "ls-files", "--others", "--exclude-standard")
    lines = [stat or "(no tracked file changed)"]
    if untracked:
        lines.append("untracked: " + ", ".join(untracked.splitlines()))
    return "\n".join(lines)


def _confirmation(
    spec: RunSpec, repo: Path, base: str, branch: str, worktree: Path, root: Path, gear: str | None
) -> str:
    rerun = shlex.join(
        [
            "/refine",
            "run",
            "--branch",
            branch,
            "--timeout",
            str(spec.timeout),
            *[x for n in spec.env_names for x in ("--env", n)],
            "--yes",
            "--",
            *spec.gear_args,
        ]
    )
    env_line = ", ".join(BASE_ENV) + (" + " + ", ".join(spec.env_names) if spec.env_names else "")
    head = "/refine run --dry-run: nothing was created or run." if spec.dry_run else "/refine run needs your yes."
    return "\n".join(
        [
            head,
            f"command:  {shlex.join([GEAR, 'refine', *spec.gear_args])}   (cwd = the worktree, no shell)",
            f"gear:     {gear or 'NOT FOUND on PATH (a confirmed run is refused until it is installed)'}",
            f"repo:     {repo} (from {base[:12]})",
            f"branch:   {branch}",
            f"worktree: {worktree}",
            f"env:      {env_line} (names only; values are never shown)",
            f"timeout:  {spec.timeout} s",
            f"log:      {root / (_slug(branch) + '.log')}",
            "gear works only on that new branch in its own worktree. k3code never merges, applies or pushes.",
            *([] if spec.dry_run else ["To go ahead, send exactly:", rerun]),
        ]
    )
