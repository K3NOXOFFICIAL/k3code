"""/tune: model, reasoning effort and ultracode mode in one command.

One logic behind four entry points: ``/tune`` itself, ``/model <key>`` and ``/effort <level>`` (which delegate here),
the ``tune.get`` / ``tune.set`` RPCs the TUI's tune popup uses, and ``config.set model`` (the old picker's string).
A request is validated as a whole first and applied all-or-nothing; model and effort take effect from the next turn,
the ultracode mode from the next prompt.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from k3code import chain_config
from k3code.commands import CommandDef
from k3code.commands._util import not_active
from k3code.context_budget import context_window, window_override
from k3code.providers.effort import LEVELS as EFFORT_LEVELS
from k3code.providers.effort import takes_effort
from k3code.routing.tiers import Tier, active_provider, tier_model_specs
from k3code.wakewords import WAKE_WORDS

#: ``LiveSession.ultra_mode`` values: ``ultracode`` runs the ultracode pipeline on typed prompts.
ULTRA_MODES = ("off", "ultracode")
#: ``session``: this session only; ``default``: also the default model of new sessions (written to the user config).
SCOPES = ("session", "default")
EFFORT_WORDS = (*EFFORT_LEVELS, "default")  # ``default`` = send no effort
#: What the old model picker and the Hermes scale call levels this core has no use for; accepted after ``effort`` only.
LEGACY_EFFORT = {"minimal": "low", "ultra": "max", "none": "default"}
_ON = frozenset({"on", "true", "yes", "1"})
_OFF = frozenset({"off", "false", "no", "0"})

USAGE = "/tune [model <key> | <key>] [effort <level> | <level>] [ultracode [on|off]] [--provider <name>] [--global]"
_USAGE_NOTE = f"levels: {', '.join(EFFORT_WORDS)}; --global also makes the model the default for new sessions"


class TuneError(ValueError):
    """A request is invalid; the message is shown to the user and nothing was applied."""


@dataclass(frozen=True)
class TuneRequest:
    """What to change. ``None`` leaves a field alone; ``effort`` is a level or ``default`` (send no effort)."""

    model: str | None = None
    effort: str | None = None
    ultra_mode: str | None = None
    provider: str | None = None  #: a provider block name: the session's turns try it first (what /provider sets)
    scope: str = "session"
    reason: str = ""  # free text after ``/model <key>``, kept with the model_switch record
    alias: tuple[str, str] | None = None  #: (real model id, display name); "" as the name removes the alias
    #: (real model id, tokens) of this session, or with scope ``default`` also of new ones; 0 removes the override
    context_window: tuple[str, int] | None = None

    @property
    def empty(self) -> bool:
        return (
            self.model is None
            and self.effort is None
            and self.ultra_mode is None
            and self.provider is None
            and self.alias is None
            and self.context_window is None
        )


@dataclass
class TuneOutcome:
    changed: list[str]  #: fields whose value differs now: model, default_model, effort, ultra_mode
    lines: list[str]  #: the reply, one line per requested field


def known_model_keys(config: Any) -> set[str]:
    return {m for p in config.providers for m in p.models} | {config.default_model}


def unknown_model_message(config: Any, key: str) -> str:
    return f"Unknown model key: {key} (known: {', '.join(sorted(known_model_keys(config)))})"


def provider_name(config: Any, value: str) -> str:
    """The configured provider block called ``value`` (names are unique regardless of case, so the match is
    case-insensitive, as in /provider). Raises :class:`TuneError` for a name no block has."""
    names = [p.name for p in config.providers]
    name = next((n for n in names if n.lower() == value.lower()), None)
    if name is None:
        raise TuneError(f"Unknown provider: {value} (valid: {', '.join(names) or 'none configured'})")
    return name


def _spec_ids(spec: str | list[str]) -> list[str]:
    return [spec] if isinstance(spec, str) else list(spec)


def model_ids(config: Any) -> set[str]:
    """Every real model id a provider block names (models and tiers): what an alias may be given to."""
    return {
        m
        for p in config.providers
        for specs in (p.models, getattr(p, "tiers", {}) or {})
        for spec in specs.values()
        for m in _spec_ids(spec)
        if m
    }


def alias_for(config: Any, model_id: str, provider: str = "") -> str:
    """The display name of ``model_id``: ``model_aliases`` first, then the ``aliases`` of ``provider`` (else of any
    block); '' when it has none. Display only: requests always send the real id."""
    if name := (getattr(config, "model_aliases", None) or {}).get(model_id):
        return str(name)
    blocks = sorted(config.providers, key=lambda p: p.name != provider)
    return next((str(p.aliases[model_id]) for p in blocks if (getattr(p, "aliases", None) or {}).get(model_id)), "")


def model_label(config: Any, model_id: str, provider: str = "") -> str:
    """What a model is shown as: its alias, else the real id."""
    return alias_for(config, model_id, provider) or model_id


def _check_alias(config: Any, model_id: str, name: str) -> None:
    ids = model_ids(config)
    if model_id not in ids:
        raise TuneError(f"Unknown model id: {model_id}")
    if not name:
        return
    taken = {m: alias_for(config, m) for m in ids if m != model_id}
    if name in taken or name in taken.values():
        raise TuneError(f"Alias {name} collides with another model id or alias")


def _check_context_window(config: Any, model_id: str, tokens: int) -> None:
    if model_id not in model_ids(config):
        raise TuneError(f"Unknown model id: {model_id}")
    if tokens < 0:
        raise TuneError(f"context_window tokens must be 0 (reset) or more, not {tokens}")


def normalize_effort(value: str, *, legacy: bool = False) -> str:
    """``value`` as one of :data:`EFFORT_WORDS`; ``legacy`` also takes minimal / ultra / none."""
    v = value.strip().lower()
    if legacy:
        v = LEGACY_EFFORT.get(v, v)
    if v not in EFFORT_WORDS:
        raise TuneError(f"Unknown effort: {value}")
    return v


def _once(current: str | None, value: str, what: str) -> str:
    if current is not None and current != value:
        raise TuneError(f"{what} given twice ({current}, {value})")
    return value


def parse_tune(config: Any, arg: str) -> TuneRequest:
    """The ``/tune`` grammar: tokens in any order, nothing applied here. Raises :class:`TuneError`."""
    known = known_model_keys(config)
    tokens = arg.split()
    model = effort = ultra = scope = provider = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        i += 1
        if low in ("--global", "--session"):
            new = "default" if low == "--global" else "session"
            if scope not in (None, new):
                raise TuneError("--global and --session cannot be combined")
            scope = new
        elif low == "--tui-session":
            continue  # what the old picker added; every /tune is for the session it is typed in
        elif low in ("model", "effort", "--reasoning", "--provider"):
            if i >= len(tokens):
                raise TuneError(f"{tok} needs a value")
            value = tokens[i]
            i += 1
            if low == "model":
                if value not in known:
                    raise TuneError(unknown_model_message(config, value))
                model = _once(model, value, "model")
            elif low == "--provider":
                provider = _once(provider, provider_name(config, value), "provider")
            else:
                effort = _once(effort, normalize_effort(value, legacy=True), "effort")
        elif low == "ultracode":
            word = "on"
            if i < len(tokens) and tokens[i].lower() in _ON | _OFF:
                word = tokens[i].lower()
                i += 1
            ultra = _once(ultra, "ultracode" if word in _ON else "off", "ultracode")
        elif tok in known:  # a model key wins over an effort word
            model = _once(model, tok, "model")
        elif low in EFFORT_WORDS:
            effort = _once(effort, low, "effort")
        else:
            raise TuneError(f"Unknown token: {tok}")
    if scope == "default" and model is None:
        raise TuneError("--global needs a model: it makes the model the default for new sessions")
    return TuneRequest(model=model, effort=effort, ultra_mode=ultra, provider=provider, scope=scope or "session")


def request_from_params(params: dict[str, Any]) -> TuneRequest:
    """The ``tune.set`` params as a request (types checked; values are validated by :func:`apply_tune`)."""
    values: dict[str, str | None] = {}
    alias = params.get("alias")
    if alias is not None:
        if (
            not isinstance(alias, dict)
            or not isinstance(alias.get("model_id"), str)
            or not isinstance(alias.get("name"), str)
        ):
            raise TuneError("alias needs {model_id: str, name: str}")
        alias = (alias["model_id"], alias["name"].strip())
    window = params.get("context_window")
    if window is not None:
        tokens = window.get("tokens") if isinstance(window, dict) else None
        if not isinstance(window, dict) or not isinstance(window.get("model_id"), str) or type(tokens) is not int:
            raise TuneError("context_window needs {model_id: str, tokens: int}")
        window = (window["model_id"], tokens)
    for field in ("model", "effort", "ultra_mode", "provider", "scope"):
        value = params.get(field)
        if value is not None and not isinstance(value, str):
            raise TuneError(f"{field} must be a string")
        values[field] = value or None  # null and "" both mean: leave it alone
    scope = values["scope"] or "session"
    if scope not in SCOPES:
        raise TuneError(f"unknown scope: {scope} (one of {', '.join(SCOPES)})")
    return TuneRequest(
        model=values["model"],
        effort=values["effort"],
        ultra_mode=values["ultra_mode"],
        provider=values["provider"],
        scope=scope,
        alias=alias,
        context_window=window,
    )


def current_model(config: Any, live: Any) -> str:
    return (live.stored.model if live is not None else "") or config.default_model


def _chain_for(config: Any, key: str, provider: str = "", tier: Tier = Tier.MAIN) -> list[tuple[Any, str]]:
    """(provider, model id) pairs a turn on ``key`` sends to, in chain order.

    Exactly the specs the routers are built from (``TierRouters``, ``GatewayServer._active_model``): every provider
    contributes one, and one that does not define ``key`` falls back to its ``default`` model, so the first pair is the
    model the turn goes to first even when only a later provider defines the key. ``provider`` (the session's /provider
    pick, else ``default_provider``) moves that block to the front, as the routers do.
    """
    specs = tier_model_specs(config, tier, key=key)  # one per provider; non-main tiers ignore ``key``
    first = active_provider(config, provider)
    blocks = sorted(zip(config.providers, specs, strict=True), key=lambda ps: ps[0].name != first)
    return [(p, model) for p, spec in blocks for model in ([spec] if isinstance(spec, str) else spec) if model]


def _label(config: Any, key: str, provider: str = "") -> str:
    """The first model id ``key`` routes to (on the ``provider`` block when one is pinned), '' when none."""
    pairs = _chain_for(config, key, provider)
    return pairs[0][1] if pairs else ""


def _pinned(live: Any) -> str:
    return live.stored.provider if live is not None else ""


def model_text(config: Any, key: str, provider: str = "") -> str:
    """A model key as shown to the user: the label (alias or real id) first, the real id and the key secondary."""
    model_id = _label(config, key, provider)
    if not model_id:
        return key
    alias = alias_for(config, model_id, active_provider(config, provider))
    if alias:
        return f"{alias} ({model_id}, key {key})"
    return model_id if model_id == key else f"{model_id} (key {key})"


def state_line(config: Any, live: Any) -> str:
    model = model_text(config, current_model(config, live), _pinned(live))
    if live is None:
        return f"Model: {model} · Effort and ultracode need an active session"
    effort = live.reasoning_effort or "default"
    return f"Model: {model} · Effort: {effort} · Ultracode: {'on' if live.ultra_mode == 'ultracode' else 'off'}"


def _with_window(windows: dict[str, int] | None, model_id: str, tokens: int) -> dict[str, int]:
    rest = {k: v for k, v in (windows or {}).items() if k != model_id}
    return {**rest, model_id: tokens} if tokens else rest


def _view(ctx: Any, live: Any) -> Any:
    """The config as the session sees it: with its own context windows."""
    return ctx.config_for(live) if live is not None else ctx.config


def apply_tune(ctx: Any, live: Any, req: TuneRequest) -> TuneOutcome:
    """Validate ``req``, then apply it to ``live`` (None: no session) and the config. Raises :class:`TuneError`
    before anything changed; a default model that cannot be saved applies nothing either."""
    config = ctx.config
    if req.model is not None and req.model not in known_model_keys(config):
        raise TuneError(unknown_model_message(config, req.model))
    if req.effort is not None and req.effort not in EFFORT_WORDS:
        raise TuneError(f"Unknown effort: {req.effort}")
    if req.ultra_mode is not None and req.ultra_mode not in ULTRA_MODES:
        raise TuneError(f"Unknown ultracode mode: {req.ultra_mode} (one of {', '.join(ULTRA_MODES)})")
    if req.scope not in SCOPES:
        raise TuneError(f"unknown scope: {req.scope} (one of {', '.join(SCOPES)})")
    if (req.effort is not None or req.ultra_mode is not None) and live is None:
        raise TuneError("No active session.")
    provider = provider_name(config, req.provider) if req.provider is not None else None
    if req.alias is not None:
        _check_alias(config, *req.alias)
    if req.context_window is not None:
        _check_context_window(config, *req.context_window)

    saved = ""
    wrote = False
    saved_provider = ""
    if req.model is not None and req.scope == "default":
        try:
            wrote, backup = chain_config.set_default_model(req.model)
        except chain_config.ChainEditError as e:
            raise TuneError(f"Could not save the default model: {e}") from e
        where = str(chain_config.config_path())
        saved = f" (saved to {where}" + (f", backup: {backup})" if backup else ")")
    if provider is not None and req.scope == "default":
        # `/tune --provider x --global` persists the provider pin for new sessions (#365); without --global it
        # stays a session (or daemon) default like /provider.
        try:
            wrote_p, backup_p = chain_config.set_default_provider(provider)
        except chain_config.ChainEditError as e:
            raise TuneError(f"Could not save the default provider: {e}") from e
        if wrote_p:
            where = str(chain_config.config_path())
            saved_provider = f" (saved to {where}" + (f", backup: {backup_p})" if backup_p else ")")

    changed: list[str] = []
    lines: list[str] = []
    session_changed = False
    if req.alias is not None:  # saved first: a write that fails raises before anything else changed
        model_id, name = req.alias
        try:
            wrote_a, _ = chain_config.set_model_alias(model_id, name)
        except chain_config.ChainEditError as e:
            raise TuneError(f"Could not save the alias: {e}") from e
        aliases = {k: v for k, v in (config.model_aliases or {}).items() if k != model_id}
        config.model_aliases = {**aliases, model_id: name} if name else aliases
        if wrote_a:
            changed.append("alias")
        lines.append(f"{model_id} shown as: {name}" if name else f"Alias of {model_id} removed")
    if req.context_window is not None:  # saved before the session changes, like the alias
        model_id, tokens = req.context_window
        if live is None or req.scope == "default":
            try:
                wrote_w, _ = chain_config.set_context_window(model_id, tokens)
            except chain_config.ChainEditError as e:
                raise TuneError(f"Could not save the context window: {e}") from e
            config.context_windows = _with_window(config.context_windows, model_id, tokens)
            if wrote_w:
                changed.append("context_window")
        if live is not None:
            old_windows = live.stored.meta.get("context_windows") or {}
            windows = {**old_windows, model_id: tokens}  # 0 also hides a window the session started with
            live.stored.meta["context_windows"] = windows
            session_changed = True
            if windows != old_windows and "context_window" not in changed:
                changed.append("context_window")
        lines.append(
            f"{model_id} context window: {tokens} tokens"
            if tokens
            else f"Context window of {model_id} reset to {context_window(_view(ctx, live), model_id)} tokens"
        )
    if req.model is not None:
        key = req.model
        old = current_model(config, live)
        if hasattr(ctx, "learning") and key != old:
            kind = getattr(live, "current_kind", "") if live is not None else ""
            ctx.learning.record(
                "model_switch",
                live,
                subject=f"{old} -> {key}",
                choice=key,
                detail={"from": old, "to": key, "reason": req.reason.strip(), "task_kind": kind or ""},
            )
        if live is not None and key != old:
            changed.append("model")
        if (live is None or req.scope == "default") and (config.default_model != key or wrote):
            changed.append("default_model")
        if live is None or req.scope == "default":
            config.default_model = key
        if live is not None:
            live.stored.model = key
            session_changed = True
        lines.append(f"Model key set to: {key}")
        if req.scope == "default":
            lines.append(f"Default model for new sessions: {key}{saved}")
    if provider is not None:
        # Like /provider: the session's turns try that block first from the next turn on; with --global the pin is
        # also saved as default_provider for new sessions (#365), otherwise it stays a session (or daemon) default.
        if live is not None:
            if live.stored.provider != provider:
                changed.append("provider")
            live.stored.provider = provider
            session_changed = True
        if req.scope == "default":
            if config.default_provider != provider or saved_provider:
                changed.append("default_provider")
            config.default_provider = provider
            lines.append(f"Provider set to: {provider}{saved_provider}")
        else:
            if live is None:
                if config.default_provider != provider:
                    changed.append("default_provider")
                config.default_provider = provider
            lines.append(f"Provider set to: {provider}")
    if req.effort is not None:
        # Sent from the next turn on: as output_config.effort to Claude models that take it, and as
        # reasoning_effort to OpenAI reasoning models. Other models ignore it.
        value = None if req.effort == "default" else req.effort
        if live.reasoning_effort != value:
            changed.append("effort")
        live.reasoning_effort = value
        if value is None:
            live.stored.meta.pop("reasoning_effort", None)
        else:
            live.stored.meta["reasoning_effort"] = value
        session_changed = True
        lines.append(f"Reasoning effort set to: {req.effort}")
    if req.ultra_mode is not None:
        if live.ultra_mode != req.ultra_mode:
            changed.append("ultra_mode")
        live.ultra_mode = req.ultra_mode
        if req.ultra_mode == "off":
            live.stored.meta.pop("ultra_mode", None)
        else:
            live.stored.meta["ultra_mode"] = req.ultra_mode
        session_changed = True
        lines.append(f"Ultracode mode set to: {'on' if req.ultra_mode == 'ultracode' else 'off'}")
    if session_changed:
        ctx.store.save(live.stored)
    if live is not None and changed:
        live.emit("session.info", live.live_info())
    return TuneOutcome(changed=changed, lines=lines)


def _takes(takes: list[bool | None]) -> bool | None:
    """Whether the effort level matters for a key: True when any model on its chain takes one, False when none does."""
    if any(t is True for t in takes):
        return True
    return False if takes and all(t is False for t in takes) else None


def _model_rows(config: Any, current: str, provider: str = "") -> list[dict[str, Any]]:
    keys = [config.default_model]
    for p in config.providers:
        keys.extend(k for k in p.models if k not in keys)
    if current not in keys:
        keys.append(current)
    rows = []
    for key in keys:
        pairs = _chain_for(config, key, provider)
        takes = [takes_effort(model, p.kind) for p, model in pairs]
        model_id = pairs[0][1] if pairs else key
        alias = alias_for(config, model_id, pairs[0][0].name if pairs else "")
        rows.append(
            {
                "key": key,
                "id": model_id,
                "alias": alias,
                "label": alias or model_id,
                "context_window": {
                    "value": context_window(config, model_id),
                    "custom": window_override(config, model_id) is not None,
                },
                "providers": list(dict.fromkeys(p.name for p, _ in pairs)),
                # the blocks that name this key themselves; the others reach it only through their ``default``, so
                # the popup lists a block's own keys instead of the same model once per tier
                "defined_by": [p.name for p in config.providers if key in p.models],
                "resolved": list(dict.fromkeys(model for _, model in pairs)),
                "description": next((p.descriptions[key] for p in config.providers if p.descriptions.get(key)), ""),
                "current": key == current,
                "default": key == config.default_model,
                "effort": _takes(takes),
            }
        )
    return rows


def _provider_rows(config: Any, active: str) -> list[dict[str, Any]]:
    rows = []
    for p in config.providers:
        keyed = p.kind != "claude-cli" and bool(p.api_key_env)  # claude-cli and keyless endpoints take no key
        row: dict[str, Any] = {
            "name": p.name,
            "current": p.name == active,
            "authenticated": bool(p.api_key) if keyed else True,
            "models": len(p.models),
        }
        if keyed:
            row["key_env"] = p.api_key_env  # the variable's name only, never its value
            if not p.api_key:
                row["warning"] = f"paste {p.api_key_env} to activate"
        rows.append(row)
    return rows


def snapshot(ctx: Any, live: Any) -> dict[str, Any]:
    """The ``tune.get`` result: everything the tune popup shows."""
    config = ctx.config
    wake = getattr(config, "wake_words", None) or {}
    return {
        "model": current_model(config, live),
        "default_model": config.default_model,
        "has_session": live is not None,
        "models": _model_rows(_view(ctx, live), current_model(config, live), _pinned(live)),
        "providers": _provider_rows(config, active_provider(config, _pinned(live))),
        "provider": active_provider(config, _pinned(live)),
        "efforts": list(EFFORT_LEVELS),
        "effort": live.reasoning_effort if live is not None else None,
        "ultra_modes": list(ULTRA_MODES),
        "ultra_mode": live.ultra_mode if live is not None else "off",
        "wake_words": [w for w in WAKE_WORDS if wake.get(w) is not False],
        "wake_words_enabled": wake.get("enabled") is not False,
    }


class TuneCommand(CommandDef):
    def __init__(self) -> None:
        super().__init__(
            name="tune",
            help="Set model, effort and ultracode together: /tune [model] [effort] [ultracode [on|off]] [--global]",
        )

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        live = ctx.sessions.get(session_id) if session_id else None
        if arg.strip() and (stale := not_active(ctx, session_id)):
            return stale
        try:
            req = parse_tune(ctx.config, arg)
        except TuneError as e:
            return {"type": "message", "message": f"{e}. Usage: {USAGE} ({_USAGE_NOTE})"}
        if req.empty:  # the TUI opens its popup for a bare /tune; any other client gets the state
            return {"type": "message", "message": state_line(ctx.config, live)}
        try:
            outcome = apply_tune(ctx, live, req)
        except TuneError as e:
            return {"type": "message", "message": str(e)}
        return {"type": "message", "message": "\n".join(outcome.lines)}
