"""The settings of one ACP session (:mod:`k3code.acp`), shown to the client as session config options.

``session/new`` and ``session/set_config_option`` answer with :meth:`SessionSettings.options`: the permission mode, the
model key, the reasoning effort and the context window. A change holds for that session only; nothing is written to the
config. ``deny`` rules and the hardline list apply in every mode.

When a change applies (``_meta["k3code/appliesFrom"]`` of the answer to ``session/set_config_option``):

* ``next_step``: a turn is running and its next model request uses the new value; the request in flight is not touched.
  If the turn makes no other request, the next turn uses it. This holds for the reasoning effort and the model.
  The permission mode applies sooner: the next tool call of the running turn is decided in the new mode.
* ``next_turn``: no turn is running, or the running one keeps the old value. This holds for the
  context window, and a model for which the conversation is too big: when the turn's latest request is over the size at
  which old tool results are dropped for the new model's window, the switch waits, so the turn does not lose context or
  fail half-way.

A switch between providers needs no conversion: a conversation holds text, tool calls and tool results only. Reasoning
blocks are never stored, and each provider builds its own wire format from the messages for every request.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from k3code.context_budget import context_window
from k3code.permissions import MODE_CYCLE_NAMES, PermissionMode
from k3code.providers.effort import LEVELS

logger = logging.getLogger(__name__)

DEFAULT_EFFORT = "default"
#: windows offered to the client; any other positive number of tokens is accepted too
WINDOWS = (32_000, 64_000, 128_000, 200_000, 256_000, 512_000, 1_000_000)
_TOKENS = re.compile(r"[0-9]{1,12}")

_MODES = {
    "default": ("Default", "Ask before edits and before commands no rule allows"),
    "accept-edits": ("Accept edits", "Edit files without asking; other calls ask as in Default"),
    "plan": ("Plan", "Read and plan only; nothing is changed"),
    "auto": ("Auto", "A classifier decides on the calls that would ask"),
    "yolo": ("Yolo", "Run everything without asking, except what a deny rule or the hardline list refuses"),
}


def _tokens_label(tokens: int) -> str:
    if tokens % 1_000_000 == 0:
        return f"{tokens // 1_000_000}M"
    return f"{tokens // 1000}k" if tokens % 1000 == 0 else str(tokens)


def _select(
    config_id: str, name: str, description: str, current: str, options: list[dict[str, str]], category: str = ""
):
    head = {"id": config_id, "name": name, "description": description}
    return {
        **head,
        **({"category": category} if category else {}),
        "type": "select",
        "currentValue": current,
        "options": options,
    }


@dataclass
class SessionSettings:
    config: Any  # the launch config: shared by all sessions; only add_providers changes it, and it only adds
    mode: PermissionMode
    model: str  # a model key, see cli._use_model_key
    effort: str | None = None
    #: chosen windows by model id, as ``context_windows`` in the config: each model keeps its own
    windows: dict[str, int] = field(default_factory=dict)
    #: the options the client set; only these come back after a restart, all others follow the new launch
    chosen: set[str] = field(default_factory=set)

    @classmethod
    def launch(cls, config: Any, mode: Any, model: str | None) -> SessionSettings:
        return cls(config=config, mode=PermissionMode(mode), model=model or config.default_model)

    def saved(self) -> dict[str, Any]:
        """What the client set, to store with the session. So a permission mode comes back only when the client chose
        it for this session; the mode of an earlier launch never does. Model keys only: no provider block, no key."""
        now = {"model": self.model, "reasoning_effort": self.effort or DEFAULT_EFFORT, "mode": self.mode.value}
        return {"options": {k: v for k, v in now.items() if k in self.chosen}, "windows": dict(self.windows)}

    def restore(self, saved: dict[str, Any]) -> None:
        """Take over :meth:`saved`; an option this launch does not offer any more keeps the launch value."""
        self.windows = dict(saved.get("windows") or {})
        for config_id, value in (saved.get("options") or {}).items():
            try:
                self.set(config_id, value)
            except ValueError as e:
                logger.warning("a stored ACP session option was dropped: %s", e)

    def turn_config(self) -> Any:
        """The launch config with this session's model and windows: what the next turn runs with."""
        windows = {**self.config.context_windows, **self.windows}
        return self._config_for(self.model).model_copy(update={"context_windows": windows})

    def _open_block(self, key: str) -> Any:
        """The ``open_models`` block that ``key`` (``<block>/<model id>``) names, or None."""
        blocks = (p for p in self.config.providers if p.open_models)
        return next((p for p in blocks if key.startswith(f"{p.name}/") and len(key) > len(p.name) + 1), None)

    def _config_for(self, key: str) -> Any:
        """The launch config with ``key`` as the model; a key of an ``open_models`` block leaves only that block."""
        if (block := self._open_block(key)) is None:
            return self.config.model_copy(update={"default_model": key})
        chosen = key[len(block.name) + 1 :]
        # ``default: []`` keeps a block out of the other sessions' failover; in its own session it still needs one
        models = {**block.models, "default": block.models.get("default") or chosen, key: chosen}
        only = block.model_copy(update={"models": models})
        return self.config.model_copy(update={"default_model": key, "providers": [only]})

    def _model_ids(self, key: str) -> list[str]:
        """The model ids ``key`` stands for, in the router's order."""
        from k3code.cli import _resolve_model_specs

        specs = _resolve_model_specs(self._config_for(key))
        return [m for spec in specs for m in ([spec] if isinstance(spec, str) else spec) if m]

    def model_ids(self) -> list[str]:
        """The model ids this session can send to now."""
        return self._model_ids(self.model)

    def _model_id(self) -> str:
        """The id the router tries first, which the window is for (context_budget.router_window)."""
        return next(iter(self._model_ids(self.model)), self.model)

    def window(self) -> int:
        return context_window(self.turn_config(), self._model_id())

    def options(self) -> list[dict[str, Any]]:
        """The complete ``configOptions`` with their current values."""
        keys = sorted({k for p in self.config.providers for k in p.models} | {self.config.default_model, self.model})
        window = self.window()
        return [
            _select(
                "mode",
                "Permission mode",
                "Which tool calls run without asking",
                self.mode.value,
                [{"value": m, "name": _MODES[m][0], "description": _MODES[m][1]} for m in MODE_CYCLE_NAMES],
                "mode",
            ),
            _select(
                "model",
                "Model",
                "The model key of the k3code config to use",
                self.model,
                [{"value": k, "name": k, "description": ", ".join(self._model_ids(k)) or k} for k in keys],
                "model",
            ),
            _select(
                "reasoning_effort",
                "Reasoning effort",
                "Sent to models that take an effort level; other models ignore it",
                self.effort or DEFAULT_EFFORT,
                [{"value": DEFAULT_EFFORT, "name": "Default", "description": "The provider's own setting"}]
                + [{"value": e, "name": e.capitalize(), "description": f"Reasoning effort {e}"} for e in LEVELS],
                "thought_level",
            ),
            _select(
                "context_window",
                "Context window",
                "Tokens k3code plans for with this model; old tool results are dropped from requests before it is full",
                str(window),
                [
                    {"value": str(w), "name": _tokens_label(w), "description": f"{w:,} tokens"}
                    for w in sorted({*WINDOWS, window})
                ],
            ),
        ]

    def set(self, config_id: str, value: Any) -> None:
        """Apply one option; ValueError for an unknown option or a value it does not take."""
        if config_id == "context_window":
            if not isinstance(value, str) or not _TOKENS.fullmatch(value) or int(value) == 0:
                raise ValueError(f"context_window takes a positive number of tokens as a string, not {value!r}")
            self.windows = {**self.windows, self._model_id(): int(value)}
            return
        option = next((o for o in self.options() if o["id"] == config_id), None)
        if option is None:
            raise ValueError(f"unknown config option: {config_id}")
        allowed = [o["value"] for o in option["options"]]
        is_open = config_id == "model" and isinstance(value, str) and self._open_block(value) is not None
        if value not in allowed and not is_open:
            raise ValueError(f"{config_id} takes one of {', '.join(allowed)}, not {value!r}")
        self.chosen = {*self.chosen, config_id}
        if config_id == "mode":
            self.mode = PermissionMode(value)
        elif config_id == "model":
            self.model = value
        else:
            self.effort = None if value == DEFAULT_EFFORT else value


