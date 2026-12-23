"""Drive an ACP agent from ``acp.agents`` (user config only): the ``agent_run`` tool and ``k3code acp-run``.

The agent runs in the unattended sandbox (network on) with :func:`sandbox.child_env`, so no provider key reaches it;
its ``secrets`` refs are resolved at spawn time. Each permission request it makes is mapped to the k3code tool call it
amounts to and decided by the caller's :class:`PermissionState`: deny rejects, allow allows once, ask goes to the
caller's approval callback (unattended: reject). An unknown kind or a request without input always asks.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from k3code.acp_client import AcpClient, Permission, TurnResult
from k3code.bwsecret import cached_values, describe, resolve_secret
from k3code.permissions.engine import Decision
from k3code.providers.types import ToolSpec
from k3code.redact import redact
from k3code.reliability import sandbox

logger = logging.getLogger(__name__)

#: ``approve(tool, args, decision)``: truthy allows (an ApprovalResult, as the parent's approval callback returns)
Approve = Callable[[str, dict[str, Any], Any], Awaitable[Any]]
#: the tool name an unmapped request is put to the approval callback under (never decided by a rule)
UNKNOWN_TOOL = "acp_tool"
#: characters of an unmapped request's scrubbed input the approval prompt shows
UNKNOWN_INPUT_CHARS = 2000


def map_request(params: dict[str, Any], *, workdir: Path | None = None) -> tuple[str, dict[str, Any]] | None:
    """The k3code tool call a session/request_permission amounts to, or None (unknown kind or no input: ask).

    ``workdir`` is where the agent runs: a relative path and a command are judged from there, not the parent's cwd.
    """
    call = params.get("toolCall") if isinstance(params, dict) else None
    raw = call.get("rawInput") if isinstance(call, dict) else None
    if not isinstance(raw, dict):
        return None
    kind = call.get("kind")
    command, url = raw.get("command"), raw.get("url")
    path = raw.get("file_path") or raw.get("path")
    if kind == "execute" and isinstance(command, str) and command:
        return "bash", {"command": command, **({"cwd": str(workdir)} if workdir is not None else {})}
    if kind in ("edit", "read") and isinstance(path, str) and path:
        if workdir is not None and not path.startswith("~"):
            path = os.path.join(workdir, path)  # an absolute path stays as it is
        return ("write" if kind == "edit" else "read"), {"file_path": path, "path": path}
    if kind == "fetch" and isinstance(url, str) and url:
        return "web_fetch", {"url": url}
    return None


def _unknown_args(params: dict[str, Any], agent: str) -> dict[str, Any]:
    """What the approval prompt shows for an unmapped request: the kind and the scrubbed input, not only the title
    the agent chose."""
    call = params.get("toolCall") if isinstance(params, dict) else None
    call = call if isinstance(call, dict) else {}
    raw = json.dumps(redact(call.get("rawInput")), ensure_ascii=False, sort_keys=True, default=str)
    if len(raw) > UNKNOWN_INPUT_CHARS:
        raw = raw[:UNKNOWN_INPUT_CHARS] + " ...(truncated)"
    return {"agent": agent, "title": str(call.get("title") or ""), "kind": str(call.get("kind") or ""), "input": raw}


def permission_handler(
    perms: Any, approve: Approve | None, *, headless: bool, agent: str, workdir: Path | None = None
) -> Permission:
    """The AcpClient permission callback for one agent run, deciding with ``perms`` (mode, cwd and rules) what the
    agent asks for in ``workdir`` (see :func:`map_request`)."""

    async def decide(params: dict[str, Any]) -> str:
        mapped = map_request(params, workdir=workdir)
        decision: Decision | None
        if mapped is None:
            tool, args = UNKNOWN_TOOL, _unknown_args(params, agent)
            decision = Decision(action="ask", message="an ACP agent asks for a tool call k3code cannot map")
        else:
            tool, args = mapped
            try:
                decision = perms.decide(tool, args, headless=headless)
            except Exception:  # noqa: BLE001 - a check that raises is a reject (fail closed)
                logger.exception("acp agent %s: permission check of %s failed", agent, tool)
                decision = Decision(action="deny")
        action = decision.action
        if action == "ask":
            ok = False if headless or approve is None else bool(await approve(tool, args, decision))
            answer = "allow" if ok else "reject"
        else:
            answer = "allow" if action == "allow" else "reject"
        logger.info("acp agent %s: %s %s -> %s", agent, tool, action, answer)  # no argument values
        return answer

    return decide


def agent_env(cfg: Any, *, resolve: Callable[[str], Any] = resolve_secret) -> dict[str, str]:
    """The agent's environment: :func:`sandbox.child_env` plus its plain ``env`` and resolved ``secrets``."""
    extra = dict(cfg.env)
    for var, ref in cfg.secrets.items():
        value = resolve(ref)
        if value is None:
            raise ValueError(f"secret for {var} ({describe(ref)}) could not be resolved")
        extra[var] = value[:]  # a plain str: str() of a SecretValue is its mask
    return sandbox.child_env(extra)


