"""``/model chain``: show the provider/model fallback chain, and edit it in the user config.

Edits go validate → backup → write: the new provider list is validated by building ``Settings`` from it,
the existing ``config.yaml`` is copied to ``config.yaml.bak.<ts>``, then the new file is written.
(YAML comments in the user config are not preserved by the rewrite; the backup keeps them.)
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Any

import yaml

from k3code import confio
from k3code.config import ProviderEntry, Settings
from k3code.daemon import k3_home
from k3code.paths import ensure_private_dir
from k3code.router.cooldown import key_fingerprint


class ChainEditError(Exception):
    """A requested chain edit is invalid (message is shown to the user)."""


def config_path(home: Path | None = None) -> Path:
    return (home or k3_home()) / "config.yaml"


def _models_list(entry: dict[str, Any], key: str = "default") -> list[str]:
    spec = (entry.get("models") or {}).get(key)
    if spec is None:
        return []
    return [spec] if isinstance(spec, str) else list(spec)


def _set_models(entry: dict[str, Any], models: list[str], key: str = "default") -> None:
    entry.setdefault("models", {})[key] = models[0] if len(models) == 1 else models


def _find(providers: list[dict[str, Any]], name: str) -> int:
    for i, p in enumerate(providers):
        if p.get("name") == name:
            return i
    raise ChainEditError(f"unknown provider: {name} (have: {', '.join(p.get('name', '?') for p in providers)})")


def apply_edit(providers: list[dict[str, Any]], op: str, args: list[str]) -> list[dict[str, Any]]:
    """Return an edited copy of the raw provider list for ``add|remove|move``."""
    out = [dict(p, models=dict(p.get("models") or {})) for p in providers]
    if op == "add":
        if len(args) < 2:
            raise ChainEditError("usage: /model chain add <provider> <model> [kind=… base_url=… key_env=…]")
        name, model, *rest = args
        extra = dict(a.split("=", 1) for a in rest if "=" in a)
        try:
            entry = out[_find(out, name)]
        except ChainEditError:
            if not {"kind", "base_url", "key_env"} <= set(extra):
                raise ChainEditError(
                    f"{name} is not in the chain; to add it give kind=openai|anthropic base_url=… key_env=ENV_VAR"
                ) from None
            entry = {
                "name": name,
                "kind": extra["kind"],
                "base_url": extra["base_url"],
                "api_key_env": extra["key_env"],
                "models": {},
            }
            out.append(entry)
        models = _models_list(entry)
        if model not in models:
            models.append(model)
        _set_models(entry, models)
    elif op == "remove":
        if not args:
            raise ChainEditError("usage: /model chain remove <provider> [model]")
        i = _find(out, args[0])
        if len(args) > 1:
            models = [m for m in _models_list(out[i]) if m != args[1]]
            if len(models) == len(_models_list(out[i])):
                raise ChainEditError(f"{args[0]} has no model {args[1]}")
            if models:
                _set_models(out[i], models)
            else:
                del out[i]
        else:
            del out[i]
    elif op == "move":
        if len(args) != 2 or not args[1].isdigit():
            raise ChainEditError("usage: /model chain move <provider> <position>  (1 = first)")
        entry = out.pop(_find(out, args[0]))
        out.insert(max(0, min(int(args[1]) - 1, len(out))), entry)
    else:
        raise ChainEditError(f"unknown chain op: {op} (add|remove|move)")
    return out


def edit_config(op: str, args: list[str], home: Path | None = None) -> str:
    """Validate, back up, then write; returns the backup path ('' when there was no file)."""
    path = config_path(home)
    with confio.locked(path):  # read-modify-write: a second edit waits for the first, then reads its result
        try:
            data: dict[str, Any] = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.is_file() else {}
        except yaml.YAMLError as e:
            raise ChainEditError(f"{path} is not valid YAML ({type(e).__name__})") from None
        providers = data.get("providers") or []
        # A full `add` (kind, base_url, key_env) may start the chain: the first provider of a fresh install, added
        # from the /provider popup. Any other edit needs a chain in this file to edit.
        if not providers and op != "add":
            raise ChainEditError(f"no providers in {path}; the chain is defined elsewhere (project config?)")
        new = apply_edit(providers, op, args)
        if not new:
            raise ChainEditError("that would leave the chain empty")
        # 1. validate (raises pydantic ValidationError → shown as the failure)
        try:
            Settings(providers=[ProviderEntry(**{**p, "api_key": ""}) for p in new])
        except Exception as e:  # noqa: BLE001
            raise ChainEditError(f"invalid chain: {e}") from e
        # 2. backup  3. write (atomic: a crash mid-write keeps the old file)
        backup = ""
        if path.is_file():
            backup = f"{path}.bak.{time.strftime('%Y%m%d-%H%M%S')}"
            shutil.copy2(path, backup)
        data["providers"] = new
        ensure_private_dir(path.parent)  # $K3CODE_HOME: 0700 whatever the umask (issue #163)
        confio.atomic_write_text(path, yaml.safe_dump(data, sort_keys=False))
    return backup


def reload_providers(ctx: Any) -> None:
    """Rebuild the live provider list from the config files after an edit (``/model chain``, ``provider.add``).

    The list is replaced, not edited: the router is rebuilt on the next turn and only the changed blocks get a new
    provider (``_swap_providers``); a turn in flight keeps its own."""
    from k3code.config import default_project_dir, load_config

    reloaded = load_config(project_dir=default_project_dir())  # the project a config reload applies (--config-dir)
    ctx.config.providers = reloaded.providers
    ctx.config.models = reloaded.models  # models.<id>.context_window: provider.edit sets them, the budget reads them
    if hasattr(ctx, "_chain_key"):
        ctx._chain_key = None  # rebuild the router on the next turn


def set_default_model(key: str, home: Path | None = None) -> tuple[bool, str]:
    """Make ``key`` the ``default_model`` of the user config, for new sessions (``/tune --global``).

    Same order as :func:`edit_config`: the resulting config is validated, the existing file is backed up, then the new
    one is written. Returns ``(written, backup)``: ``written`` is False when the file already says so (nothing is
    touched then), ``backup`` is '' when there was no file to back up. The caller has checked that ``key`` is a known
    model key. (YAML comments are not preserved by the rewrite; the backup keeps them.)
    """
    return _set_top_level("default_model", key, home)


def set_default_provider(name: str, home: Path | None = None) -> tuple[bool, str]:
    """Make ``name`` the ``default_provider`` of the user config (``/provider <name> --save``), the same way
    :func:`set_default_model` saves the default model. The caller has checked that ``name`` is a provider block."""
    return _set_top_level("default_provider", name, home)


def set_model_alias(model_id: str, name: str, home: Path | None = None) -> tuple[bool, str]:
    """Show ``model_id`` as ``name`` (``model_aliases`` in the user config); an empty ``name`` removes the alias.
    Saved like :func:`set_default_model` (validate, back up, atomic write). The caller has validated both."""
    path = config_path(home)
    with confio.locked(path):
        try:
            data = confio.read_yaml(path)
        except (confio.ConfigError, yaml.YAMLError, OSError) as e:
            raise ChainEditError(f"cannot read {path}: {e}") from e
        aliases = dict(data.get("model_aliases") or {})
        if aliases.get(model_id, "") == name:
            return False, ""
        if name:
            aliases[model_id] = name
        else:
            aliases.pop(model_id, None)
        if aliases:
            data["model_aliases"] = aliases
        else:
            data.pop("model_aliases", None)
        try:
            confio.validate(data)
            backup = confio.write_yaml(path, data)
        except confio.ConfigError as e:
            raise ChainEditError(f"{path} would be invalid: {e}") from e
        except OSError as e:
            raise ChainEditError(f"cannot write {path}: {e}") from e
        return True, str(backup or "")


def set_context_window(model_id: str, tokens: int, home: Path | None = None) -> tuple[bool, str]:
    """Give ``model_id`` a context window of ``tokens`` (``context_windows`` in the user config); 0 removes it.
    Saved like :func:`set_model_alias` (validate, back up, atomic write). The caller has validated both."""
    path = config_path(home)
    with confio.locked(path):
        try:
            data = confio.read_yaml(path)
        except (confio.ConfigError, yaml.YAMLError, OSError) as e:
            raise ChainEditError(f"cannot read {path}: {e}") from e
        windows = dict(data.get("context_windows") or {})
        if windows.get(model_id, 0) == tokens:
            return False, ""
        if tokens:
            windows[model_id] = tokens
        else:
            windows.pop(model_id, None)
        if windows:
            data["context_windows"] = windows
        else:
            data.pop("context_windows", None)
        try:
            confio.validate(data)
            backup = confio.write_yaml(path, data)
        except confio.ConfigError as e:
            raise ChainEditError(f"{path} would be invalid: {e}") from e
        except OSError as e:
            raise ChainEditError(f"cannot write {path}: {e}") from e
        return True, str(backup or "")


def _set_top_level(field: str, value: str, home: Path | None) -> tuple[bool, str]:
    path = config_path(home)
    with confio.locked(path):
        try:
            data = confio.read_yaml(path)
        except (confio.ConfigError, yaml.YAMLError, OSError) as e:
            raise ChainEditError(f"cannot read {path}: {e}") from e
        if data.get(field) == value:
            return False, ""
        data[field] = value
        try:
            confio.validate(data)
            backup = confio.write_yaml(path, data)
        except confio.ConfigError as e:
            raise ChainEditError(f"{path} would be invalid: {e}") from e
        except OSError as e:
            raise ChainEditError(f"cannot write {path}: {e}") from e
        return True, str(backup or "")


def chain_rows(ctx: Any, session_id: str | None) -> list[dict[str, Any]]:
    """The effective chain in walk order, each row with live cooldown and network health."""
    config = ctx.config
    key = config.default_model
    live = ctx.sessions.get(session_id) if session_id and hasattr(ctx, "sessions") else None
    netwatch = getattr(getattr(live, "reliability", None), "netwatch", None)
    cooldowns = getattr(ctx, "cooldowns", None)
    rows: list[dict[str, Any]] = []
    for p in config.providers:
        spec = p.models.get(key) or p.models.get("default") or next(iter(p.models.values()), "")
        for model in [spec] if isinstance(spec, str) else list(spec):
            remaining = 0.0
            if cooldowns is not None:
                remaining = cooldowns.remaining_seconds(
                    provider=p.name, model=model, base_url=p.base_url, account=key_fingerprint(p.api_key)
                )
            state = netwatch.provider_state(p.name) if netwatch is not None else None
            # A connectivity verdict (provider_down / offline / captive) says *why* the entry is cooling down.
            if state is not None and state.value in ("provider_down", "offline", "captive"):
                health = state.value
            elif remaining > 0:
                health = "cooldown"
            else:
                health = state.value if state is not None else "unknown"
            rows.append(
                {
                    "position": len(rows) + 1,
                    "provider": p.name,
                    "model": model,
                    "base_url": p.base_url,
                    "cooldown_s": round(remaining, 1),
                    "health": health,
                }
            )
    return rows


def format_chain(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "No providers configured."
    lines = ["Fallback chain (tried in order):"]
    for r in rows:
        extra = f" — cooling down {r['cooldown_s']:.0f}s" if r["cooldown_s"] > 0 else ""
        lines.append(f"{r['position']}. {r['provider']}/{r['model']} [{r['health']}]{extra}  {r['base_url']}")
    return "\n".join(lines)
