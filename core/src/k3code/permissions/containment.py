"""Containment of a guarded daemon job (docs/jobs.md, "Guarded jobs: containment").

A :class:`JobContainment` set on a session's :class:`~k3code.permissions.state.PermissionState` holds that session to
its job's private clone (``<work_root>/<job>/work``), whatever its permission mode:

- **Hardline overlay** (:meth:`JobContainment.hardline_overlay`): the k3jobs engine's worker hardline (privilege
  escalation, containers, services, remote access and ``gh``, ``git push``, key and env files, environment listings,
  the job's own state, credential paths in the home directory), denied for bash in every mode, yolo included.
  ``PermissionState.reload`` appends it to the config's hardline, so a reload never drops it.
- **Path rules** (:meth:`JobContainment.refusal`): ``write`` and ``edit`` only reach files inside the clone that match
  ``allowed_paths`` (globs relative to the clone, see :func:`glob_match`) and never a ``.git`` path; the path is
  judged as spelled, as the kernel opens it after a ``..``, and resolved (symlinks). ``read``, ``grep`` and ``glob``
  (they run in the daemon too) reach only the clone and the read-only mounts. bash runs only from inside the
  clone. Every tool the containment cannot judge (MCP tools, ``sudo_run``, anything not built in) is denied; the web
  tools only with the job's network flag on.
- **Sandbox** (:func:`k3code.reliability.sandbox.contained_prefix`): bash sees the clone as its only writable bind,
  ``.git`` read-only, the policy's read-only mounts and the network only with the job's flag. Without a usable
  sandbox a contained session runs no bash at all.

The policy is stored with the session (``meta["containment"]``, :meth:`JobContainment.to_dict`) and rebuilt from it,
so a restart, a resume or a compaction keeps it; sub-agents and the planning turn inherit it.
"""

from __future__ import annotations

import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from k3code import paths

from . import hardline
from .engine import _abs_forms, _glob_base, _norm, _real_strict, protected_path, sensitive_path

#: A job's name, as the engine allows it: it is a directory name under the work root.
JOB_NAME = re.compile(r"[a-z][a-z0-9-]{1,30}")
#: Tools a contained session may call without the containment judging their arguments: they only talk to the harness.
#: ``task`` children inherit the containment (subagents.runner).
SAFE_TOOLS = frozenset(
    {
        "todo",
        "task",
        "task_result",
        "bash_output",
        "bash_kill",
        "skill",
        "advisor",
        "mcp_tool_search",
        "ask_user_question",
        "exit_plan",
        "schedule_next",
    }
)
#: Tools the containment judges by their arguments.
FILE_TOOLS = frozenset({"write", "edit"})
#: Tools that read files in the daemon, outside the sandbox: only inside the clone and the read-only mounts.
READ_TOOLS = frozenset({"read", "grep", "glob"})
#: Tools that reach the network from the daemon, outside the sandbox: only with the job's network flag.
WEB_TOOLS = frozenset({"web_search", "web_fetch", "web_browse"})
_DICT_KEYS = frozenset({"job", "work_root", "allowed_paths", "readonly_mounts", "network", "hardline"})
#: The end of a word in a command line, as the engine's hardline.txt spells it.
_END = r"""(?=/|$|[\s'";&|)])"""

