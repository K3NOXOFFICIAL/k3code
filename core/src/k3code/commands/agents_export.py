"""``k3code agents export``: write the agent roster as another harness's agent files (Claude Code only for now)."""

from __future__ import annotations

import contextlib
import os
import secrets
import stat
from pathlib import Path

from k3code.subagents import export_claude
from k3code.subagents.types import load_agent_types

TARGETS = ("claude-code",)
SCOPES = ("project", "user")
#: Agent sources each scope exports: project agents never leave their project
SCOPE_SOURCES = {"project": ("builtin", "user", "project"), "user": ("builtin", "user")}
#: Never follow a symlink in the agents dir, and never block on a FIFO
_ENTRY_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def base_dir(scope: str, project_dir: Path) -> Path:
    return Path.home() if scope == "user" else project_dir


def out_dir(scope: str, project_dir: Path) -> Path:
    """``<project>/.claude/agents`` or ``~/.claude/agents``."""
    return base_dir(scope, project_dir) / ".claude" / "agents"


def _open_dir(dest: Path, base: Path) -> int:
    """An fd of ``dest``, checked to be under ``base``: ``dest`` resolves under ``base``, and the fd is the very dir
    found there (same device and inode), so a swap between the open and the check is caught.

    Every later stat, read and write is relative to this fd, so a dir swapped for a symlink after the check cannot
    redirect a write. ``dest`` itself may be a symlink, as long as it stays under ``base``.
    """
    fd = os.open(dest, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        resolved = dest.resolve()
        if not resolved.is_relative_to(base):
            raise OSError(f"resolves to {resolved}, outside {base}")
        opened, found = os.fstat(fd), os.stat(resolved)
        if (opened.st_dev, opened.st_ino) != (found.st_dev, found.st_ino):
            raise OSError(f"the dir opened is not the one at {resolved} (changed while opening)")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read(dir_fd: int, name: str) -> str:
    with os.fdopen(os.open(name, os.O_RDONLY | _ENTRY_FLAGS, dir_fd=dir_fd), encoding="utf-8") as f:
        return f.read()


def _write_atomic(dir_fd: int, name: str, text: str, mode: int | None) -> None:
    """Write via a temp file in the dir, then rename over ``name`` (never writes through a symlink).

    A new file gets 0o666 less the umask (as ``open`` would give it); an overwritten one keeps its permission bits.
    """
    tmp = f".k3-export-{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _ENTRY_FLAGS, 0o666, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if mode is not None:
                os.fchmod(f.fileno(), mode)
            f.write(text)
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp, dir_fd=dir_fd)
        raise


def _status(dir_fd: int | None, path: Path, text: str, *, dry_run: bool, force: bool) -> tuple[str, str | None]:
    """(status, warning or None) for one rendered file in the agents dir ``dir_fd`` (None: the dir does not exist yet,
    dry run only); writes it unless ``dry_run``."""
    skipped = "would-skip" if dry_run else "skipped"
    try:
        old_stat = None if dir_fd is None else os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        old_stat = None
    if old_stat is not None and stat.S_ISLNK(old_stat.st_mode):
        return skipped, f"warning: {path} is a symlink; left as is (even with --force)"
    if old_stat is not None and not stat.S_ISREG(old_stat.st_mode):
        return skipped, f"warning: {path} is not a regular file; left as is (even with --force)"
    old = None if dir_fd is None or old_stat is None else _read(dir_fd, path.name)
    if old == text:
        return "unchanged", None
    if old is not None and not export_claude.is_owned(old) and not force:
        return skipped, f"warning: {path} was not written by k3code; left as is (--force overwrites it)"
    if not dry_run:
        assert dir_fd is not None  # a real run opens (or creates) the dir before any file
        _write_atomic(dir_fd, path.name, text, None if old_stat is None else stat.S_IMODE(old_stat.st_mode) & 0o777)
    return ("would-write" if dry_run else "written"), None


def export_failed(lines: list[str]) -> bool:
    """True when a write failed (or would fail) and no file was (or would be) written or found unchanged: the run
    achieved nothing (exit 1). A dry run follows the same rule."""
    statuses = {line.split(" ", 1)[0] for line in lines}
    return bool(statuses & {"failed", "would-fail"}) and not statuses & {"written", "would-write", "unchanged"}


def export_lines(
    project_dir: Path,
    *,
    target: str = "claude-code",
    scope: str = "project",
    dry_run: bool = False,
    force: bool = False,
) -> list[str]:
    """Render every agent ``load_agent_types`` returns (trust rules apply) and write the changed ones.

    ``--scope user`` exports built-in and user agents only. Skipped, with a warning: an agent with an unsafe name or
    whose tools all lack a Claude Code equivalent, a target that is a symlink or not a regular file, an agents dir that
    resolves outside the project (or home), and a file without the ownership marker unless ``force``. A file the OS
    refuses to write (or an agents dir it refuses to create) is ``failed``, with a warning; the other agents still
    run. One line per file, then the warnings.
    """
    if target not in TARGETS:
        raise ValueError(f"unknown target {target!r}: only {', '.join(TARGETS)} is supported")
    dest = out_dir(scope, project_dir)
    base = base_dir(scope, project_dir).resolve()
    resolved = dest.resolve()
    if not resolved.is_relative_to(base):
        return [f"warning: {dest} resolves to {resolved}, outside {base}; nothing exported"]
    failed = "would-fail" if dry_run else "failed"
    lines: list[str] = []
    warnings: list[str] = []
    dir_fd: int | None = None
    dir_error = False
    try:
        if not dry_run:
            parent = dest.parent.resolve()  # again: a .claude swapped since the check above must not get an agents dir
            if not parent.is_relative_to(base):
                raise OSError(f"{dest.parent} resolves to {parent}, outside {base}")
            dest.mkdir(parents=True, exist_ok=True)
        if not dry_run or dest.is_dir():
            dir_fd = _open_dir(dest, base)
    except OSError as e:
        dir_error = True
        warnings.append(f"warning: {dest}: {e}; nothing written")
    try:
        for atype in load_agent_types(project_dir).values():
            if atype.source not in SCOPE_SOURCES[scope]:
                continue
            reason = export_claude.skip_reason(atype)
            if reason:
                lines.append(f"{'would-skip' if dry_run else 'skipped':<11} {atype.name!r}")
                warnings.append(f"warning: {atype.name!r}: {reason}; not exported")
                continue
            _, dropped = export_claude.map_tools(atype.tools)
            warnings += [f"warning: {atype.name}: tool {t!r} has no Claude Code equivalent; dropped" for t in dropped]
            path = dest / export_claude.file_name(atype)
            if dir_error:
                lines.append(f"{failed:<11} {path}")
                continue
            try:
                status, warning = _status(dir_fd, path, export_claude.render_agent(atype), dry_run=dry_run, force=force)
            except OSError as e:
                status, warning = failed, f"warning: {path}: {e}; not written"
            warnings += [warning] if warning else []
            lines.append(f"{status:<11} {path}")
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
    return lines + warnings
