"""/settings: structured read-only overview (TUI shows it as an overlay)."""

from __future__ import annotations

from typing import Any

from k3code import outputstyle
from k3code.autonomy import autonomy_cfg
from k3code.autonomy.ultra import ultra_cfg
from k3code.commands import CommandDef
from k3code.commands._util import reply, session_cwd
from k3code.gateway.tui_display import _persist
from k3code.memory import project_memory_path, user_memory_path
from k3code.paths import home, project_config_path, user_config_path
from k3code.permissions.engine import PermissionMode
from k3code.reliability import sandbox
from k3code.routing.tiers import active_provider


def build_settings_view(ctx: Any, session_id: str | None) -> dict[str, Any]:
    cfg = ctx.config
    cwd = session_cwd(ctx, session_id)
    live = ctx.sessions.get(session_id) if session_id else None
    chain = []
    for p in cfg.providers:
        spec = p.models.get(cfg.default_model) or p.models.get("default") or next(iter(p.models.values()), "")
        chain.append({"provider": p.name, "models": spec if isinstance(spec, list) else [spec]})
    rules = 0
    mode = cfg.permission_mode
    if live is not None:
        live.perms.cwd = cwd
        live.perms.reload()
        p = live.perms
        rules = len(p.user_rules) + len(p.project_rules) + len(p.session_rules)
        mode = p.mode.value
    style = (live.stored.meta.get("output_style") if live else None) or cfg.output_style
    return {
        "model_key": (live.stored.model if live and live.stored.model else cfg.default_model),
        "model_chain": chain,
        "model_keys": sorted({k for p in cfg.providers for k in p.models} | {cfg.default_model}),
        # what a new session starts on: /tune <key> --global and /provider <name> --save write these
        "default_model": cfg.default_model,
        "default_provider": active_provider(cfg),
        "effort": (live.reasoning_effort if live else None) or "default",
        "permission_mode": mode,
        "permission_modes": [m.value for m in PermissionMode],
        # bubblewrap around auto/yolo bash: K3CODE_SANDBOX, then `sandbox.enabled` in the user config (default on)
        "sandbox_enabled": not sandbox.disabled(),
        "permission_rules": rules,
        # the two size limits a run is given: a dynamic workflow (auto fan-out) and /ultracode; 0 = the built-in default
        # for agents ("auto") and no cap for the fan-out's tokens
        "limits": limits_view(cfg),
        "focus_mode": cfg.display.focus_mode,
        "theme": cfg.display.theme or "default",
        "output_style": style,
        "advisor": (ctx.session_advisor(live) or None) if live and hasattr(ctx, "session_advisor") else None,
        "output_styles": outputstyle.available(cwd),
        "providers": [
            {
                "name": p.name,
                "kind": p.kind,
                "base_url": p.base_url,
                "api_key_env": p.api_key_env,
                "key_set": bool(p.api_key) or p.kind == "claude-cli",  # claude-cli uses the local Claude Code login
            }
            for p in cfg.providers
        ],
        "mcp_servers": sorted(cfg.mcp.servers),
        "paths": {
            "home": str(home()),
            "user_config": str(user_config_path()),
            "project_config": str(project_config_path(cwd)),
            "sessions_db": str(getattr(ctx.store, "path", "")),
            "user_memory": str(user_memory_path()),
            "project_memory": str(project_memory_path(cwd)),
            "cwd": str(cwd),
        },
    }


def _whole(v: Any, default: int) -> int:
    """A configured count as the run reads it: a whole number >= 0 (a float such as 1.0e6 from YAML counts), else the
    built-in default."""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else default


def limits_view(cfg: Any) -> dict[str, int]:
    """The size limits of a dynamic workflow (``autonomy.fanout``) and of /ultracode, as their runs read them."""
    fan = autonomy_cfg(cfg)["fanout"]
    ultra = ultra_cfg(cfg)
    return {
        "workflow_max_agents": _whole(fan["max_agents"], 0),
        "workflow_max_tokens": _whole(fan["max_tokens"], 0),
        "ultracode_max_agents": _whole(ultra["max_agents"], 12),
        "ultracode_max_tokens": _whole(ultra["max_tokens"], 2_000_000),
    }


def _agents_text(n: int) -> str:
    return f"{n} agents max" if n else "agents auto"


def _tokens_text(n: int) -> str:
    return f"{n:,} tokens max" if n else "no token cap"


def _limit_text(lim: dict[str, int], which: str) -> str:
    return f"{_agents_text(lim[which + '_max_agents'])}, {_tokens_text(lim[which + '_max_tokens'])}"


def render_text(v: dict[str, Any]) -> str:
    chain = " → ".join(p["provider"] + ":" + ",".join(p["models"]) for p in v["model_chain"]) or "no providers"
    provs = ", ".join(
        f"{p['name']} [claude-cli] uses the Claude Code login"
        if p["kind"] == "claude-cli"
        else f"{p['name']} [{p['kind']}] takes no key"  # api_key_env "": a keyless endpoint such as Ollama
        if not p["api_key_env"]
        else f"{p['name']} [{p['kind']}] key {'set' if p['key_set'] else 'MISSING'} ({p['api_key_env']})"
        for p in v["providers"]
    )
    lim = v["limits"]
    lines = [
        f"model:        {v['model_key']}  ({chain})",
        f"defaults:     model {v['default_model']}, provider {v['default_provider'] or 'none'} (new sessions)",
        f"effort:       {v['effort']}",
        f"permissions:  {v['permission_mode']}  ({v['permission_rules']} rule(s))",
        f"limits:       workflow {_limit_text(lim, 'workflow')}; ultracode {_limit_text(lim, 'ultracode')}",
        f"focus mode:   {'on' if v['focus_mode'] else 'off'}",
        f"theme:        {v['theme']}",
        f"output style: {v['output_style']}",
        "providers:    " + (provs or "none"),
        "paths:",
        *(f"  {k}: {p}" for k, p in v["paths"].items()),
        "hint: re-run any setup step with `k3code setup --step <name>` (providers, tiers, permissions, theme, ...)",
    ]
    return "\n".join(lines)


class SettingsCommand(CommandDef):
    def __init__(self) -> None:
        super().__init__(name="settings", help="Show model chain, effort, permissions, style, providers and paths")

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        view = build_settings_view(ctx, session_id)
        return reply(render_text(view), type="settings", settings=view)


class FocusCommand(CommandDef):
    """Gateway twin of the TUI's /focus: shows in /help and toggles ``display.focus`` (``config.set``)."""

    def __init__(self) -> None:
        super().__init__(name="focus", help="Toggle focus mode: only prompts, errors, final answers [on|off|status]")

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        mode = arg.strip().lower()
        cur = bool(ctx.config.display.focus_mode)
        if mode in ("", "toggle"):
            nxt = not cur
        elif mode in ("on", "off"):
            nxt = mode == "on"
        elif mode in ("status", "show", "?"):
            return reply(f"focus view {'on' if cur else 'off'}", focus=cur)
        else:
            return reply("usage: /focus [on|off|status]")
        ctx.config.display.focus_mode = nxt
        _persist("display.focus_mode", nxt)  # the preference survives a restart; a failed write keeps the live change
        return reply(f"focus view {'enabled' if nxt else 'disabled'}", focus=nxt)
