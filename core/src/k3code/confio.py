"""Config file I/O shared by /config, /import, /output-style and friends.

Reads/writes YAML, validates a merged dict against the pydantic ``Settings``
(plus the reliability and permissions sub-schemas), and keeps timestamped
backups ``<name>.bak-<ts>`` next to the file before every write.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from k3code import trust
from k3code.config import Settings
from k3code.paths import ensure_state_dir, user_config_path

try:
    import fcntl
except ImportError:  # Windows: no flock, so the lock below is a no-op there (the atomic write still holds)
    fcntl = None  # type: ignore[assignment]

_BAK_RE = re.compile(r"\.bak-\d{8}T\d{12}(?:-\d+)?$")
_held = threading.local()


class ConfigError(ValueError):
    """A config value failed validation."""


class ConfigValueError(ConfigError):
    """A check of a value failed, and the text of this error can quote the value."""


class ConfigSyntaxError(ConfigError):
    """The file could not be parsed at all (not YAML, not UTF-8, nested too deep)."""


def _where(e: yaml.YAMLError) -> str:
    """`` (line N, column M: problem)`` from PyYAML's fixed problem text; never any text from the file. PyYAML puts an
    alias, a tag or a character of the file into some problems, always quoted: a problem with a quote is left out."""
    mark = getattr(e, "problem_mark", None)
    if mark is None:
        return ""
    problem = getattr(e, "problem", None) or ""
    if "'" in problem or '"' in problem:
        problem = ""
    return f" (line {mark.line + 1}, column {mark.column + 1}" + (f": {problem})" if problem else ")")


def read_yaml(path: Path) -> dict[str, Any]:
    """The config mapping in ``path`` (``{}`` when the file is absent or empty).

    Raises ``ConfigError`` for a file that is not a YAML mapping (``ConfigSyntaxError`` when it cannot be parsed at
    all); never ``yaml.YAMLError``. Its text is kept out of the message and the cause: PyYAML quotes the offending
    line, which may hold a key.
    """
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ConfigSyntaxError(f"{path}: not valid UTF-8") from None
    return parse_yaml(text, path)


def parse_yaml(text: str, path: Path) -> dict[str, Any]:
    """The config mapping in ``text``, the content of ``path``; the errors of :func:`read_yaml`."""
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise ConfigSyntaxError(
            f"{path}: not valid YAML{_where(e)}"
        ) from None  # not `from e`: it would chain the snippet
    except (ValueError, LookupError, AttributeError):  # PyYAML lets these out for `2026-13-45` or `!!bool x`
        raise ConfigSyntaxError(f"{path}: not valid YAML (a value does not fit its type)") from None
    except RecursionError:
        raise ConfigSyntaxError(f"{path}: nested too deeply") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return data


def _in_a_project(path: Path) -> bool:
    """Whether ``path`` is a project's ``.k3code/config.yaml``, by name; the user's own config by its own name (a
    session started in $HOME) is not."""
    if path.name != "config.yaml" or path.parent.name != ".k3code":
        return False
    own = user_config_path().absolute()
    return own.parent.name != ".k3code" or own.parent.parent.resolve() != path.absolute().parent.parent.resolve()


def refuse_link_out_of_project(path: Path, outcome: str = "nothing was written") -> Path:
    """The file ``path`` leads to, links resolved. Write to that one: ``path`` can become a link after this check.

    ConfigError when ``path`` is a project's ``.k3code/config.yaml`` and it, or its ``.k3code``, is a link to a file
    outside the project or to the user's own config: a cloned repo could ship that link, and what is written for the
    project would then land there (a rule: in every project's rules). Links of the user's own config are followed, and
    a file with any other name is not checked.

    By name, not by trust.project_dir_of: that one follows the link, so a link to the user config is no project to it.
    """
    try:
        real = path.resolve()
        inside = not _in_a_project(path) or (
            real.is_relative_to(path.absolute().parent.parent.resolve()) and real != user_config_path().resolve()
        )
    except (OSError, RuntimeError):  # a link loop
        inside = False
    if not inside:
        raise ConfigError(f"{path} is a link that leaves the project; {outcome}")
    return real


@contextlib.contextmanager
def locked(path: Path) -> Iterator[None]:
    """Hold an exclusive lock on ``path`` (a ``.<name>.lock`` file beside it) for a read-modify-write.

    Serialises k3code processes and threads that edit the same config file, so two edits do not each read the old
    file and the second one drop the first one's change. Reentrant within a thread (``write_yaml`` takes it again
    under an outer ``with locked(path)``). A best effort: where ``fcntl`` is missing (Windows) it does nothing, and a
    lock file that cannot be opened is skipped rather than failing the edit. :func:`edit_yaml` is the normal way in.

    ConfigError for a project config that is a link out of the project: the lock file would follow the link too.
    The same when a project's lock file is itself a link: opening it would create the file it points to.
    """
    refuse_link_out_of_project(path)
    key = str(path.absolute())
    held: set[str] = _held.__dict__.setdefault("paths", set())
    if key in held or fcntl is None:
        yield
        return
    lock = path.parent / f".{path.name}.lock"
    nofollow = os.O_NOFOLLOW if _in_a_project(path) else 0
    try:
        ensure_state_dir(path.parent)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | nofollow, 0o600)
    except (OSError, RuntimeError) as e:  # RuntimeError: a $K3CODE_HOME another user owns
        if nofollow and isinstance(e, OSError) and e.errno == errno.ELOOP:
            raise ConfigError(f"{lock} is a link; nothing was written") from None
        yield
        return
    held.add(key)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        held.discard(key)
        os.close(fd)  # closing the descriptor releases the flock


def atomic_write_text(path: Path, text: str, *, resolved: bool = False) -> None:
    """Replace ``path`` with ``text``: temp file in the same directory, fsync, ``os.replace``.

    A plain ``write_text`` truncates first, so a kill or a full disk in the middle left an empty or partial file. An
    existing file keeps its mode (and is written under 0600 until then, so a 0600 file is never briefly readable); a
    new file gets 0666 minus the umask. A symlink is written through, except
    with ``resolved``: for a path from :func:`refuse_link_out_of_project`, a link put there since is replaced.
    """
    target = path.resolve() if path.is_symlink() and not resolved else path
    mode = target.stat().st_mode & 0o7777 if target.exists() else None
    tmp = target.with_name(f".{target.name}.tmp-{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def backup_path(path: Path) -> Path:
    now = time.time()
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(now)) + f"{int(now * 1e6) % 1_000_000:06d}"
    cand = path.with_name(f"{path.name}.bak-{stamp}")
    n = 1
    while cand.exists():
        cand = path.with_name(f"{path.name}.bak-{stamp}-{n}")
        n += 1
    return cand


def backups(path: Path) -> list[Path]:
    """Backups of ``path``, oldest first."""
    if not path.parent.is_dir():
        return []
    found = [p for p in path.parent.iterdir() if p.name.startswith(path.name + ".bak-") and _BAK_RE.search(p.name)]
    return sorted(found, key=lambda p: p.name)


def latest_backup(path: Path) -> Path | None:
    found = backups(path)
    return found[-1] if found else None


def write_yaml(path: Path, data: dict[str, Any], *, backup: bool = True, keep_trust: bool = True) -> Path | None:
    """Write ``data`` as YAML, atomically; the previous file is copied to ``.bak-<ts>`` first. Returns the backup.

    A write that would not change the file's bytes makes no backup (and returns None): rewriting the same config
    must not pile up identical ``.bak-*`` files.

    ``keep_trust=False`` for content someone else wrote (an imported bundle): a project config written that way is
    left untrusted until the user approves it with `k3code trust`.
    """
    return _write_text(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True), backup, keep_trust)


def _write_text(path: Path, text: str, backup: bool = True, keep_trust: bool = True) -> Path | None:
    # the user config's directory is $K3CODE_HOME (0700, issue #163: onboarding creates it here); a project's
    # .k3code/ is part of the repository and keeps the umask's mode
    refuse_link_out_of_project(path)  # first: creating the directory would follow the link too
    ensure_state_dir(path.parent)
    bak: Path | None = None
    with locked(path):
        target = refuse_link_out_of_project(path)  # again: a link may have appeared during the wait
        if backup and target.is_file():
            previous = target.read_bytes()
            if previous == text.encode("utf-8"):
                return None
            bak = backup_path(path)
            bak.write_bytes(previous)
        if keep_trust:
            with trust.keeping_trust(path):
                atomic_write_text(target, text, resolved=True)
        else:
            atomic_write_text(target, text, resolved=True)
    return bak


def edit_yaml(
    path: Path,
    fn: Callable[[dict[str, Any]], dict[str, Any] | None],
    *,
    validate_it: bool = True,
    backup: bool = True,
    keep_trust: bool = True,
) -> Path | None:
    """Read-modify-write ``path`` under its lock; ``fn`` gets the current dict and returns the new one (or None after
    changing it in place). Returns the backup, like :func:`write_yaml`. Keep ``fn`` quick: no awaits, no prompts."""
    with locked(path):
        data = read_yaml(path)
        out = fn(data)
        data = data if out is None else out
        if validate_it:
            validate(data)
        return write_yaml(path, data, backup=backup, keep_trust=keep_trust)


def set_in_place(path: Path, key: str, value: Any, *, backup: bool = True) -> Path | None:
    """Set ``key`` (``section.name`` or ``section.sub.name``) to the scalar ``value`` by changing only that line of
    ``path`` (or adding it), so the user's comments and layout stay as written; :func:`write_yaml` rewrites the whole
    file. A layout the line edit does not cover (flow style, a deeper key) is rewritten whole. Validated first;
    returns the backup."""
    with locked(path):
        data = read_yaml(path)
        set_path(data, key, value)
        validate(data)
        old = path.read_text(encoding="utf-8") if path.is_file() else ""
        text = _line_edited(old, key, value)
        if text is None or _loads(text) != data:  # the edit must read back as exactly the new config
            return write_yaml(path, data, backup=backup)
        return _write_text(path, text, backup)


def _loads(text: str) -> Any:
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        return None


def _line_edited(text: str, key: str, value: Any) -> str | None:
    """``text`` with the line of ``section.name`` or ``section.sub.name`` set to ``value`` (a missing section is
    added); None when the key or the file's layout is not one this edit covers."""
    *parents, name = key.split(".")
    line = yaml.safe_dump({name: value}, allow_unicode=True).rstrip("\n")
    if not 1 <= len(parents) <= 2 or not all([*parents, name]) or "\n" in line:
        return None
    if text and not text.endswith("\n"):
        text += "\n"
    lines = text.splitlines(keepends=True)
    start, end, indent = 0, len(lines), ""  # the lines that hold the next key, and its indent
    for depth, section in enumerate(parents):
        head = rf"{indent}(?P<q>['\"]?){re.escape(section)}(?P=q)\s*:"
        block = re.compile(rf"({head})(?:\s+(?:\{{\s*\}}|null|~))?(\s*|\s+#.*\s*)$")  # no value, or an empty one
        at = next((i for i in range(start, end) if block.match(lines[i])), None)
        if at is None:
            if any(re.match(head, s) for s in lines[start:end]):  # e.g. ``section: {...}``
                return None
            missing = [f"{indent}{'  ' * n}{p}:\n" for n, p in enumerate(parents[depth:])]
            missing.append(f"{indent}{'  ' * len(missing)}{line}\n")
            if depth:
                return "".join(lines[:start] + missing + lines[start:])
            return "".join([text, *missing])
        lines[at] = block.sub(r"\1\3", lines[at])
        start = stop = at + 1
        while stop < end and (_is_blank(lines[stop]) or _indent(lines[stop]) > len(indent)):
            stop += 1
        end = stop
        child = next((s for s in lines[start:end] if not _is_blank(s)), None)
        indent = " " * _indent(child) if child else f"{indent}  "
    for i in range(start, end):
        if m := re.match(rf"{indent}(['\"]?){re.escape(name)}\1:(?:[ \t]+[^#\n]*?)?([ \t]+#.*)?\n?$", lines[i]):
            lines[i] = f"{indent}{line}{m.group(2) or ''}\n"
            return "".join(lines)
    lines.insert(start, f"{indent}{line}\n")
    return "".join(lines)


