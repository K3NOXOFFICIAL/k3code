"""Render k3code agent types as OpenCode (v2) agent files (``.opencode/agents/*.md``). Pure functions: no I/O here.

The file name, the name rule, the ownership marker and the YAML escaping are the Claude Code target's. Only V2 fields
are written: a file with ``permissions`` is read as V2, and V1 fields (``tools``, ``permission``) would be ignored.
"""

from __future__ import annotations

import re

from k3code.subagents.export_claude import _NAME_RE, MARKER, yaml_scalar
from k3code.subagents.types import VALID_TIERS, AgentType

#: k3code tool name -> OpenCode permission action; a tool not listed has no equivalent and is dropped
TOOL_MAP = {
    "read": "read",
    "grep": "grep",
    "glob": "glob",
    "write": "edit",
    "edit": "edit",
    "bash": "shell",
    "skill": "skill",
    "task": "subagent",
}
#: ``provider/model``, optionally ``#variant``
_MODEL_RE = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._:-]+(#[A-Za-z0-9._-]+)?")


def map_tools(tools: list[str]) -> tuple[list[str], list[str]]:
    """(OpenCode actions, k3code tools without an equivalent), each in order and without repeats."""
    mapped: list[str] = []
    dropped: list[str] = []
    for tool in tools:
        target, into = (TOOL_MAP[tool], mapped) if tool in TOOL_MAP else (tool, dropped)
        if target not in into:
            into.append(target)
    return mapped, dropped


def skip_reason(atype: AgentType) -> str | None:
    """Why ``atype`` must not be exported, or None. Unsafe names and all-unmapped tools are refused."""
    if not _NAME_RE.fullmatch(atype.name):
        return f"name {atype.name!r} is not [a-z0-9-]"
    if atype.tools and not map_tools(atype.tools)[0]:
        return "no tool maps to OpenCode"
    return None


def parse_models(specs: tuple[str, ...] | list[str]) -> dict[str, str]:
    """``TIER=PROVIDER/MODEL[#VARIANT]`` options -> {tier: model}. ValueError names the bad one."""
    models: dict[str, str] = {}
    for spec in specs:
        tier, eq, model = spec.partition("=")
        if not eq or tier not in VALID_TIERS:
            raise ValueError(f"--model {spec!r}: expected TIER=PROVIDER/MODEL, TIER one of {', '.join(VALID_TIERS)}")
        if not _MODEL_RE.fullmatch(model):
            raise ValueError(f"--model {spec!r}: model must be PROVIDER/MODEL, optionally #VARIANT")
        if tier in models:
            raise ValueError(f"--model: tier {tier!r} given twice")
        models[tier] = model
    return models


def permissions(atype: AgentType) -> list[tuple[str, str]]:
    """(action, effect) rules in order. Deny-all first: the last matching rule wins, so each allow overrides it."""
    return [("*", "deny")] + [(action, "allow") for action in map_tools(atype.tools)[0]]


def render_agent(atype: AgentType, models: dict[str, str] | None = None) -> str:
    """The OpenCode agent file for ``atype``. No ``model`` line inherits the parent session's model."""
    lines = ["---", f"description: {yaml_scalar(atype.description)}", "mode: subagent"]
    if atype.tier in (models or {}):
        lines.append(f"model: {yaml_scalar(models[atype.tier])}")
    lines.append("permissions:")
    for action, effect in permissions(atype):
        lines += [f"  - action: {yaml_scalar(action) if action == '*' else action}", '    resource: "*"']
        lines.append(f"    effect: {effect}")
    lines += ["---", MARKER, "", atype.prompt.strip()]
    return "\n".join(lines) + "\n"