def agent_workdir(cfg: Any, cwd: Path) -> Path:
    """Where the agent runs: the ``cwd`` of its entry in the user's config, else ``cwd``."""
    return Path(cfg.cwd).expanduser() if cfg.cwd else cwd


def contained_cwd(requested: str, base: Path, add_dirs: list[str]) -> Path | None:
    """``requested`` (relative to ``base``; no ``~`` expansion) resolved with its links, or None when that lies
    outside ``base`` and ``add_dirs``: a model-chosen directory becomes the sandbox's writable root."""
    where = (base / requested).resolve()
    roots = [base.resolve(), *((base / Path(d).expanduser()).resolve() for d in add_dirs)]
    return where if any(where == r or r in where.parents for r in roots) else None


async def run_agent(
    cfg: Any, prompt: str, *, cwd: Path, permission: Permission, resolve: Callable[[str], Any] = resolve_secret
) -> TurnResult:
    """Start the agent in the sandbox, run one prompt in a new session at ``cwd`` and stop it."""
    workdir = agent_workdir(cfg, cwd)
    prefix = await asyncio.to_thread(sandbox.unattended_prefix, workdir, network=True)
    env = agent_env(cfg, resolve=resolve)
    argv = [*prefix, cfg.command, *cfg.args]
    secrets = [env[var] for var in cfg.secrets] + cached_values()  # kept out of its stderr in an error
    client = AcpClient(permission=permission, turn_timeout=cfg.timeout_s, secrets=secrets)
    try:
        await client.start(argv[0], argv[1:], env=env, cwd=workdir)
        await client.new_session(workdir)
        return await client.prompt(prompt)
    finally:
        await client.close()


def render(result: TurnResult) -> str:
    lines = [result.text.strip() or "(no text)"]
    if result.tools:
        lines.append("Tool calls: " + "; ".join(result.tools))
    lines.append(f"Stop reason: {result.stop_reason}")
    return "\n".join(lines)


def enabled_agents(config: Any) -> dict[str, Any]:
    return {name: a for name, a in config.acp.agents.items() if a.enabled}


def register_agent_tools(reg: Any, server: Any, parent: Any) -> None:
    """Register ``agent_run`` on ``reg`` when at least one ACP agent is configured; side_effect, so each call asks."""
    if getattr(parent, "no_subagents", False):
        return
    agents = enabled_agents(server.config)
    if not agents:
        return

    async def tool_agent_run(arguments: dict[str, Any], *, cwd: Any = None) -> dict[str, Any]:
        name = str(arguments.get("agent") or "")
        prompt = str(arguments.get("prompt") or "").strip()
        cfg = agents.get(name)
        if cfg is None:
            return {"error": f"no such ACP agent: {name!r} (configured: {', '.join(agents)})"}
        if not prompt:
            return {"error": "agent_run needs a prompt"}
        parent_approval = getattr(parent, "_approval_cb", None) or await server._approval_callback_for(parent)

        async def approve(tool: str, args: dict[str, Any], decision: Any) -> Any:
            return await parent_approval(tool, args, decision, perms=parent.perms, subagent=f"ACP agent {name}")

        where = Path(cwd or parent.perms.cwd)
        if arguments.get("cwd"):
            inside = contained_cwd(str(arguments["cwd"]), where, list(getattr(parent.perms, "add_dirs", None) or []))
            if inside is None:
                return {"error": f"agent_run cwd {arguments['cwd']!r} is outside the session's directories"}
            where = inside
        workdir = agent_workdir(cfg, where)
        try:
            result = await run_agent(
                cfg,
                prompt,
                cwd=where,
                permission=permission_handler(parent.perms, approve, headless=False, agent=name, workdir=workdir),
            )
        except Exception as e:  # noqa: BLE001 - AcpError, RpcError, SandboxRefused, an unresolved secret: a result
            return {"error": f"ACP agent {name}: {e}"}
        return {"content": render(result)}

    reg.register(
        ToolSpec(
            name="agent_run",
            description=(
                "Run one prompt on an external ACP agent from the user's config and return its final answer, the "
                f"tool calls it made and its stop reason. Agents: {', '.join(agents)}."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "agent": {"type": "string", "enum": list(agents)},
                    "prompt": {"type": "string", "description": "Everything the agent needs; no other context"},
                    "cwd": {"type": "string", "description": "Working directory (default: the session's)"},
                },
                "required": ["agent", "prompt"],
            },
            side_effect=True,
        ),
        tool_agent_run,
    )