#: The k3jobs engine's worker hardline (k3jobs lib/hardline.txt, lines 18-38), ported. The lines that name the
#: engine's state root and the owner's home are built per policy instead (:meth:`JobContainment.hardline_overlay`).
#: Over-blocking is accepted as in the engine: a listed word inside a quoted argument counts (``grep -rn ssh src``).
JOB_HARDLINE = (
    # privilege escalation
    r"""(?:^|[\s;&|`(/='"\\])(?:sudo|doas|pkexec|su|run0)(?=[\s;&|)'"`]|$)""",
    # containers (docker-compose.yml as an argument stays allowed; the docker socket does not)
    r"""(?:^|[\s;&|`(/='"\\])(?:docker|podman)(?:-compose)?(?=[\s;&|)'"`]|$)|docker\.sock""",
    # services, scheduling, killing other processes by name
    r"""(?:^|[\s;&|`(/='"\\])(?:systemctl|systemd-run|crontab|loginctl|pkill|killall)(?=[\s;&|)'"`]|$)""",
    # remote access and the GitHub CLI
    r"""(?:^|[\s;&|`(/='"\\])(?:ssh|scp|sftp|rsync|gh)(?=[\s;&|)'"`]|$)""",
    # never push (git -C x push, git push, git send-pack): a git then a push on one line. From each line's first git
    # on, so that the time stays linear in the command (`\bgit\b.*\bpush\b` started at every git: quadratic)
    r"(?m)^(?:(?!\bgit\b).)*\bgit\b.*\b(?:push|send-pack)\b",
    # the daemon's key file
    r"\.config/k3code/env",
    # shell builtins that list the environment (bare set, export -p, declare -x ...)
    r"(?:^|[;&|(`]\s*|-c\s+)(?:set|(?:export|declare|typeset)(?:\s+-[px])?)\s*(?=$|[;&|)`])",
    # the job's own files, reached relatively from work/
    r"""(?:^|[\s'"=;&|(<>])\.\./(?:home|logs|runs\.jsonl|current-model|models\.txt|job\.yaml|TASKS\.md|paused"""
    r"|cycle\.lock)" + _END,
)
#: The home directory's agent config, keys, units, shell startup files and the k3code install (hardline.txt line 38;
#: the home itself is filled in per call, see :meth:`JobContainment.hardline_overlay`).
_HOME_ENTRIES = (
    r"(?:\.k3code|\.ssh|\.gnupg|\.config/(?:systemd|k3code)|\.bashrc|\.bash_profile|\.profile"
    r"|\.local/(?:bin|share/k3code))"
)


#: The clones of the guarded jobs this process holds a policy for (as written and resolved): see :func:`is_job_clone`.
_CLONES: set[str] = set()


def is_job_clone(path: str | Path) -> bool:
    """``path`` is a guarded job's clone or lies in one. Its own agents, skills and output styles are never loaded
    (:func:`k3code.trust.content_allowed`): they are text from the repository that reaches the model's prompt, and a
    skill file that is a link would read any file of the daemon's user, which the job's own tools may not."""
    forms = {os.path.normpath(os.path.expanduser(str(path))), os.path.realpath(os.path.expanduser(str(path)))}
    return any(f == c or f.startswith(c + "/") for f in forms for c in _CLONES)


def default_work_root() -> Path:
    """Where job clones live when ``jobs.work_root`` is unset: ``$XDG_DATA_HOME/k3code-job-work`` (default
    ``~/.local/share/k3code-job-work``). Not under k3code's install root (``~/.local/share/k3code``): the edit tools
    never change a file there without a person (engine.k3code_install), so no unattended job could write its clone."""
    xdg = os.environ.get("XDG_DATA_HOME", "")
    base = Path(xdg) if os.path.isabs(xdg) else Path.home() / ".local" / "share"
    return base / "k3code-job-work"


def work_root(configured: str = "") -> Path:
    """``jobs.work_root`` as a path (``~`` expanded), or :func:`default_work_root` when it is empty. ValueError for a
    relative path: the daemon's cwd must not decide where a job writes."""
    if not configured.strip():
        return default_work_root()
    root = Path(os.path.expanduser(configured.strip()))
    if not root.is_absolute():
        raise ValueError(f"jobs.work_root must be an absolute path, not {configured!r}")
    return root


def _tokens(pattern: str) -> list[tuple[str, str]]:
    """The glob as the engine's cyclelib reads it: ``**/`` is zero or more directories ("dirs"), a trailing ``/**``
    one or more characters ("one" then "any"), any other ``**`` any characters ("any"); ``*`` ("star") and ``?``
    ("char") stay inside one segment; ``[...]`` is literal."""
    i, n, out = 0, len(pattern), []
    while i < n:
        c = pattern[i]
        if c == "*":
            if pattern.startswith("**", i):
                j = i + 2
                while j < n and pattern[j] == "*":
                    j += 1
                if j < n and pattern[j] == "/":
                    out.append(("dirs", ""))
                    i = j + 1
                    continue
                if j == n and i > 0 and pattern[i - 1] == "/":
                    out.append(("one", ""))
                out.append(("any", ""))
                i = j
                continue
            out.append(("star", ""))
        elif c == "?":
            out.append(("char", ""))
        else:
            out.append(("lit", c))
        i += 1
    return out


