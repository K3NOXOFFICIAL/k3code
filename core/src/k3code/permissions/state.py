"""Per-session permission state, config loading and persistence of approvals."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml

from k3code import confio, trust
from k3code.paths import ensure_private_dir, ensure_state_dir, private_file, user_config_path

from .containment import JobContainment
from .engine import Decision, PermissionMode, decide, parallel_mcp
from .rules import ACTION_RANK, Rule, expand, from_config

if TYPE_CHECKING:
    from k3code.mcpclient import McpToolInfo

MODE_CYCLE = [
    PermissionMode.DEFAULT,
    PermissionMode.ACCEPT_EDITS,
    PermissionMode.PLAN,
    PermissionMode.AUTO,
    PermissionMode.YOLO,
]
logger = logging.getLogger(__name__)


def _home() -> Path:
    return Path(os.environ.get("K3CODE_HOME", str(Path.home() / ".k3code"))).expanduser()


#: What a config whose ``permissions:`` cannot be read at all contributes: a deny for every call that no more specific
#: rule decides, with :data:`UNREADABLE_HARDLINE` for bash. Contributing nothing let auto allow what it denied.
UNREADABLE: tuple[Rule, ...] = (Rule(tool="*", pattern="*", action="deny"),)
#: What a ``permissions.hardline`` that is not a list of regexes, or that sits in a config whose ``permissions:``
#: cannot be read at all, contributes in their place: one that matches every command (a regex comment matches the
#: empty string), so every bash command is hardline-denied in every mode. A deny rule would not do: yolo skips the
#: rules for bash, so the user's own hardline lapsed. The builtin hardline list still runs first.
UNREADABLE_HARDLINE = "(?#permissions.hardline cannot be read: every bash command is denied)"
_warned: set[tuple[str, str]] = set()


def _unreadable(why: str) -> tuple[list[Rule], list[str], list[str]]:
    """What a config whose ``permissions:`` cannot be read at all gives: its rules and its hardline both fail closed."""
    problem = f"{why}; every bash command is hardline-denied, every other call no rule allows is denied"
    return list(UNREADABLE), [UNREADABLE_HARDLINE], [problem]


def load_permissions_config(path: Path, others: Iterable[str] = ()) -> tuple[list[Rule], list[str]]:
    """Read ``permissions:`` from a config.yaml: (rules, extra hardline regexes). Malformed content fails closed."""
    rules, hard, problems = read_permissions(path, others)
    _warn_once(str(path), problems)
    return rules, hard


def permissions_from_text(
    text: str | None, source: str = "config", others: Iterable[str] = ()
) -> tuple[list[Rule], list[str]]:
    """The ``permissions:`` section of config text: (rules, extra hardline regexes). Malformed content fails closed."""
    rules, hard, problems = parse_permissions(text, others)
    _warn_once(source, problems)
    return rules, hard


def read_permissions(path: Path, others: Iterable[str] = ()) -> tuple[list[Rule], list[str], list[str]]:
    """:func:`parse_permissions` of a config.yaml; a missing file has no rules, an unreadable one fails closed."""
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else None
    except FileNotFoundError:
        text = None
    except (OSError, UnicodeDecodeError):
        return _unreadable("cannot read the file")
    return parse_permissions(text, others)


def parse_permissions(text: str | None, others: Iterable[str] = ()) -> tuple[list[Rule], list[str], list[str]]:
    """(rules, extra hardline regexes, problems) of config text. ``others``: the MCP server names every other source
    configures (see rules.from_config).

    Fails closed and says so in ``problems``: an invalid entry is a deny (``from_config``), an invalid
    ``permissions.hardline`` gives :data:`UNREADABLE_HARDLINE`, and text whose ``permissions:`` cannot be read at all
    gives :data:`UNREADABLE` and :data:`UNREADABLE_HARDLINE`. No text, or no ``permissions:``, has no rules. Never
    raises: the gateway re-reads the config before every turn, and doctor reads it to say what is wrong.
    """
    try:
        data = yaml.safe_load(text) if text is not None else None
    # safe_load raises ValueError for a date or an !!int it cannot build and RecursionError for deep nesting
    except (yaml.YAMLError, ValueError, RecursionError):
        return _unreadable("not valid YAML")
    if data is not None and not isinstance(data, dict):
        return _unreadable("the file is not a mapping")
    section = (data or {}).get("permissions")
    if section is None:
        return [], [], []
    if not isinstance(section, dict):
        return _unreadable("permissions: is not a mapping")
    section = dict(section)
    section.pop("classifier", None)  # auto mode's classifier settings (permissions.classifier), not a tool's rules
    section.pop("mcp_trusted_servers", None)  # read from the user's own config only (mcp_trusted_servers), no rules
    problems: list[str] = []
    hard = _hardline(section.pop("hardline", None), problems)
    # the MCP servers this same file configures tell a server `mcp__engineering__slack` from one tool (_mcp_readings)
    mcp = (data or {}).get("mcp")
    servers = mcp.get("servers") if isinstance(mcp, dict) else None
    names = [str(s) for s in servers] if isinstance(servers, dict) else None
    return from_config(section, problems, servers=names, others=others), hard, problems


def _mcp_server_names(user_config: Path, project_dir: Path, project_text: str | None) -> frozenset[str]:
    """The names of the MCP servers of every source the MCP manager loads (gateway, mcpjson.merged): the user's and
    the trusted project's ``mcp.servers`` (an entry that defines no valid server too), the project's ``.mcp.json``
    (each server it declares, enabled or not) and the servers accepted from a project recipe. An allow
    ``mcp__a__b`` means the whole server only when none of them can share its tools' names (rules.from_config)."""
    from k3code import mcpjson
    from k3code.learning.projectstate import mcp_servers

    names: set[str] = set()
    for text in (_read_text(user_config), project_text):
        try:
            data = yaml.safe_load(text) if text is not None else None
        except (yaml.YAMLError, ValueError, RecursionError):
            continue  # its own rules fail closed (parse_permissions)
        mcp = data.get("mcp") if isinstance(data, dict) else None
        servers = mcp.get("servers") if isinstance(mcp, dict) else None
        names |= {str(s) for s in servers} if isinstance(servers, dict) else set()
    for read in (mcpjson.declared, mcp_servers):
        try:
            names |= set(read(project_dir))
        except (RecursionError, ValueError, OSError):  # a file that cannot be parsed runs no server; never raise
            continue
    return frozenset(names)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def mcp_trusted_servers(section: object) -> frozenset[str]:
    """``mcp_trusted_servers`` of the user's own ``permissions:`` section (config.load_user_section: a project config
    must never add a server): the MCP servers whose read-only tools run without a prompt (see engine.decide). Absent
    is empty; a value that is not a list of non-blank names is logged and empty as a whole (fails closed, never
    raises: the gateway reads it on every turn)."""
    raw = section.get("mcp_trusted_servers") if isinstance(section, dict) else None
    if raw is None:
        return frozenset()
    if not isinstance(raw, list) or not all(isinstance(n, str) and n.strip() for n in raw):
        _warn_once("permissions", ["mcp_trusted_servers: must be a list of MCP server names; ignored"])
        return frozenset()
    return frozenset(n.strip() for n in raw)  # a padded name in config names the same server as a clean one


