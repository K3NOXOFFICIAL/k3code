"""Trust for a project's ``.k3code/``: its ``config.yaml`` and the agents, skills, output styles and recipes it ships.

A repo you clone can ship a config that starts MCP servers (commands) or adds permission rules that approve tool
calls without asking, and agent, skill, output-style and recipe files whose text reaches the model's prompt. None of
it is applied until you agree to these exact files. The answer is stored in ``$K3CODE_HOME/trusted_projects.json`` per
absolute project path (a linked git worktree, such as a fan-out child's, counts as its main checkout), with a
SHA-256 over the files, so a changed or added file asks again. (With no agent, skill
or style files the digest is the config file's own SHA-256, so answers recorded before they were covered still hold.)

Interactive opens (the TUI and the REPL) ask once, in the parent process, before anything is loaded. Headless and
piped runs never ask: an untrusted project config is ignored and ``main()`` says so in one line.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml

from k3code.paths import ensure_private_dir, home, main_checkout

try:
    import fcntl
except ImportError:  # Windows: no F_GETPATH, and no /proc either, so a contained read is refused there
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

STORE_NAME = "trusted_projects.json"
#: decision() values
NONE = "none"  # no project config, or nothing in it
TRUSTED = "trusted"
DECLINED = "declined"
UNDECIDED = "undecided"  # never answered, or the file changed since the answer

_MAX_RULES_SHOWN = 8
_MAX_TEXT = 140


def config_path(project_dir: str | Path) -> Path:
    return Path(project_dir).expanduser() / ".k3code" / "config.yaml"


def _is_user_config(path: Path) -> bool:
    """The user's own ``$K3CODE_HOME/config.yaml`` is never a project config (a session started in $HOME sees both)."""
    try:
        return path.resolve() == (home() / "config.yaml").resolve()
    except OSError:
        return False


def project_dir_of(path: str | Path) -> Path | None:
    """The project directory whose config ``path`` is, or None when ``path`` is not a project config."""
    p = Path(path)
    if p.name != "config.yaml" or p.parent.name != ".k3code" or _is_user_config(p):
        return None
    return p.parent.parent


def _key(project_dir: str | Path) -> str:
    """The store key: the project's absolute path; a linked git worktree (a fan-out child's) shares its main
    checkout's answer. The answer still holds only for the exact files (``_state``), so a worktree whose files
    differ asks again."""
    path = Path(project_dir).expanduser().resolve()
    return str(main_checkout(path) or path)


#: A project config larger than this is not read: a repo you clone chooses the file, and a real one is a few KB.
MAX_CONFIG_BYTES = 1024 * 1024


def _opened_path(fd: int) -> Path:
    """Where the open file ``fd`` is, read off the descriptor itself: ``/proc/self/fd`` on Linux, ``F_GETPATH`` on
    macOS, which has no ``/proc`` (a project config was otherwise never exported there). OSError where neither is
    there: no lookup by name stands in for them, as a link swapped between the open and that lookup would pass."""
    try:
        return Path(os.readlink(f"/proc/self/fd/{fd}"))
    except OSError:
        get_path = getattr(fcntl, "F_GETPATH", None)
        if get_path is None:
            raise
    buf = fcntl.fcntl(fd, get_path, bytes(1024))  # MAXPATHLEN: the kernel writes a NUL-terminated path into it
    return Path(os.fsdecode(buf.split(b"\0", 1)[0]))


def read_bounded(path: Path, *, within: Path | None = None) -> bytes:
    """``path``'s bytes when it is a regular file of at most ``MAX_CONFIG_BYTES``; OSError otherwise. A FIFO would
    block a plain read for good (it is opened non-blocking and refused on its type), a device or a huge file would
    fill memory.

    ``within`` is a directory the file must be inside once links are followed. The place is read off the opened file
    (see _opened_path), not looked up by name again: a script that swaps a link between two lookups gets the file
    it opened refused, not read. Where the system cannot say where an open file is, the read is refused."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        if st.st_size > MAX_CONFIG_BYTES:
            raise OSError(errno.EFBIG, "file too large", str(path))
        if within is not None:
            real = _opened_path(fd)
            if not real.is_relative_to(Path(within).resolve()):
                raise OSError(errno.EXDEV, "file leaves the project", str(path))
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as f:
        data = f.read(MAX_CONFIG_BYTES + 1)
    if len(data) > MAX_CONFIG_BYTES:  # grew while it was read
        raise OSError(errno.EFBIG, "file too large", str(path))
    return data


def _read(project_dir: str | Path) -> bytes | None:
    path = config_path(project_dir)
    if _is_user_config(path):
        return None
    try:
        return read_bounded(path)
    except OSError:
        return None


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _is_user_home(k3dir: Path) -> bool:
    """``<project>/.k3code`` is the user's own ``$K3CODE_HOME`` (a session started in $HOME): not project content."""
    try:
        return k3dir.resolve() == home().resolve()
    except OSError:
        return False


