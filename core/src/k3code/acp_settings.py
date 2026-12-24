"""The settings of one ACP session (:mod:`k3code.acp`), shown to the client as session config options.

``session/new`` and ``session/set_config_option`` answer with :meth:`SessionSettings.options`: the permission mode, the
model key, the reasoning effort and the context window. A change holds for that session only, from its next turn on;
nothing is written to the config. ``deny`` rules and the hardline list apply in every mode.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from k3code.context_budget import context_window
from k3code.permissions import MODE_CYCLE_NAMES, PermissionMode
from k3code.providers.effort import LEVELS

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
    config: Any  # the launch config: shared by all sessions, never changed here
    mode: PermissionMode
    model: str  # a model key, see cli._use_model_key
    effort: str | None = None
    #: chosen windows by model id, as ``context_windows`` in the config: each model keeps its own
    windows: dict[str, int] = field(default_factory=dict)

    @classmethod
    def launch(cls, config: Any, mode: Any, model: str | None) -> SessionSettings:
        return cls(config=config, mode=PermissionMode(mode), model=model or config.default_model)

    def turn_config(self) -> Any:
        """The launch config with this session's model and windows: what the next turn runs with."""
        windows = {**self.config.context_windows, **self.windows}
        return self.config.model_copy(update={"default_model": self.model, "context_windows": windows})

    def _model_ids(self, key: str) -> list[str]:
        """The model ids ``key`` stands for, in the router's order."""
        from k3code.cli import _resolve_model_specs

        specs = _resolve_model_specs(self.config.model_copy(update={"default_model": key}))
        return [m for spec in specs for m in ([spec] if isinstance(spec, str) else spec) if m]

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
        if value not in allowed:
            raise ValueError(f"{config_id} takes one of {', '.join(allowed)}, not {value!r}")
        if config_id == "mode":
            self.mode = PermissionMode(value)
        elif config_id == "model":
            self.model = value
        else:
            self.effort = None if value == DEFAULT_EFFORT else value