def mcp_parallel_servers(section: object) -> frozenset[str]:
    """``parallel_servers`` of the user's own ``mcp:`` section, read as :func:`mcp_trusted_servers` reads its list:
    the MCP servers whose calls may run beside each other (see engine.parallel_mcp)."""
    raw = section.get("parallel_servers") if isinstance(section, dict) else None
    if raw is None:
        return frozenset()
    if not isinstance(raw, list) or not all(isinstance(n, str) and n.strip() for n in raw):
        _warn_once("mcp", ["parallel_servers: must be a list of MCP server names; ignored"])
        return frozenset()
    return frozenset(n.strip() for n in raw)


def _hardline(value: object, problems: list[str]) -> list[str]:
    """The extra regexes of ``permissions.hardline``, or :data:`UNREADABLE_HARDLINE` in place of all of them when any
    part is not a regex; each problem names the entry, never its text (a pattern may hold a secret). A blank entry is
    left out and reported, not failed closed."""
    if value is None:
        return []
    consequence = "every bash command is hardline-denied"
    if not isinstance(value, list):  # a string was split into one regex per character
        problems.append(f"permissions.hardline: must be a list of regexes; {consequence}")
        return [UNREADABLE_HARDLINE]
    hard: list[str] = []
    failed = False
    for n, rx in enumerate(value, 1):
        if not isinstance(rx, str):  # 5 became the regex "5", null the regex "None"
            problems.append(f"permissions.hardline entry {n}: not text (quote it); {consequence}")
            failed = True
            continue
        if not rx.strip():  # '' matches every command: one stray empty entry denied all bash
            problems.append(f"permissions.hardline[{n - 1}] is blank: ignored (it would match every command)")
            continue
        try:
            re.compile(rx)
        except (re.error, OverflowError, RecursionError):  # raised again on every bash call
            problems.append(f"permissions.hardline entry {n}: not a valid regex; {consequence}")
            failed = True
            continue
        hard.append(rx)
    return [UNREADABLE_HARDLINE] if failed else hard