def _match_glob(tokens: list[tuple[str, str]], path: str) -> bool:
    """``path`` matches the glob, in time linear in both: the states of the pattern are the bits of one integer, moved
    along the path a character at a time. (A regex of the same glob backtracks without bound on ``*a*a*a*b``, and this
    runs on a path the model chose, in the daemon's one event loop.) State i is "before slot i"; ``dirs`` has two
    slots: its head (at the start of a directory name, or past the last one) and the inside of a name."""
    slots: list[tuple[str, str]] = []
    for kind, c in tokens:
        slots += [("dirs", c), ("inside", c)] if kind == "dirs" else [(kind, c)]
    lits: dict[str, int] = {}
    kinds = {"star": 0, "any": 0, "char": 0, "one": 0, "dirs": 0, "inside": 0}
    for i, (kind, c) in enumerate(slots):
        if kind == "lit":
            lits[c] = lits.get(c, 0) | 1 << i
        else:
            kinds[kind] |= 1 << i
    star, any_, char, one, head, inside = (kinds[k] for k in ("star", "any", "char", "one", "dirs", "inside"))

    def close(states: int) -> int:
        """Add what is reached without a character: past a star or ``any``, and past the directories of a ``dirs``."""
        while (more := (((states & (star | any_)) << 1) | ((states & head) << 2)) & ~states) != 0:
            states |= more
        return states

    states = close(1)
    for ch in path:
        nxt = (states & any_) | ((states & one) << 1) | ((states & lits.get(ch, 0)) << 1)
        if ch == "/":
            nxt |= (states & head) | ((states & inside) >> 1)
        else:
            nxt |= (states & (star | inside)) | ((states & (char | head)) << 1)
        if not (states := close(nxt)):
            return False
    return bool(states >> len(slots) & 1)


def glob_match(pattern: str, path: str) -> bool:
    """``path`` (relative to the clone, ``/``-separated) matches the ``allowed_paths`` glob ``pattern``. An absolute
    path, one with a ``..`` segment and the empty path never match (the engine's glob_match, which the after-the-fact
    check of the clone uses too)."""
    if not isinstance(pattern, str) or not isinstance(path, str) or not path:
        return False
    if path.startswith("/") or ".." in path.split("/"):
        return False
    return _match_glob(_tokens(pattern), path)


def _is_git(segment: str) -> bool:
    """A ``.git`` path segment, as a case-insensitive file system (macOS, drvfs) opens it."""
    return unicodedata.normalize("NFKC", segment).casefold() == ".git"


#: Host surfaces a read-only bind does not close: ``connect()`` on a unix socket in one reaches the session bus, the
#: systemd user manager or a container engine's API (docker.sock is root); ``/proc``, ``/sys`` and ``/dev`` show the
#: host. Neither they nor a directory above them may be a read-only mount (the job's own ``/tmp`` is a fresh tmpfs:
#: only the host's ``/tmp`` itself and a directory above it are refused, not a directory below it).
_HOST_SURFACES = ("/proc", "/sys", "/dev", "/run", "/var/run", "/var/lib/docker", "/var/lib/containers", "/root")
#: How much of a mount the socket scan reads: a deeper or larger tree is refused, not trusted unread.
_MAX_SOCKET_SCAN = 20_000
_MAX_SOCKET_DEPTH = 8
#: The same for a git dir (``git_dir`` of :func:`mount_refusal`): it has many loose objects, and refs named ``a/b/c``
#: with their logs.
_MAX_GIT_DIR_SCAN = 100_000
_MAX_GIT_DIR_DEPTH = 32