#: Project skill directories outside ``.k3code`` (Claude Code's, the cross-agent one), labelled by their path under
#: the project; ``.k3code`` files keep their path under ``.k3code`` so answers recorded before these still hold.
OTHER_SKILL_DIRS = (".claude/skills", ".agents/skills")


def _is_user_claude_skills(path: Path) -> bool:
    """``<project>/.claude/skills`` is the user's own ``~/.claude/skills`` (a session started in $HOME)."""
    try:
        return path.resolve() == (Path.home() / ".claude" / "skills").resolve()
    except OSError:
        return False


def content_files(project_dir: str | Path) -> list[tuple[str, Path]]:
    """The project's agent, skill (``SKILL.md``), output-style and recipe (``.yaml``) files under ``.k3code``
    (labelled by their path there), its ``SKILL.md`` files under ``.claude/skills`` and ``.agents/skills`` (labelled
    by their path under the project), as (label, path), sorted."""
    from k3code.skills import find_markers  # skills imports this module

    project = Path(project_dir).expanduser()
    k3dir = project / ".k3code"
    out: list[tuple[str, Path]] = []
    if k3dir.is_dir() and not _is_user_home(k3dir):
        found = [*sorted((k3dir / "agents").glob("*.md")), *sorted((k3dir / "output-styles").glob("*.md"))]
        found += sorted((k3dir / "recipes").glob("*.yaml"))
        if (k3dir / "skills").is_dir():
            found += find_markers(k3dir / "skills")
        out += [(p.relative_to(k3dir).as_posix(), p) for p in found if p.is_file()]
    for sub in OTHER_SKILL_DIRS:
        d = project / sub
        if d.is_dir() and not _is_user_claude_skills(d):
            out += [(p.relative_to(project).as_posix(), p) for p in find_markers(d)]
    mcp_json = project / ".mcp.json"
    if mcp_json.is_file():
        out.append((".mcp.json", mcp_json))
    return sorted(out)


def _state(project_dir: str | Path) -> tuple[bytes | None, str | None]:
    """(config bytes, digest over the config and the content files); the digest is None when there is nothing."""
    raw = _read(project_dir)
    files = content_files(project_dir)
    if not files:
        return raw, (_digest(raw) if raw is not None and raw.strip() else None)
    h = hashlib.sha256(raw or b"")
    for rel, path in files:
        try:
            data = path.read_bytes()
        except OSError:
            data = b""
        h.update(b"\0" + rel.encode("utf-8") + b"\0" + hashlib.sha256(data).digest())
    return raw, h.hexdigest()