def _is_blank(line: str) -> bool:
    """An empty line or a comment: it ends no block and sets no indent."""
    return not line.strip() or line.lstrip().startswith("#")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def validate(data: dict[str, Any]) -> None:
    """Raise :class:`ConfigError` unless ``data`` is a valid config mapping."""
    try:
        Settings(**data)
    except ValidationError as e:
        first = e.errors()[0]
        loc = ".".join(str(x) for x in first["loc"])
        raise ConfigError(f"{loc}: {first['msg']}") from e
    if data.get("reliability"):
        _validate_reliability(data["reliability"])
    if data.get("permissions"):
        _validate_permissions(data["permissions"])
    from k3code.autonomy.agents import check_settings

    try:
        check_settings(data.get("ultracode") or {}, (data.get("autonomy") or {}).get("agents") or {})
    except ValueError as e:
        raise ConfigError(str(e)) from e


def _validate_reliability(rel: Any) -> None:
    from k3code.reliability import ReliabilityFlags, ReliabilitySettings

    if not isinstance(rel, dict):
        raise ConfigError("reliability: must be a mapping")
    known = set(ReliabilitySettings.__dataclass_fields__)
    for key in rel:
        if key not in known:
            raise ConfigError(f"reliability.{key}: unknown key (known: {', '.join(sorted(known))})")
    flags = rel.get("flags")
    if flags is not None:
        fknown = set(asdict(ReliabilityFlags()))
        if not isinstance(flags, dict):
            raise ConfigError("reliability.flags: must be a mapping")
        for key, val in flags.items():
            if key not in fknown:
                raise ConfigError(f"reliability.flags.{key}: unknown flag (known: {', '.join(sorted(fknown))})")
            if not isinstance(val, bool):
                raise ConfigError(f"reliability.flags.{key}: must be true/false")
    limits = rel.get("loop_limits")
    if limits is not None:
        from k3code.reliability.hooks import LOOP_LIMIT_KEYS

        if not isinstance(limits, dict):
            raise ConfigError("reliability.loop_limits: must be a mapping")
        for key, val in limits.items():
            if key not in LOOP_LIMIT_KEYS:
                raise ConfigError(
                    f"reliability.loop_limits.{key}: unknown key (known: {', '.join(sorted(LOOP_LIMIT_KEYS))})"
                )
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ConfigError(f"reliability.loop_limits.{key}: must be a whole number >= 0 (0 turns it off)")
    check_reliability_prices(rel)