def _warn_once(source: str, problems: list[str]) -> None:
    """Log each problem once per process: the config is re-read on every turn."""
    for problem in problems:
        if (source, problem) not in _warned:
            _warned.add((source, problem))
            logger.warning("%s: %s (k3code doctor lists every entry)", source, problem)


def project_config_path(cwd: str | Path) -> Path:
    return Path(cwd) / ".k3code" / "config.yaml"


def _refuse_link_out_of_project(path: Path) -> None:
    """ConfigError when ``path`` is a project's ``.k3code/config.yaml`` and it, or its ``.k3code``, is a link to a file
    outside the project or to the user's own config: a cloned repo could ship that link, and a rule approved for the
    project would then be written there (into every project's rules). Links of the user's own config are followed.

    By name, not by trust.project_dir_of: that one follows the link, so a link to the user config is no project to it.
    """
    if path.name != "config.yaml" or path.parent.name != ".k3code":
        return
    own = user_config_path().absolute()
    project = path.absolute().parent.parent
    try:
        root = project.resolve()
        if own.parent.name == ".k3code" and own.parent.parent.resolve() == root:
            return  # the user's own config by its own name (a session started in $HOME)
        real = path.resolve()
        inside = real.is_relative_to(root) and real != own.resolve()
    except (OSError, RuntimeError):  # a link loop
        inside = False
    if not inside:
        raise confio.ConfigError(f"{path} is a link that leaves the project; no rule was written")


def edit_permissions(path: Path, change: Callable[[dict[str, Any]], bool]) -> bool:
    """Let ``change`` edit the ``permissions:`` mapping of a config.yaml (created if missing) and write the file once,
    atomically and under its lock; its answer, and nothing is written when that is False. ConfigError, and nothing
    written, for a project config that is a link out of the project and for a file that is not valid YAML."""
    _refuse_link_out_of_project(path)  # first: the directory and the lock file below would follow the link too
    ensure_state_dir(path.parent)  # 0700 for the user config's $K3CODE_HOME, the umask's mode in a project
    with confio.locked(path):  # read-modify-write: two approvals at once must not drop one another's rule
        _refuse_link_out_of_project(path)  # again: the link may have been put there while this waited for the lock
        data: dict[str, Any] = {}
        if path.is_file():
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except yaml.YAMLError as e:
                raise confio.ConfigError(f"{path} is not valid YAML ({type(e).__name__})") from None
        if data.get("permissions") is None:  # missing, or an empty ``permissions:`` key
            data["permissions"] = {}
        if not change(data["permissions"]):
            return False
        with trust.keeping_trust(path):
            confio.atomic_write_text(path, yaml.safe_dump(data, sort_keys=False))
    return True