def _holds_socket(directory: str, *, git_dir: bool = False) -> bool:
    """Whether a read-only bind of ``directory`` might hand the job a unix socket (``connect()`` on one reaches the
    service behind it however the bind is flagged). Every entry below it is looked at, by descriptor and without
    following a link, down to :data:`_MAX_SOCKET_DEPTH` levels and :data:`_MAX_SOCKET_SCAN` entries (more for a
    ``git_dir``). It fails closed: a directory it cannot read, a tree past either bound and a bind mount it cannot
    tell from a plain directory count as holding one, so the mount is refused. A point-in-time scan is not the only
    defence: the same check runs again when the sandbox's argv is built (``sandbox.build_argv``)."""
    max_scan, max_depth = (_MAX_GIT_DIR_SCAN, _MAX_GIT_DIR_DEPTH) if git_dir else (_MAX_SOCKET_SCAN, _MAX_SOCKET_DEPTH)
    budget = [max_scan]

    def scan(fd: int, depth: int) -> bool:
        try:
            names = os.listdir(fd)
        except OSError:
            return True
        for name in names:
            budget[0] -= 1
            if budget[0] < 0:
                return True
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError:
                return True
            if stat.S_ISSOCK(st.st_mode):
                return True
            if stat.S_ISDIR(st.st_mode):
                if depth >= max_depth:
                    return True
                try:
                    sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                except OSError:
                    return True
                try:
                    if scan(sub, depth + 1):
                        return True
                finally:
                    os.close(sub)
        return False

    try:
        top = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return True
    try:
        return scan(top, 0)
    finally:
        os.close(top)


def mount_refusal(mount: str, home: str | Path, *, git_dir: bool = False) -> str | None:
    """Why ``mount`` may not be shown read-only to a guarded job's bash, or None. Refused, as written and resolved:
    the home directory, the k3code home or any directory above one; anything below a hidden entry of the home directory
    (``~/.config/gh``, ``~/.gnupg``, ``~/.aws``, ``~/.local/share/keyrings``: credential stores and agent config); a
    credential location the engine knows (:func:`engine.sensitive_path`); a host surface (:data:`_HOST_SURFACES`, the
    runtime directory, the host's ``/tmp``), one of them above it; a directory with a unix socket in it.
    ``home``: the sandbox's ``$HOME``.

    ``git_dir``: ``mount`` is the git dir of a linked worktree or submodule that the caller has already matched to its
    checkout (``sandbox._git_metadata``). Such a path always has a hidden part (``~/src/app/.git``), so only a hidden
    entry directly in the home directory refuses it, a home directory of ``/root`` is no host surface, and the socket
    scan reads further."""
    homes = list(dict.fromkeys(os.path.normpath(h) for h in (str(home), os.path.realpath(home))))
    forms = list(dict.fromkeys((os.path.normpath(mount), os.path.realpath(mount))))
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    surfaces = (*_HOST_SURFACES, *([os.path.normpath(runtime)] if os.path.isabs(runtime) else []))
    if git_dir:
        surfaces = tuple(x for x in surfaces if x not in homes)
    for form in forms:
        above = form.rstrip("/") + "/"
        if any(form == x or form.startswith(x + "/") or x.startswith(above) for x in surfaces) or (
            form == "/tmp" or "/tmp".startswith(above)
        ):
            return "it is a host surface (/run, /proc, /sys, /dev, a container socket directory, /tmp) or above one"
        if os.path.isdir(form) and _holds_socket(form, git_dir=git_dir):
            return "it holds a unix socket or is too big or unreadable to check (a read-only bind keeps connect())"
    kept = [*homes, *dict.fromkeys(os.path.normpath(h) for h in (str(paths.home()), os.path.realpath(paths.home())))]
    for form in forms:
        if any(form == k or k.startswith(form.rstrip("/") + "/") for k in kept):
            return "it is or contains $HOME or the k3code home"
        for h in homes:
            below = form[len(h) + 1 :].split("/") if form.startswith(h + "/") else []
            if any(p.startswith(".") for p in (below[:1] if git_dir else below)):
                return "it lies in a hidden entry of $HOME (credentials, keys, agent config)"
        if form.startswith(tuple(k + "/" for k in kept[len(homes) :])) or sensitive_path(form):
            return "it is a key or credential location"
    return None