#: what a client may set in a block that it adds; anything else could route other sessions to it (``tiers``)
_ADDED_FIELDS = frozenset(
    ["name", "kind", "base_url", "api_key_env", "models", "open_models", "stall_first_seconds", "stall_idle_seconds"]
)
_API_KEY = re.compile(r"[\x21-\x7e]+")  # an HTTP client quotes a header value that it cannot send


def add_providers(config: Any, params: dict[str, Any], in_use: Iterable[str] = ()) -> list[str]:
    """Add the ``open_models`` blocks of a ``_k3code/providers/add`` request to the launch config; the new names.

    It only adds, so no session changes: a block whose name exists is left as it is, a new one must not have a default
    model (it would join the failover of the others), and a window is taken only for a model id that is not in
    ``in_use`` and has none. The key stays in this process: no file and no environment variable gets it. The
    ValueError for a bad request never quotes a value."""
    from pydantic import ValidationError

    from k3code.config import ProviderEntry

    rows, windows = params.get("providers"), params.get("contextWindows") or {}
    if not isinstance(rows, list) or not rows or not isinstance(windows, dict):
        raise ValueError("providers takes a list of {block, apiKey}, contextWindows an object")
    if not all(isinstance(m, str) and type(w) is int and w > 0 for m, w in windows.items()):
        raise ValueError("contextWindows takes a positive number of tokens by model id")
    names = {p.name for p in config.providers}
    # these keys must keep their meaning: ``<name>/<model id>`` would name the new block from then on
    taken = {k for p in config.providers for k in p.models} | {config.default_model, *in_use}
    entries = []
    for i, row in enumerate(rows):
        block, key = (row.get("block"), row.get("apiKey") or "") if isinstance(row, dict) else (None, "")
        if not isinstance(block, dict) or not isinstance(key, str) or (key and not _API_KEY.fullmatch(key)):
            raise ValueError(f"providers[{i}] takes a block and an apiKey of printable characters without spaces")
        if not _ADDED_FIELDS.issuperset(block):
            raise ValueError(f"providers[{i}].block takes only {', '.join(sorted(_ADDED_FIELDS))}")
        try:
            entry = ProviderEntry(**block, api_key=key)
        except (ValidationError, TypeError):
            raise ValueError(f"providers[{i}].block is not a valid provider block") from None
        if not entry.name or "/" in entry.name or entry.kind not in ("openai", "anthropic"):
            raise ValueError(f"providers[{i}].block needs a name without / and the kind openai or anthropic")
        if not entry.base_url.startswith(("http://", "https://")) or bool(key) != bool(entry.api_key_env):
            raise ValueError(f"providers[{i}] needs an http(s) base_url, and a key exactly when api_key_env is set")
        if not entry.open_models or entry.models != {"default": []}:
            raise ValueError(f"providers[{i}].block needs open_models and the models {{default: []}}")
        if entry.name not in names and any(key.startswith(f"{entry.name}/") for key in taken):
            raise ValueError(f"providers[{i}].block has a name that a model key in use starts with")
        entries.append(entry)
    added = []
    for entry in entries:
        if entry.name not in names:
            names.add(entry.name)
            added.append(entry.name)
            config.providers.append(entry)
    for model, window in windows.items():
        if model not in in_use:
            config.context_windows.setdefault(model, window)
    return added