def persist_rules(path: Path, rules: list[Rule]) -> None:
    """Merge ``rules`` into ``permissions:`` of a config.yaml (see :func:`edit_permissions`). An entry that a rule
    overwrites can stand for more than its own pattern (``mcp__fs: deny`` is ``mcp__fs__*`` too): those other rules
    are kept, in the same write.

    A rule already written as a Claude Code list (``permissions.allow: ["Bash(git push:*)"]``) is left as it is:
    adding the same rule again would duplicate it (the list entry plus a new ``permissions.<tool>`` mapping)."""

    def merge(perms: dict[str, Any]) -> bool:
        lost: list[Rule] = []
        replaced: set[tuple[str, str]] = set()  # the user's new action stands for these
        for r in rules:
            if _in_list(perms, r):
                continue  # already there, as a Claude Code list entry
            entry = perms.get(r.tool)
            if not isinstance(entry, dict):
                entry = {} if entry is None else {"*": entry}
                perms[r.tool] = entry
            if r.pattern in entry:
                lost += from_config({r.tool: {r.pattern: entry[r.pattern]}}, [])
            entry[r.pattern] = r.action
            replaced.add((r.tool, r.pattern))  # not a rule skipped above: nothing was written for it
        keep_rules(perms, [r for r in lost if (r.tool, r.pattern) not in replaced])
        return True

    edit_permissions(path, merge)


def keep_rules(perms: dict[str, Any], rules: list[Rule]) -> None:
    """Write ``rules``, which an entry removed from ``perms`` stood for, back as explicit
    ``permissions.<tool>: {pattern: action}``. One that ``perms`` still holds at least as strictly is left out."""
    for r in rules:
        held = [ACTION_RANK[x.action] for x in from_config(perms, []) if (x.tool, x.pattern) == (r.tool, r.pattern)]
        if max(held, default=0) >= ACTION_RANK[r.action]:
            continue
        section = perms.get(r.tool)
        if not isinstance(section, dict):
            section = {} if section is None else {"*": section}
            perms[r.tool] = section
        key = next((k for k in section if isinstance(k, str) and expand(k) == r.pattern), r.pattern)
        section[key] = r.action


def _in_list(perms: dict[str, Any], rule: Rule) -> bool:
    """Whether the ``permissions.<action>`` list already sets ``rule``: the config loader reads one of its entries as
    this rule (it ignores ``allow: ["Edit(src/**)"]``), and ``permissions.<tool>`` has no other action for the same
    pattern (a deny there would win over the list's allow)."""
    entries = perms.get(rule.action)
    if not isinstance(entries, list) or rule not in from_config({rule.action: entries}, []):
        return False
    section = perms.get(rule.tool)
    mapping = section if isinstance(section, dict) else {} if section is None else {"*": section}
    return all(action == rule.action for pattern, action in mapping.items() if expand(str(pattern)) == rule.pattern)


#: decisions.jsonl is append-only; past this size a 24/7 agent's log grows forever, so the oldest half
#: is dropped (the learning hook reads recent rows first).
_DECISIONS_MAX_BYTES = 1_000_000


