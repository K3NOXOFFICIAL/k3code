# Vendored from anomalyco/opencode@ecc4916b5a9608c30e6dd58a67f2137b594407ca:
# packages/opencode/src/permission/index.ts, fromConfig/expand/merge (MIT).
# Ported to Python.
"""Permission rules: shape, config parsing, evaluation.

A rule is ``{"tool": <tool>, "pattern": <wildcard>, "action": <action>}``
where action is ``allow`` | ``ask`` | ``deny`` and ``tool`` follows the
opencode ``permission`` vocabulary: ``read``, ``edit``, ``bash`` for the
gated tools, any other tool name for the rest.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any, Literal, cast

from . import wildcard

Action = Literal["allow", "ask", "deny"]

ACTION_RANK: dict[str, int] = {"allow": 1, "ask": 2, "deny": 3}
#: Rule.layer values as assigned by merge(builtin, user, project, session).
USER_LAYER, PROJECT_LAYER, SESSION_LAYER = 1, 2, 3


@dataclass(frozen=True)
class Rule:
    tool: str
    pattern: str
    action: Action
    layer: int = field(default=0, compare=False)  # source: 0 builtin, 1 user, 2 project, 3 session

    def __post_init__(self) -> None:
        if self.action not in ("allow", "ask", "deny"):
            raise ValueError(f"invalid action: {self.action!r}")


def expand(pattern: str) -> str:
    """Expand leading ``~`` or ``$HOME`` in a config pattern."""
    home = os.path.expanduser("~")
    if pattern == "~":
        return home
    if pattern.startswith("~/"):
        return home + pattern[1:]
    if pattern == "$HOME":
        return home
    if pattern.startswith("$HOME/"):
        return home + pattern[5:]
    return pattern


#: Claude Code's tool names (lower case) -> the tools rules name here (the opencode vocabulary: write and edit are
#: both ``edit``).
_CLAUDE_TOOLS = {
    "bash": "bash",
    "read": "read",
    "grep": "read",  # the engine decides every read-only file tool as `read`
    "glob": "read",
    "edit": "edit",
    "write": "edit",
    "multiedit": "edit",
    "notebookedit": "edit",
    "webfetch": "web_fetch",
    "websearch": "web_search",
}
#: Tools whose rules match absolute paths.
_PATH_TOOLS = frozenset({"read", "edit"})
#: The tools whose rules the engine matches against an argument: the command (bash), the path (read, edit), the host
#: (web_fetch, web_browse). engine.decide matches every other tool (MCP tools included) with the pattern ``*`` only.
ARGUMENT_TOOLS = frozenset({"bash", "read", "edit", "web_fetch", "web_browse"})
#: What mcpclient.qualified_name replaces with ``_`` in a server name.
_MCP_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")
_SPECIFIER = re.compile(r"^\s*([A-Za-z_][\w.*-]*)\s*(?:\((.*)\))?\s*$", re.DOTALL)
#: Claude Code's rule lists in a ``permissions:`` mapping.
RULE_LISTS = ("allow", "ask", "deny")


def parse_specifier(spec: str) -> tuple[str, str] | None:
    """Claude Code's ``Tool(argument)`` as ``(tool, pattern)``: ``Bash(git push:*)`` is ``bash`` with ``git push *``
    (the ``:*`` suffix is a prefix match), ``Bash(npm run test)`` that exact command, ``Bash`` or ``Bash(*)`` every
    command, ``Read(~/.zshrc)`` / ``Edit(src/**)`` the path pattern, ``WebFetch(domain:example.com)`` that host,
    ``mcp__server__tool`` that tool and ``mcp__server`` all of the server's. A tool this does not know (``Task``,
    ``TodoWrite``) keeps its own lower-cased name: a rule for a tool that does not exist here is harmless, and the
    same rule would otherwise be a deny of everything. None when it is not a specifier at all."""
    m = _SPECIFIER.match(spec)
    if not m:
        return None
    name, arg = m.group(1), (m.group(2) or "").strip()
    if m.group(2) is not None and not arg:
        return None  # `Bash()` names nothing: not "every command"
    if name.startswith("mcp__"):
        tool = name if name.count("__") > 1 else name + "__*"
    else:
        tool = _CLAUDE_TOOLS.get(name.lower(), name.lower())
    if tool == "bash" and arg.endswith(":*"):
        prefix = arg[:-2].rstrip()
        arg = prefix + " *" if prefix else "*"
    elif tool == "web_fetch" and arg.lower().startswith("domain:"):
        arg = arg[len("domain:") :].strip()
    return tool, arg or "*"


def _anchored(tool: str, pattern: str, action: str) -> str | None:
    """A path rule as the engine matches it, against absolute paths, read as Claude Code reads it: ``//path`` is the
    absolute ``/path``, ``~/x`` and ``$HOME/x`` are the home, and anything else (``src/**``, ``.env``, ``./x``, and
    ``/src/**``, which is relative to the settings file there) is relative to a project. A project cannot be pinned
    here, so an ask or deny matches such a pattern in any directory (stricter, never looser) and an allow is refused
    (None): it would open the same name everywhere."""
    if tool not in _PATH_TOOLS or pattern.startswith(("~", "$")):
        return pattern
    if pattern.startswith("//"):
        return pattern[1:]
    if pattern in ("*", "**"):
        return "*"  # the whole tool (`Read`, `Edit(*)`): an allow of it is meant
    if action == "allow":
        return None  # also a pattern that starts with `*` (`**/*.py`): it would open that name in every directory
    return pattern if pattern.startswith("*") else "*/" + pattern.lstrip("/").removeprefix("./")


def mcp_safe(name: str) -> str:
    """A server or tool name as mcpclient.qualified_name writes it into ``mcp__<server>__<tool>``."""
    return _MCP_UNSAFE.sub("_", name)


def mcp_as_qualified(tool: str) -> str:
    """A rule's ``mcp__...`` tool name with what :func:`mcp_safe` replaces replaced, the wildcards ``*`` and ``?``
    kept: ``mcp__git.hub__x`` is the tool ``mcp__git_hub__x`` of the server ``git.hub``. Any other name is unchanged.
    Case is kept, as qualified_name keeps it."""
    if not tool.startswith("mcp__"):
        return tool
    return re.sub(r"[^*?]+", lambda m: mcp_safe(m.group()), tool)


def mcp_servers_collide(a: str, b: str) -> bool:
    """Two MCP server names whose tools can get the same qualified name (mcpclient.qualified_name turns every
    character but letters, digits, ``_`` and ``-`` into ``_``): ``mcp__<a>__x`` is ``mcp__<b>__y`` for some tools.
    That is two names that read the same once sanitised (``git.hub``, ``git_hub``), and a name in front of the other's
    ``__`` (``eng``, ``eng__slack``: its tool ``slack__x``) or of its trailing ``_`` (``git_hub``, ``git_hub_``: its
    tool ``_x``). One name never collides with itself (it is one server)."""
    x, y = _MCP_UNSAFE.sub("_", a) + "__", _MCP_UNSAFE.sub("_", b) + "__"
    return a != b and (x.startswith(y) or y.startswith(x))


def _mcp_readings(tool: str, action: str, servers: frozenset[str], others: frozenset[str] = frozenset()) -> list[str]:
    """The tools a ``mcp__a__b`` rule names. Tool names are ``mcp__<server>__<tool>`` and a server name may hold
    ``__`` itself, so ``mcp__engineering__slack`` is the tool ``slack`` of the server ``engineering`` or the whole
    server ``engineering__slack`` (Claude Code's ``mcp__server``). ``servers`` are the server names configured in the
    same file (``mcp.servers``, as written): an allow means the whole server only when exactly one of them is that
    server (as mcpclient names it) and no server of this file or of ``others`` (every other source of MCP servers)
    collides with it (:func:`mcp_servers_collide`: ``engineering`` with tool ``slack__x``,
    ``engineering__slack__beta``, ``engineering__slack_``); otherwise, and with no server list, it stays the one tool
    it spells, never more than what was written. An ask or deny stops both readings (stricter, never looser)."""
    if not tool.startswith("mcp__") or "*" in tool:
        return [tool]
    if action != "allow":
        return [tool, tool + "__*"]  # `mcp__fs` (a mapping key) is the whole server `fs` as well
    name = tool[len("mcp__") :]
    if "__" not in name:
        return [tool]  # `mcp__fs`: the server `fs` only as Claude Code's list entry spells it (`mcp__fs__*`)
    own = [s for s in servers if _MCP_UNSAFE.sub("_", s) == name]
    if len(own) == 1 and not any(mcp_servers_collide(own[0], s) for s in servers | others):
        return [tool + "__*"]
    return [tool]


def _whole_only(tool: str) -> bool:
    """True for a rule's tool (a name or a wildcard) that names none of :data:`ARGUMENT_TOOLS`: the engine matches
    it with the pattern ``*`` only."""
    return not any(wildcard.match(t, tool) for t in ARGUMENT_TOOLS)


def from_config(
    permissions: dict[str, Any],
    problems: list[str] | None = None,
    *,
    servers: list[str] | None = None,
    others: Iterable[str] = (),
) -> list[Rule]:
    """Parse a ``permissions:`` config mapping into a ruleset.

    ``{bash: "ask"}`` -> rule with pattern ``*``; ``{bash: {"git *": "allow"}}``
    -> one rule per entry, in insertion order (later overrides earlier). Claude Code's lists are read too:
    ``{allow: ["Bash(git push:*)"], deny: ["Read(~/.ssh/**)"]}`` (see :func:`parse_specifier`); a specifier that cannot
    be read is a deny of everything when it sits in ``ask`` or ``deny`` (what it meant to stop is unknown) and dropped
    when it sits in ``allow`` (a dropped allow opens nothing), reported either way.

    An invalid entry raises ``ValueError``. Given ``problems`` it fails closed instead: the entry becomes a ``deny``
    over everything it could have meant (its pattern; the whole tool when the pattern or the tool's value cannot be
    read), one line naming it (never its pattern, which may hold a secret) goes to ``problems``, and the other entries
    are kept (dropping them dropped the user's deny rules, and auto/yolo then allowed what they denied).

    ``servers``: the MCP server names configured in the same file, which tell a whole server from one tool in a list
    entry ``mcp__a__b`` (see :func:`_mcp_readings`). Only the same file's: another file's server list must not change
    what this file's allow means. ``others``: the server names of every other source of MCP servers (the other config
    file, ``.mcp.json``, a project recipe); they never widen an allow, but one that collides keeps it the one tool.
    """
    ruleset: list[Rule] = []
    known, everyone = frozenset(servers or ()), frozenset(others)

    def invalid(tool: str, pattern: str, where: str, why: str) -> None:
        if problems is None:
            raise ValueError(f"permissions.{where}: {why}")
        problems.append(f"permissions.{where}: {why}; enforced as deny")
        # as a valid deny of the entry would be: the whole tool when the engine never sees its argument, and both
        # readings of an MCP name (`mcp__fs: block` stops the server `fs`)
        for name in _mcp_readings(tool, "deny", known):
            ruleset.append(Rule(tool=name, pattern="*" if _whole_only(tool) else pattern, action="deny"))

    for key, value in permissions.items():
        tool = str(key)
        if tool in RULE_LISTS and isinstance(value, list):
            for n, spec in enumerate(value, 1):
                parsed = parse_specifier(spec) if isinstance(spec, str) else None
                if parsed and parsed[1] != "*" and not any(wildcard.match(t, parsed[0]) for t in ARGUMENT_TOOLS):
                    # The engine never sees this tool's argument (`mcp__fs__read_file(/etc/*)`): the rule never
                    # matched, and auto allowed what it denied. An ask or deny stops the whole tool (the strictest
                    # reading); an allow is dropped, never widened to the whole tool.
                    if tool == "allow":
                        why = "an argument rule for a tool that is only matched as a whole (an MCP tool)"
                        if problems is None:
                            raise ValueError(f"permissions.allow entry {n}: {why}")
                        problems.append(f"permissions.allow entry {n}: {why}; ignored")
                        continue
                    if problems is not None:
                        problems.append(
                            f"permissions.{tool} entry {n}: an argument rule for a tool that is only matched as a "
                            "whole (an MCP tool); enforced for the whole tool"
                        )
                    parsed = (parsed[0], "*")
                anchored = _anchored(parsed[0], parsed[1], tool) if parsed else None  # before ~ becomes a path
                if parsed is not None and anchored is not None:
                    for name in _mcp_readings(parsed[0], tool, known, everyone):
                        ruleset.append(Rule(tool=name, pattern=expand(anchored), action=cast(Action, tool)))
                    if (
                        tool != "allow"
                        and parsed[0] in _PATH_TOOLS
                        and not re.search(r"[*?\[]", anchored.rsplit("/", 1)[-1])
                    ):
                        # a name that is a directory (`Read(secrets)`) stops what is inside it too, as in gitignore
                        ruleset.append(
                            Rule(tool=parsed[0], pattern=expand(anchored).rstrip("/") + "/*", action=cast(Action, tool))
                        )
                elif tool == "allow":
                    why = "not a Tool(argument) rule, or a path rule that is not absolute (use //abs, ~/ or $HOME/)"
                    if problems is None:
                        raise ValueError(f"permissions.allow entry {n}: {why}")
                    problems.append(f"permissions.allow entry {n}: {why}; ignored")
                else:
                    invalid("*", "*", f"{tool} entry {n}", "not a Tool(argument) rule")
            continue
        entries = {"*": value} if isinstance(value, str) else value
        if not isinstance(entries, dict):
            invalid(tool, "*", tool, "must be an action or a pattern→action mapping")
            continue
        for n, (pattern, action) in enumerate(entries.items(), 1):
            where = tool if entries is not value else f"{tool} entry {n}"
            if not isinstance(pattern, str):
                invalid(tool, "*", where, "the pattern is not text (quote it)")
            elif action not in ("allow", "ask", "deny"):
                invalid(tool, expand(pattern), where, "the action is not allow, ask or deny")
            else:
                if pattern != "*" and _whole_only(tool):
                    # as in the lists above: the engine never sees this tool's argument (`mcp__fs__read_file:
                    # {/etc/*: deny}`), so the rule never matched and auto allowed what it denied. An ask or deny stops
                    # the whole tool; an allow is dropped, never widened to the whole tool.
                    why = "a pattern for a tool that is only matched as a whole (an MCP tool)"
                    if action == "allow":
                        if problems is None:
                            raise ValueError(f"permissions.{where}: {why}")
                        problems.append(f"permissions.{where}: {why}; ignored")
                        continue
                    if problems is not None:
                        problems.append(f"permissions.{where}: {why}; enforced for the whole tool")
                    pattern = "*"
                # `mcp__fs: deny` is the whole server, as `deny: [mcp__fs]` is; an allow keeps the one name it spells
                # (it matched nothing more before, and must not now)
                for name in _mcp_readings(tool, action, known) if action != "allow" else [tool]:
                    ruleset.append(Rule(tool=name, pattern=expand(pattern), action=action))
    return ruleset


def merge(*rulesets: list[Rule]) -> list[Rule]:
    """Concatenate rulesets (builtin < user < project < session).

    Rules already stamped with their layer skip the rebuild: builtin rules come
    from a cached tuple at layer 0, so a hot-path decide() avoids re-creating
    ~150 Rule objects per call.
    """
    merged: list[Rule] = []
    for layer, ruleset in enumerate(rulesets):
        for r in ruleset:
            merged.append(r if r.layer == layer else replace(r, layer=layer))
    return merged


def evaluate(tool: str, pattern: str, ruleset: list[Rule], *, default: Action = "ask") -> Rule:
    """Pick the winning rule for ``(tool, pattern)``.

    Most specific pattern wins; ties go to the later source (session > project >
    user > builtin), then deny > ask > allow. Falls back to ``{"tool": tool, "pattern": "*", action: default}``.
    User config wins over a project's: a project allow never overrides a matching user (or session) deny, however
    specific it is (a cloned repo's ``git push origin *: allow`` beat the user's ``git push *: deny``).
    Session outranks user by design (pinned by test): the session is the user's live intent for this run,
    while project repos are untrusted third parties.
    """
    best: Rule | None = None
    best_key: tuple[int, ...] = (-1, -1, -1, -1)
    vetoes: list[tuple[tuple[int, ...], Rule]] = []  # user/session denies that a project allow must not override
    for index, rule in enumerate(ruleset):
        # a pattern matches its own text (each character of it matches itself): most rules name the tool exactly
        if rule.tool != tool and not wildcard.match(tool, rule.tool):
            continue
        if rule.tool == "*" and rule.pattern == "*":
            specificity = 0
        elif rule.tool == "*":
            specificity = len(rule.pattern)
        else:
            specificity = 100_000 + len(rule.pattern)
        if not wildcard.match(pattern, rule.pattern):
            continue
        key = (specificity, rule.layer, ACTION_RANK[rule.action], index)
        if rule.action == "deny" and rule.layer in (USER_LAYER, SESSION_LAYER):
            vetoes.append((key, rule))
        if key >= best_key:
            best, best_key = rule, key
    if best is None:
        return Rule(tool=tool, pattern="*", action=default)
    if best.action == "allow" and best.layer == PROJECT_LAYER and vetoes:
        return max(vetoes, key=lambda v: v[0])[1]
    return best
