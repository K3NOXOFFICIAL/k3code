"""``k3code agents export``: write the agent roster as another harness's agent files (Claude Code only for now)."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from k3code.subagents import export_claude
from k3code.subagents.types import load_agent_types

TARGETS = ("claude-code",)
SCOPES = ("project", "user")
#: Agent sources each scope exports: project agents never leave their project
SCOPE_SOURCES = {"project": ("builtin", "user", "project"), "user": ("builtin", "user")}


def base_dir(scope: str, project_dir: Path) -> Path:
    return Path.home() if scope == "user" else project_dir


def out_dir(scope: str, project_dir: Path) -> Path:
    """``<project>/.claude/agents`` or ``~/.claude/agents``."""
    return base_dir(scope, project_dir) / ".claude" / "agents"


def _write_atomic(path: Path, text: str) -> None:
    """Write via a temp file in the same dir, then rename over ``path`` (never writes through a symlink)."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".k3-export-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _status(path: Path, text: str, dest: Path, *, dry_run: bool, force: bool) -> tuple[str, str | None]:
    """(status, warning or None) for one rendered file in the resolved ``dest``; writes it unless ``dry_run``."""
    skipped = "would-skip" if dry_run else "skipped"
    if path.is_symlink():
        return skipped, f"warning: {path} is a symlink; left as is (even with --force)"
    if path.resolve().parent != dest:
        return skipped, f"warning: {path} resolves outside {dest}; left as is"
    old = path.read_text(encoding="utf-8") if path.is_file() else None
    if old == text:
        return "unchanged", None
    if old is not None and not export_claude.is_owned(old) and not force:
        return skipped, f"warning: {path} was not written by k3code; left as is (--force overwrites it)"
    if not dry_run:
        dest.mkdir(parents=True, exist_ok=True)
        _write_atomic(path, text)
    return ("would-write" if dry_run else "written"), None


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
    whose tools all lack a Claude Code equivalent, a target that is a symlink, an agents dir that resolves outside the
    project (or home), and a file without the ownership marker unless ``force``. One line per file, then the warnings.
    """
    if target not in TARGETS:
        raise ValueError(f"unknown target {target!r}: only {', '.join(TARGETS)} is supported")
    dest = out_dir(scope, project_dir)
    base = base_dir(scope, project_dir).resolve()
    resolved = dest.resolve()
    if not resolved.is_relative_to(base):
        return [f"warning: {dest} resolves to {resolved}, outside {base}; nothing exported"]
    lines: list[str] = []
    warnings: list[str] = []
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
        status, warning = _status(path, export_claude.render_agent(atype), resolved, dry_run=dry_run, force=force)
        warnings += [warning] if warning else []
        lines.append(f"{status:<11} {path}")
    return lines + warnings