def _strings(value: Any, what: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError(f"job containment: {what} must be a list of non-empty strings")
    return tuple(value)


@dataclass(frozen=True)
class JobContainment:
    """What a guarded job's session may change: see the module docstring. Construction validates every field and
    raises ValueError; a policy that exists is a valid one."""

    #: The job's name: its directory under ``work_root``.
    job: str
    #: Where the jobs' directories live (``jobs.work_root``, see :func:`work_root`); absolute.
    work_root: str
    #: Globs relative to the clone (:func:`glob_match`) that write/edit may change. Empty: no file can be changed.
    allowed_paths: tuple[str, ...] = ()
    #: Absolute directories a gate or precheck reads: bound read-only in the sandbox.
    readonly_mounts: tuple[str, ...] = ()
    #: The job's own network flag (default off): the sandbox's network and the web tools.
    network: bool = False
    #: Extra hardline regexes for this job, on top of the ported ones (never instead of them).
    hardline: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.job, str) or not JOB_NAME.fullmatch(self.job):
            raise ValueError(f"job containment: invalid job name {self.job!r} ([a-z][a-z0-9-]{{1,30}})")
        if not isinstance(self.work_root, str) or not os.path.isabs(self.work_root):
            raise ValueError("job containment: work_root must be an absolute path")
        object.__setattr__(self, "work_root", os.path.normpath(self.work_root))
        object.__setattr__(self, "allowed_paths", _strings(self.allowed_paths, "allowed_paths"))
        object.__setattr__(self, "readonly_mounts", _strings(self.readonly_mounts, "readonly_mounts"))
        object.__setattr__(self, "hardline", _strings(self.hardline, "hardline"))
        if not isinstance(self.network, bool):
            raise ValueError("job containment: network must be true or false")
        for glob in self.allowed_paths:
            parts = glob.split("/")
            if glob.startswith("/") or ".." in parts or any(_is_git(p) for p in parts):
                raise ValueError(f"job containment: allowed path {glob!r} must be relative, without .. or .git")
        clone = self.clone
        _CLONES.update((os.path.normpath(clone), os.path.realpath(clone)))
        home = Path.home().resolve()
        if home.is_relative_to(Path(clone).resolve()) or protected_path(clone):
            raise ValueError(f"job containment: {clone} is the home directory, contains it, or is protected")
        for mount in self.readonly_mounts:
            if not os.path.isabs(mount) or ".." in mount.split("/"):
                raise ValueError(f"job containment: read-only mount {mount!r} must be an absolute path without ..")
            real, real_clone = Path(mount).resolve(), Path(clone).resolve()
            if real.is_relative_to(real_clone) or real_clone.is_relative_to(real):
                raise ValueError(f"job containment: read-only mount {mount!r} overlaps the job's clone")
            if why := mount_refusal(mount, Path.home()):
                raise ValueError(f"job containment: read-only mount {mount!r} is refused: {why}")
        for rx in self.hardline:
            try:
                re.compile(rx)
            except (re.error, OverflowError, RecursionError):
                raise ValueError("job containment: a hardline entry is not a valid regex") from None

    @property
    def clone(self) -> str:
        """The job's private clone, ``<work_root>/<job>/work``: the only place it changes."""
        return os.path.join(self.work_root, self.job, "work")

    def to_dict(self) -> dict[str, Any]:
        """What the session stores (``meta["containment"]``): the inputs, never the derived overlay."""
        return {
            "job": self.job,
            "work_root": self.work_root,
            "allowed_paths": list(self.allowed_paths),
            "readonly_mounts": list(self.readonly_mounts),
            "network": self.network,
            "hardline": list(self.hardline),
        }

    @classmethod
    def from_dict(cls, data: Any) -> JobContainment:
        """The policy :meth:`to_dict` stored. ValueError for anything else: a session whose stored policy cannot be
        read is not created (fail closed), it never runs uncontained."""
        if not isinstance(data, dict) or set(data) - _DICT_KEYS or not {"job", "work_root"} <= set(data):
            raise ValueError("job containment: the stored policy cannot be read")
        return cls(
            job=data["job"],
            work_root=data["work_root"],
            allowed_paths=data.get("allowed_paths", ()),
            readonly_mounts=data.get("readonly_mounts", ()),
            network=data.get("network", False),
            hardline=data.get("hardline", ()),
        )

    def hardline_overlay(self) -> list[str]:
        """The hardline regexes this session adds in every mode: :data:`JOB_HARDLINE`, the home directory's
        credential and agent paths (as ``~``, ``~user``, ``$HOME``, ``${HOME}`` and the home as written and resolved),
        the work root except this job's clone (and no ``..`` climbing out of it), then the job's own extras."""
        homes = "|".join(re.escape(h) for h in dict.fromkeys((os.path.expanduser("~"), os.path.realpath(Path.home()))))
        lines = [*JOB_HARDLINE, rf"""(?:~[^/\s'"~]*|\$HOME|\$\{{HOME\}}|{homes})/{_HOME_ENTRIES}{_END}"""]
        job = re.escape(self.job)
        for root in dict.fromkeys((self.work_root, os.path.realpath(self.work_root))):
            r = re.escape(root)
            lines.append(rf"""{r}(?=$|[\s'";&|)])|{r}/(?!{job}/work(?:/|$|[\s'";&|)]))""")
            lines.append(rf"""{r}/\S*/\.\.(?:/|$|[\s'";&|)])""")
        return [*lines, *self.hardline]

    def _relative(self, path: str) -> str | None:
        """``path`` (absolute, normalised) relative to the clone as written or resolved; None when outside."""
        for clone in dict.fromkeys((os.path.normpath(self.clone), os.path.realpath(self.clone))):
            if path == clone:
                return "."
            if path.startswith(clone.rstrip("/") + "/"):
                return path[len(clone.rstrip("/")) + 1 :]
        return None

    def _readable(self, path: str) -> bool:
        """``path`` (absolute, normalised) lies in the clone or in a read-only mount, as written or resolved."""
        if self._relative(path) is not None:
            return True
        mounts = {m for mount in self.readonly_mounts for m in (os.path.normpath(mount), os.path.realpath(mount))}
        return any(path == m or path.startswith(m.rstrip("/") + "/") for m in mounts)

    def _forms(self, raw: str, cwd: str) -> list[str] | None:
        """``raw`` from ``cwd`` as spelled, as the kernel opens it after a ``..`` and resolved; None when the OS
        refuses to resolve it."""
        p = hardline.expand_user(raw or ".")
        real = _real_strict(p if os.path.isabs(p) else os.path.join(cwd, p))
        return None if real is None else [*_abs_forms(raw, cwd), real]

    def refusal(self, tool: str, args: dict[str, Any], cwd: str | Path) -> str | None:
        """Why this session may not make the call (a deny in every mode), or None when the containment does not stop
        it (the permission engine still decides it)."""
        cwd_s = _norm(cwd)
        if tool in FILE_TOOLS:
            raw = str(args.get("path") or args.get("file") or ".")
            for form in self._forms(raw, cwd_s) or [None]:
                rel = None if form is None else self._relative(form)
                if rel is None:
                    return f"Job containment: {tool} reaches outside the job's clone: {raw}"
                if any(_is_git(p) for p in rel.split("/")):
                    return f"Job containment: the git metadata is never edited by a job: {raw}"
                if not any(glob_match(g, rel) for g in self.allowed_paths):
                    return f"Job containment: {rel} is not in the job's allowed_paths"
            return None
        if tool in READ_TOOLS:
            raw = str(args.get("path") or args.get("file") or ".")
            forms = self._forms(raw, cwd_s)
            if tool == "glob" and forms is not None:
                pattern = str(args.get("pattern") or "")
                # a `..` after a wildcard climbs from wherever the wildcard matched: no literal base can bound it
                forms = None if ".." in pattern.split("/") else [_glob_base(f, pattern) for f in forms]
                forms = None if forms is None else [*forms, *(_real_strict(f) for f in forms)]
            if forms is None or not all(f is not None and self._readable(f) for f in forms):
                return f"Job containment: {tool} reads only the job's clone and its read-only mounts, not {raw}"
            return None
        if tool == "bash":
            raw = str(args.get("cwd") or ".")
            forms = self._forms(raw, cwd_s)
            if forms is None or any(self._relative(f) is None for f in forms):
                return f"Job containment: bash runs only inside the job's clone, not in {raw}"
            return None
        if tool in WEB_TOOLS:
            return None if self.network else f"Job containment: {tool} needs the job's network flag"
        if tool == "task" and args.get("isolation") == "worktree":
            return "Job containment: a job's sub-agent works in the job's clone, not in a worktree"
        if tool in SAFE_TOOLS:
            return None
        return f"Job containment: {tool} is not available to a guarded job"