@dataclass
class RunningTurn:
    """What the running turn's next model request is sent with; the turn reads it before each request."""

    config: Any  # what the turn runs with now; ``default_model`` is the model key in use
    model: str  # the key for the next request
    effort: str | None
    #: whether the conversation fits a window of that many tokens; nothing was sent yet: there is nothing to protect
    fits: Callable[[int], bool] = lambda _window: True
    #: changes the mode of the running turn; None before its loop exists
    set_mode: Callable[[PermissionMode], None] | None = None

    def take(self, config_id: str, settings: SessionSettings) -> bool:
        """Use the option just changed in ``settings`` from the next request on; False: it waits for the next turn."""
        if config_id == "reasoning_effort":
            self.effort = settings.effort
            return True
        if config_id == "mode" and self.set_mode is not None:
            self.set_mode(settings.mode)
            return True
        if config_id != "model":
            return False
        in_use, key = self.config.default_model, settings.model
        fits = key == in_use or self.fits(self._settings_for(settings, key).window())
        self.model = key if fits else in_use  # a switch that waits also withdraws one not used yet
        return fits

    def _settings_for(self, settings: SessionSettings, key: str) -> SessionSettings:
        """``settings`` with the model ``key`` and the windows this turn started with."""
        return replace(settings, model=key, windows=dict(self.config.context_windows))

    def follow(self, settings: SessionSettings) -> bool:
        """Before a request: make ``config`` the one of the chosen model; False when it is in use already."""
        if self.model == self.config.default_model:
            return False
        self.config = self._settings_for(settings, self.model).turn_config()
        return True
