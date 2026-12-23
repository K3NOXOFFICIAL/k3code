"""/permissions: show mode + effective rules by source, change mode, add/remove rules (suggest: learning_cmd)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml

from k3code import trust
from k3code.commands._util import pop_flag, reply, session_cwd
from k3code.paths import project_config_path, user_config_path
from k3code.permissions.engine import PermissionMode, builtin_defaults
from k3code.permissions.hardline import HARDLINE_NAMES
from k3code.permissions.rules import ACTION_RANK, Rule, expand, from_config
from k3code.permissions.state import PermissionState, persist_rules

USAGE = (
    "Usage: /permissions | mode <default|accept-edits|plan|auto|yolo> | "
    "allow|ask|deny <tool> <pattern> [--project|--user|--session] | rm <id> | suggest"
)
_SRC = {"builtin": "b", "user": "u", "project": "p", "session": "s"}


def _layers(perms: PermissionState) -> list[tuple[str, list[Rule]]]:
    return [
        ("builtin", builtin_defaults()),
        ("user", perms.user_rules),
        ("project", perms.project_rules),
        ("session", perms.session_rules),
    ]


def effective_rules(perms: PermissionState) -> list[tuple[str, str, Rule]]:
    """(id, source, rule) for every rule, ids like ``u1``/``p2``/``s1``/``b3`` (1-based within its source)."""
    return [(f"{_SRC[src]}{i}", src, r) for src, rules in _layers(perms) for i, r in enumerate(rules, 1)]


def format_overview(perms: PermissionState) -> str:
    lines = [f"Mode: {perms.mode.value}", "", "Rules (later sources override earlier ones):"]
    for rid, src, r in effective_rules(perms):
        lines.append(f"  {rid:<4} {r.action:<5} {r.tool} {r.pattern}  [{src}]")
    lines += ["", "Hardline (always denied, any mode):"]
    lines += [f"  - {name}" for name in HARDLINE_NAMES]
    lines += [f"  - (config) {h}" for h in perms.hardline_extra]
    return "\n".join(lines)


def _remove_from_config(path: Path, rule: Rule) -> bool:
    if not path.is_file():
        return False
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"{path} is not valid YAML ({type(e).__name__})") from None
    perms = data.get("permissions") or {}
    section = perms.get(rule.tool)
    hit = None
    if isinstance(section, dict):
        hit = next((k for k, v in section.items() if expand(str(k)) == rule.pattern and v == rule.action), None)
    if isinstance(section, str) and rule.pattern == "*" and section == rule.action:
        del perms[rule.tool]
        _keep_siblings(perms, rule, from_config({rule.tool: section}, []))
    elif hit is not None:
        del section[hit]
        if not section:
            del perms[rule.tool]
        _keep_siblings(perms, rule, from_config({rule.tool: {hit: rule.action}}, []))
    elif not _remove_from_list(perms, rule):
        return False
    with trust.keeping_trust(path):
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return True


def _remove_from_list(perms: dict[str, Any], rule: Rule) -> bool:
    """Drop the entry of a Claude Code list (``permissions.deny: ["Read(src/**)"]``) that the config loader reads as
    ``rule``; False when there is none. An entry can stand for several rules (``Read(secrets)`` also covers what is
    inside), so of two that match, the one that stands for fewer goes; its other rules stay (_keep_siblings)."""
    entries = perms.get(rule.action)
    if not isinstance(entries, list):
        return False
    readings = [from_config({rule.action: [entry]}, []) for entry in entries]
    matches = [i for i, rules in enumerate(readings) if rule in rules]
    if not matches:
        return False
    gone = min(matches, key=lambda i: len(readings[i]))
    del entries[gone]
    if not entries:
        del perms[rule.action]
    _keep_siblings(perms, rule, readings[gone])
    return True


def _keep_siblings(perms: dict[str, Any], rule: Rule, reading: list[Rule]) -> None:
    """Write what a removed entry stood for besides ``rule`` back as explicit ``permissions.<tool>: {pattern: action}``:
    removing one rule must not silently drop another (a deny above all). ValueError, naming every rule of the entry,
    when a sibling cannot be written without bringing ``rule`` back (``mcp__a__b: deny`` is always read as
    ``mcp__a__b__*`` too)."""
    siblings = [r for r in reading if r != rule]
    if any(rule in from_config({r.tool: {r.pattern: r.action}}, []) for r in siblings):
        names = ", ".join(f"{r.action} {r.tool} {r.pattern}" for r in reading)
        raise ValueError(f"{rule.tool} {rule.pattern} cannot be removed alone: its config entry stands for {names}.")
    for r in siblings:
        section = perms.get(r.tool)
        if not isinstance(section, dict):
            section = {} if section is None else {"*": section}
            perms[r.tool] = section
        key = next((k for k in section if isinstance(k, str) and expand(k) == r.pattern), r.pattern)
        # a stricter action already there stays (one that is not an action at all is enforced as a deny)
        if key not in section or ACTION_RANK.get(str(section[key]), ACTION_RANK["deny"]) < ACTION_RANK[r.action]:
            section[key] = r.action


def _lost_by_overwrite(path: Path, rule: Rule) -> list[Rule]:
    """The rules that go when persist_rules replaces the ``permissions.<tool>`` entry of ``rule``'s pattern: what that
    entry stands for (``mcp__fs: deny`` is ``mcp__fs__*`` too) besides the pattern being set, and that ``rule`` does
    not set at least as strictly. Raises ValueError, before anything is written, when they cannot be kept."""
    data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.is_file() else {}
    section = (data.get("permissions") or {}).get(rule.tool)
    entries = section if isinstance(section, dict) else {} if section is None else {"*": section}
    if rule.pattern not in entries:
        return []
    old = from_config({rule.tool: {rule.pattern: entries[rule.pattern]}}, [])
    new = {
        (r.tool, r.pattern): ACTION_RANK[r.action] for r in from_config({rule.tool: {rule.pattern: rule.action}}, [])
    }
    new[(rule.tool, rule.pattern)] = ACTION_RANK["deny"]  # the rule being replaced: the user's new action stands
    lost = [r for r in old if new.get((r.tool, r.pattern), 0) < ACTION_RANK[r.action]]
    _keep_siblings({}, rule, lost)
    return lost


Scope = Literal["session", "project", "user"]
_SCOPES = ("session", "project", "user")
_ACTIONS = ("allow", "ask", "deny")


def _config_path(perms: PermissionState, scope: str) -> Path:
    # NOTE: the project file is keyed on perms.cwd, as /permissions always did; the approval "always" path
    # (gateway server) writes to project_config_path(project_dir or cwd), which differs for a subdirectory cwd.
    return user_config_path() if scope == "user" else project_config_path(perms.cwd)


def remove_rule(perms: PermissionState, rule_id: str) -> bool:
    """Remove the rule listed as ``rule_id``; False when there is no such rule (or its config entry is gone).

    Raises ValueError for a built-in rule (those cannot be removed, only overridden) and for a rule whose config entry
    also stands for others that cannot be kept without it.
    """
    found = _find(perms, rule_id)
    return found is not None and _remove(perms, *found)


def _find(perms: PermissionState, rule_id: str) -> tuple[str, Rule] | None:
    """(source, rule) listed as ``rule_id``; ValueError for a built-in rule."""
    found = {rid: (src, r) for rid, src, r in effective_rules(perms)}.get(rule_id)
    if found is not None and found[0] == "builtin":
        raise ValueError("Built-in rules cannot be removed; add an overriding rule instead.")
    return found


def _remove(perms: PermissionState, src: str, rule: Rule) -> bool:
    """Remove ``rule`` (by value) from source ``src``; False when its config entry is gone."""
    if src == "session":
        perms.session_rules.remove(rule)
        return True
    if not _remove_from_config(_config_path(perms, src), rule):
        return False
    perms.reload()
    return True


def set_rule(
    perms: PermissionState, *, action: str, tool: str, pattern: str, scope: Scope, replace_id: str | None = None
) -> dict[str, Any]:
    """Add ``action tool pattern`` to ``scope`` (replacing rule ``replace_id``, when given); the stored rule.

    Raises ValueError for an unknown scope or action, a ``replace_id`` that names no rule, or a built-in one.
    """
    if scope not in _SCOPES:
        raise ValueError(f"Unknown scope: {scope} (session, project or user)")
    if action not in _ACTIONS:
        raise ValueError(f"Unknown action: {action} (allow, ask or deny)")
    # Resolve the rule to replace before writing (ids shift once the new rule is in), and remove it only after the
    # add succeeded, so a failing add keeps it.
    old = _find(perms, replace_id) if replace_id is not None else None
    if replace_id is not None and old is None:
        raise ValueError(f"No rule {replace_id}.")
    rule = Rule(tool=tool, pattern=expand(pattern), action=action)  # type: ignore[arg-type]
    path: Path | None = None
    if scope == "session":
        perms.session_rules.append(rule)
    else:
        path = _config_path(perms, scope)
        lost = _lost_by_overwrite(path, rule)
        persist_rules(path, [rule])
        if lost:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            _keep_siblings(data["permissions"], rule, lost)
            with trust.keeping_trust(path):
                path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        perms.reload()
    if old is not None:
        src, old_rule = old
        # persist_rules overwrote a config entry with the same tool and pattern: that entry is the new rule now
        overwritten = scope != "session" and src == scope and (old_rule.tool, old_rule.pattern) == (tool, rule.pattern)
        try:
            removed = overwritten or _remove(perms, src, old_rule)
        except ValueError as e:
            raise ValueError(f"Added the new rule, but {e}") from None
        if not removed:
            raise ValueError(f"Added the new rule, but rule {replace_id} could not be removed.")
    return {
        "action": action,
        "tool": tool,
        "pattern": rule.pattern,
        "scope": scope,
        "path": str(path) if path else None,
    }


def handle(ctx: Any, session_id: str | None, args: list[str]) -> dict[str, Any] | None:
    """Handle every sub-command except ``suggest``; None = not mine."""
    live = ctx.sessions.get(session_id) if session_id else None
    perms: PermissionState = live.perms if live is not None else PermissionState(cwd=session_cwd(ctx, session_id))
    perms.reload()
    sub = args[0] if args else ""
    if not sub or sub == "list":
        return reply(format_overview(perms))
    if sub == "mode":
        if len(args) < 2:
            return reply(f"Mode: {perms.mode.value}\n{USAGE}")
        try:
            mode = PermissionMode(args[1])
        except ValueError:
            mode = None
        if mode is None:
            return reply(f"Unknown mode: {args[1]}")
        if live is None:
            return reply("No active session to change the mode of.")
        live.set_mode(mode)
        return reply(f"Permission mode: {mode.value}")
    if sub in ("allow", "ask", "deny"):
        rest = args[1:]
        project, user, session = (pop_flag(rest, f) for f in ("--project", "--user", "--session"))
        if len(rest) < 2:
            return reply(USAGE)
        tool, pattern = rest[0], " ".join(rest[1:])
        scope: Scope = "session" if session else "user" if user and not project else "project"
        stored = set_rule(perms, action=sub, tool=tool, pattern=pattern, scope=scope)
        where = "session"
        if stored["path"] is not None:
            path = Path(stored["path"])
            where = f"{'user' if path == user_config_path() else 'project'} ({path})"
        return reply(f"{sub} {tool} {pattern} added to {where}.")
    if sub == "rm":
        if len(args) < 2:
            return reply("Usage: /permissions rm <id>  (ids from /permissions)")
        by_id = {rid: (src, r) for rid, src, r in effective_rules(perms)}
        found = by_id.get(args[1])
        if found is None:
            return reply(f"No rule {args[1]}.")
        src = found[0]
        try:
            removed = remove_rule(perms, args[1])
        except ValueError as e:  # a built-in rule
            return reply(str(e))
        if src == "session":
            return reply(f"Removed {args[1]}.")
        path = _config_path(perms, src)
        if not removed:
            return reply(f"{args[1]} was not found in {path}.")
        return reply(f"Removed {args[1]} from {path}.")
    return None