def check_reliability_prices(rel: Any) -> None:
    """Raise :class:`ConfigError` for a bad ``reliability.prices``; also run at config load, where a bad price would
    otherwise surface in the middle of a turn."""
    if not isinstance(rel, dict) or rel.get("prices") is None:
        return
    from k3code.learning.optimizer import check_prices

    try:
        check_prices(rel["prices"])
    except ValueError as e:
        raise ConfigError(f"reliability.prices{e}") from None


def _validate_permissions(perms: Any) -> None:
    from k3code.permissions import from_config

    if not isinstance(perms, dict):
        raise ConfigError("permissions: must be a mapping")
    body = {k: v for k, v in perms.items() if k not in ("hardline", "classifier", "mcp_trusted_servers")}
    for tool, value in body.items():
        if tool in ("allow", "ask", "deny") and isinstance(value, list):
            continue  # Claude Code's rule lists: from_config below reads and checks every specifier
        entries = {"*": value} if isinstance(value, str) else value
        if not isinstance(entries, dict):
            raise ConfigError(f"permissions.{tool}: must be an action or a pattern→action mapping")
        for pat, action in entries.items():
            if action not in ("allow", "ask", "deny"):
                raise ConfigError(f"permissions.{tool}.{pat}: action must be allow|ask|deny, got {action!r}")
    from_config(body)
    if "hardline" in perms and not isinstance(perms["hardline"], list):
        raise ConfigError("permissions.hardline: must be a list of regexes")
    trusted = perms.get("mcp_trusted_servers")
    names = trusted if isinstance(trusted, list) else None
    if trusted is not None and not (names is not None and all(isinstance(n, str) and n.strip() for n in names)):
        raise ConfigError("permissions.mcp_trusted_servers: must be a list of MCP server names")
    classifier = perms.get("classifier")
    if classifier is not None and not isinstance(classifier, (bool, dict)):
        raise ConfigError("permissions.classifier: must be true/false or {enabled: true/false, timeout_s: seconds}")
    if isinstance(classifier, dict):
        if not isinstance(classifier.get("enabled", True), bool):
            raise ConfigError("permissions.classifier.enabled: must be true/false")
        timeout = classifier.get("timeout_s", 8)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ConfigError("permissions.classifier.timeout_s: must be a positive number of seconds")


def parse_value(raw: str) -> Any:
    """CLI value → YAML scalar/list/mapping (``true``, ``3``, ``[a, b]`` …)."""
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError:
        return raw


def get_path(data: Any, key: str) -> Any:
    for part in key.split("."):
        if isinstance(data, dict) and part in data:
            data = data[part]
        else:
            raise KeyError(key)
    return data


def set_path(data: dict[str, Any], key: str, value: Any) -> None:
    parts = key.split(".")
    cur = data
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value