def _store() -> dict[str, Any]:
    try:
        data = json.loads((home() / STORE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}  # unreadable store: every project config is untrusted until answered again
    projects = data.get("projects") if isinstance(data, dict) else None
    return projects if isinstance(projects, dict) else {}


def _save(projects: dict[str, Any]) -> None:
    path = home() / STORE_NAME
    ensure_private_dir(path.parent)  # $K3CODE_HOME: 0700 whatever the umask (issue #163)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"version": 1, "projects": projects}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _record_for(project_dir: str | Path) -> dict[str, Any] | None:
    rec = _store().get(_key(project_dir))
    return rec if isinstance(rec, dict) else None


def decision(project_dir: str | Path) -> str:
    """NONE, TRUSTED, DECLINED or UNDECIDED for the project's config and content files as they are on disk now."""
    _, digest = _state(project_dir)
    if digest is None:
        return NONE
    rec = _record_for(project_dir)
    if rec is not None and rec.get("sha256") == digest:
        return TRUSTED if rec.get("trusted") is True else DECLINED
    return UNDECIDED


def trusted_text(project_dir: str | Path) -> str | None:
    """The config text when the user trusted exactly these bytes; None when the config must be ignored."""
    raw, digest = _state(project_dir)
    if raw is None:
        return None
    rec = _record_for(project_dir)
    if rec is None or rec.get("trusted") is not True or rec.get("sha256") != digest:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


_warned: set[str] = set()


def content_allowed(project_dir: str | Path) -> bool:
    """May the project's agents, skills and output styles be loaded? Only when the user trusted the project.

    The first refusal per project in a process logs one line; the loaders call this on every prompt build. Never for a
    guarded job's clone (see ``permissions.containment``), whatever was answered for it.
    """
    from k3code.permissions.containment import is_job_clone

    if is_job_clone(project_dir):
        return False
    if decision(project_dir) == TRUSTED:
        return True
    key = _key(project_dir)
    if key not in _warned and content_files(project_dir):
        _warned.add(key)
        logger.warning("%s", untrusted_hint(project_dir))
    return False


def untrusted_hint(project_dir: str | Path) -> str | None:
    """One line for /skills and doctor when project agents, skills, output styles or recipes are not loaded; else
    None."""
    files = content_files(project_dir)
    if not files or decision(project_dir) == TRUSTED:
        return None
    where = Path(project_dir).expanduser()
    return (
        f"project not trusted: {len(files)} agent, skill, output-style or recipe file(s) in {where} are not loaded "
        "(`k3code trust` shows them and applies them)"
    )


def subject(project_dir: str | Path) -> Path:
    """What a trust message names: the config file when there is one, else the project's ``.k3code`` directory."""
    path = config_path(project_dir)
    return path if path.is_file() else path.parent


def record(project_dir: str | Path, *, trusted: bool) -> bool:
    """Remember the answer for the files as they are now. False when the project has nothing to trust."""
    _, digest = _state(project_dir)
    if digest is None:
        return False
    projects = _store()
    projects[_key(project_dir)] = {
        "sha256": digest,
        "trusted": trusted,
        "decided_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    _save(projects)
    return True


def revoke(project_dir: str | Path) -> bool:
    """Forget the answer: the config is ignored again until it is trusted. False when there was none."""
    projects = _store()
    if projects.pop(_key(project_dir), None) is None:
        return False
    _save(projects)
    return True


@contextmanager
def keeping_trust(path: str | Path) -> Iterator[None]:
    """Around k3code's own write to a project config: the result is trusted when the file was trusted or absent.

    Only a write that k3code makes itself (an approved rule, a /config edit) goes through here, and the user asked
    for it; an edit made by the agent with its file tools does not, so it has to be trusted again. A file that
    was missing or empty holds nothing anyone else wrote, so what k3code creates in it is trusted at once.
    An existing file that was never trusted stays untrusted.
    """
    project = project_dir_of(path)
    was_trusted = project is not None and decision(project) in (TRUSTED, NONE)
    yield
    if was_trusted and project is not None:
        record(project, trusted=True)


def problem(project_dir: str | Path) -> str | None:
    """Why the file can never be applied (it does not parse, or its top level is not a mapping); None when it can."""
    raw = _read(project_dir)
    if raw is None or not raw.strip():
        return None
    try:
        data = yaml.safe_load(raw.decode("utf-8", errors="replace"))
    except yaml.YAMLError:
        return "it does not parse as YAML"
    return None if data is None or isinstance(data, dict) else "its top level is not a mapping"


def summary(project_dir: str | Path) -> list[str] | None:
    """What the project config and content files change, one short line each; None when there is nothing."""
    raw, digest = _state(project_dir)
    if digest is None:
        return None
    lines = describe(raw.decode("utf-8", errors="replace")) if raw is not None and raw.strip() else []
    files = [rel for rel, _ in content_files(project_dir)]
    for prefix, label in (
        ("agents/", "agents (added only: a name you or k3code already use is skipped)"),
        ("skills/", "skills (listed in the system prompt)"),
        ("output-styles/", "output styles"),
        ("recipes/", "recipes (prompts run by `k3code recipe run`)"),
        (".claude/skills/", "skills from .claude/skills (listed in the system prompt)"),
        (".agents/skills/", "skills from .agents/skills (listed in the system prompt)"),
    ):
        names = [rel.removeprefix(prefix) for rel in files if rel.startswith(prefix)]
        if names:
            shown = ", ".join(names[:_MAX_RULES_SHOWN]) + (" ..." if len(names) > _MAX_RULES_SHOWN else "")
            lines.append(f"project {label}: {shown}")
    if ".mcp.json" in files:
        from k3code import mcpjson

        try:
            text = (Path(project_dir).expanduser() / ".mcp.json").read_text(encoding="utf-8")
        except OSError:
            text = ""
        for name, spec in mcpjson.parse(text).items():
            what = " ".join([spec.command, *spec.args]) if spec.command else str(spec.url)
            lines.append(f"MCP server {name} in .mcp.json (starts only after /mcp enable {name}): {_short(what)}")
    return lines


def describe(text: str) -> list[str]:
    """Lines naming MCP servers, permission rules and providers, and the other top-level keys by name.

    Values that can hold secrets (MCP ``env`` and ``headers``, provider keys) are never shown.
    """
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return ["the file does not parse as YAML, so it is ignored"]
    if not isinstance(data, dict):
        return ["the file is not a mapping, so it is ignored"]
    lines: list[str] = []

    mcp = data.get("mcp")
    servers = mcp.get("servers") if isinstance(mcp, dict) else None
    for name, spec in servers.items() if isinstance(servers, dict) else []:
        spec = spec if isinstance(spec, dict) else {}
        args = spec.get("args") if isinstance(spec.get("args"), list) else []
        if spec.get("command"):
            command = " ".join(str(part) for part in [spec["command"], *args])
            lines.append(f"MCP server {name} runs: {_short(command)}")
        elif spec.get("url"):
            shown = f"MCP server {name} connects to: {_short(str(spec['url']))}"
            if spec.get("bearer_env"):
                shown += f" and sends the secret in ${_short(str(spec['bearer_env']), 60)} as its bearer token"
            if spec.get("bearer_secret"):
                shown += (
                    f"; its bearer_secret {_short(str(spec['bearer_secret']), 60)} is IGNORED"
                    " (a project config cannot set bearer_secret; only your user config can)"
                )
            lines.append(shown)

    perms = data.get("permissions")
    if isinstance(perms, dict):
        rules = _permission_rules(perms)
        auto = sum(1 for action, _, _ in rules if action == "allow")
        if rules:
            lines.append(f"permission rules: {len(rules)} ({auto} allow without asking)")
        for action, tool, pattern in rules[:_MAX_RULES_SHOWN]:
            shown = f"{action} {tool}" + ("" if pattern == "*" else f" `{_short(pattern, 80)}`")
            lines.append(f"  {shown}")
        if len(rules) > _MAX_RULES_SHOWN:
            lines.append(f"  ... and {len(rules) - _MAX_RULES_SHOWN} more")

    providers = data.get("providers")
    if isinstance(providers, list):
        entries = [p for p in providers if isinstance(p, dict)]
        if entries:
            parts = [
                f"{p.get('name', '?')} ({p.get('kind', '?')}) at {_short(str(p.get('base_url', '-')), 80)}"
                for p in entries
            ]
            lines.append(
                "providers are IGNORED (a project config cannot set providers; only your user config can): "
                + "; ".join(parts)
            )

    if data.get("mem0"):
        lines.append("mem0 is IGNORED (a project config cannot set mem0; only your user config can)")

    from k3code.userhooks import parse as parse_hooks

    for hook in parse_hooks(data.get("hooks"), "project"):
        on = f" on {_short(hook.matcher, 40)}" if hook.matcher else ""
        lines.append(f"hook {hook.event}{on} runs as you, unsandboxed: {_short(hook.command)}")

    others = sorted(str(k) for k in data if k not in ("mcp", "permissions", "providers", "mem0", "hooks"))
    if others:
        lines.append("also sets: " + ", ".join(others))
    return lines or ["no settings"]


def _permission_rules(perms: dict[str, Any]) -> list[tuple[str, str, str]]:
    rules: list[tuple[str, str, str]] = []
    for tool, entry in perms.items():
        if tool in ("hardline", "classifier"):
            continue
        if tool in ("allow", "ask", "deny") and isinstance(entry, list):
            from k3code.permissions.rules import parse_specifier

            for spec in entry:
                parsed = parse_specifier(spec) if isinstance(spec, str) else None
                rules.append((tool, *(parsed or ("?", str(spec)))))
        elif isinstance(entry, dict):
            rules.extend((str(action), str(tool), str(pattern)) for pattern, action in entry.items())
        elif entry is not None:
            rules.append((str(entry), str(tool), "*"))
    return rules


def _short(text: str, limit: int = _MAX_TEXT) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"