def log_decision(*, session: str, tool: str, pattern: str, choice: str, cwd: str, home: Path | None = None) -> None:
    """Append one approval decision to ``$K3CODE_HOME/decisions.jsonl`` (learning hook for M5)."""
    path = (home or _home()) / "decisions.jsonl"
    ensure_private_dir(path.parent)  # $K3CODE_HOME: 0700 whatever the umask (issue #163)
    try:
        if path.is_file() and path.stat().st_size > _DECISIONS_MAX_BYTES:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            # Atomic: a temp file then os.replace, so a crash mid-trim never truncates the log the next run reads.
            confio.atomic_write_text(path, "\n".join(lines[len(lines) // 2 :]) + "\n")
    except OSError:
        pass
    row = {"session": session, "tool": tool, "pattern": pattern, "choice": choice, "cwd": cwd, "ts": time.time()}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


#: Where an audit row's decision came from (see log_audit)
AUDIT_SOURCES = frozenset({"engine", "rule", "hardline", "classifier", "hook", "fail_closed", "approval"})
_AUDIT_ARGS_CHARS = 200
_AUDIT_REASON_CHARS = 300


def _args_summary(tool: str, args: dict[str, Any]) -> str:
    if tool == "bash":
        text = str(args.get("command", ""))
    elif "path" in args:
        text = str(args.get("path", ""))
    elif "url" in args:
        text = str(args.get("url", ""))
    else:
        text = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    return text[:_AUDIT_ARGS_CHARS]


def log_audit(
    *,
    session: str,
    tool: str,
    mode: str,
    action: str,
    source: str,
    reason: str,
    args: dict[str, Any],
    home: Path | None = None,
) -> None:
    """Append one permission outcome of a tool call to ``$K3CODE_HOME/permission_audit.jsonl``: what was decided,
    by what (:data:`AUDIT_SOURCES`) and why, with a short summary of the arguments. Credentials in the summary and the
    reason are masked (redact.scrub_text). Never raises: the audit trail must not fail the call it records."""
    try:
        from k3code.redact import scrub_text

        path = (home or _home()) / "permission_audit.jsonl"
        ensure_private_dir(path.parent)
        if path.is_file() and path.stat().st_size > _DECISIONS_MAX_BYTES:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            # Atomic: a temp file then os.replace, so a crash mid-trim never truncates the audit log.
            confio.atomic_write_text(path, "\n".join(lines[len(lines) // 2 :]) + "\n")
        row = {
            "ts": time.time(),
            "session": session,
            "tool": tool,
            "mode": mode,
            "action": action,
            "source": source,
            "reason": scrub_text(reason or "", opaque=True)[:_AUDIT_REASON_CHARS],
            "args": scrub_text(_args_summary(tool, args), opaque=True),
        }
        with private_file(path).open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - see the docstring
        logger.debug("permission audit row not written", exc_info=True)


#: session_rules is append-only (every "always"/"session" approval adds one); past this many rules every
#: permission decision pays a longer linear scan, so exact duplicates go and the oldest overflow is dropped.
_SESSION_RULES_MAX = 200


@dataclass
class PermissionState:
    """Mutable permission context shared by a session and its AgentLoop."""

    mode: PermissionMode = PermissionMode.DEFAULT
    cwd: Path = field(default_factory=Path.cwd)
    add_dirs: list[str] = field(default_factory=list)
    session_rules: list[Rule] = field(default_factory=list)
    user_config: Path | None = None  # default: $K3CODE_HOME/config.yaml
    user_rules: list[Rule] = field(default_factory=list)
    project_rules: list[Rule] = field(default_factory=list)
    hardline_extra: list[str] = field(default_factory=list)
    #: The project whose config and accepted rules apply (None = cwd): the CLI's --config-dir, a worktree child's
    #: parent project (its cwd is a fresh path under the one the user trusted).
    project_dir: Path | None = None
    #: In plan mode: the mode of the session the plan is made for (the plan-first planning turn, see engine.decide).
    plan_for: PermissionMode | None = None
    #: Set by reload(). decide() reloads first while it is unset: a loop built without a reload (`k3code -p`, the
    #: REPL, a sub-agent) applied none of the configured deny rules and hardline patterns.
    loaded: bool = field(default=False, init=False, repr=False)
    #: Auto mode's classifier verdicts for this session (permissions.classifier.classify): the gateway builds a loop
    #: per turn and tier, the session's state outlives them.
    classifier_cache: dict[tuple[str, str, str, str, str], tuple[str, str]] = field(
        default_factory=dict, init=False, repr=False
    )
    #: The user's permissions.mcp_trusted_servers and the connected MCP tool of a qualified name (McpManager.find),
    #: both set by the gateway per turn. Unset (a sub-agent, `k3code -p`: no MCP tools) every MCP call asks.
    mcp_trusted_servers: frozenset[str] = field(default_factory=frozenset, repr=False)
    mcp_lookup: Callable[[str], McpToolInfo | None] | None = field(default=None, repr=False)
    #: The user's mcp.parallel_servers, set with them: which calls may overlap (parallel_mcp), never what may run.
    mcp_parallel_servers: frozenset[str] = field(default_factory=frozenset, repr=False)
    #: A guarded job's containment (permissions.containment): its hardline overlay and path rules deny in every mode.
    #: Never cleared by reload(); sub-agents and the planning turn copy it, the gateway rebuilds it from the session.
    containment: JobContainment | None = None

    def reload(self) -> None:
        """Re-read user + project config (cheap; called per turn)."""
        # Rules the user accepted from a project recipe live in k3code's state for this project, not in the repo:
        # they rank as the user's own (k3code.learning.projectstate.rules_path).
        from k3code.learning.projectstate import rules_path

        project_dir = self.project_dir or self.cwd
        user_config = self.user_config or _home() / "config.yaml"
        # A project config the user has not trusted contributes no rules and no hardline patterns.
        text = trust.trusted_text(project_dir)
        servers = _mcp_server_names(user_config, project_dir, text)  # every source's, for an `mcp__a__b` allow
        user, user_hard = load_permissions_config(user_config, servers)
        accepted, accepted_hard = load_permissions_config(rules_path(project_dir), servers)
        user = [*user, *accepted]
        project, project_hard = (
            permissions_from_text(text, str(project_config_path(project_dir)), servers)
            if text is not None
            else ([], [])
        )
        self.user_rules, self.project_rules = user, project
        # the job overlay last: the config's entries keep their config-hardline-<n> numbers
        self.hardline_extra = [*user_hard, *accepted_hard, *project_hard, *self._overlay()]
        self.loaded = True

    def _overlay(self) -> list[str]:
        return self.containment.hardline_overlay() if self.containment is not None else []

    def _hardline(self) -> list[str]:
        """``hardline_extra`` with the containment's overlay, also when it was set after the last reload."""
        overlay = self._overlay()
        if not overlay:
            return self.hardline_extra
        return list(dict.fromkeys([*self.hardline_extra, *overlay]))

    def _trim_session_rules(self) -> None:
        seen: set[tuple[str, str, str]] = set()
        kept: list[Rule] = []
        for r in self.session_rules:
            key = (r.tool, r.pattern, r.action)
            if key in seen:
                continue
            seen.add(key)
            kept.append(r)
        if len(kept) > _SESSION_RULES_MAX:
            kept = kept[-_SESSION_RULES_MAX:]
        self.session_rules = kept

    def parallel_mcp(self, tool: str) -> Literal["read", "write"] | None:
        """Which other calls of the same reply this MCP tool may run beside (engine.parallel_mcp)."""
        return parallel_mcp(tool, self.mcp_trusted_servers, self.mcp_parallel_servers, self.mcp_lookup)

    def decide(self, tool: str, args: dict[str, object], *, headless: bool = False) -> Decision:
        if not self.loaded:
            self.reload()
        self._trim_session_rules()
        dec = decide(
            mode=self.mode,
            tool=tool,
            args=args,
            cwd=self.cwd,
            add_dirs=self.add_dirs,
            user_rules=self.user_rules,
            project_rules=self.project_rules,
            session_rules=self.session_rules,
            hardline_extra=self._hardline(),
            headless=headless,
            plan_for=self.plan_for,
            mcp_trusted_servers=self.mcp_trusted_servers,
            mcp_lookup=self.mcp_lookup,
        )
        # after every mode, rule and conversion: no allow rule, mode, hook or classifier reaches past the containment
        if (
            self.containment is not None
            and dec.action != "deny"
            and (why := self.containment.refusal(tool, args, self.cwd))
        ):
            return Decision(action="deny", message=why, patterns=dec.patterns, hardline="job-containment")
        return dec

    def cycle_mode(self) -> PermissionMode:
        """default → accept-edits → plan → auto → yolo → default (yolo last, so a Shift+Tab from default reaches it
        only after the three sandboxed or prompting modes)."""
        try:
            nxt = MODE_CYCLE[(MODE_CYCLE.index(self.mode) + 1) % len(MODE_CYCLE)]
        except ValueError:
            nxt = PermissionMode.DEFAULT
        self.mode = nxt
        return nxt
