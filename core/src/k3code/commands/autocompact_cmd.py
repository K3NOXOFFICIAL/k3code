"""/autocompact: when a session folds its older messages into a summary on its own."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

from k3code import confio
from k3code.commands import CommandDef
from k3code.commands._util import not_active, pop_flag, reply, split_args
from k3code.commands.menu import NO_UI_FLAG, Action, Choice, Menu, MenuState, NothingToChoose, Step
from k3code.config import default_project_dir
from k3code.context_budget import (
    COMPACT_AT_RATIO,
    MAX_COMPACT_RATIO,
    MIN_COMPACT_RATIO,
    MIN_COMPACT_TOKENS,
    AutoCompact,
    autocompact_policy,
    compact_threshold,
    context_window,
    session_defaults,
)
from k3code.paths import project_config_path, user_config_path

USAGE = (
    "Usage: /autocompact [auto | off | on | <tokens>[k|m] | <percent>% | reset] [--global]\n"
    "  auto         compact at 70% of the model's context window (the default)\n"
    "  120k, 60%    compact once the request reaches that many tokens, or that share of the window\n"
    "  off          never compact on its own: run /compact yourself (a request the model rejects as too long\n"
    "               then fails with a prompt to do so)\n"
    "  reset        back to the default this gateway has now\n"
    "A change is for this session only. --global also saves it as the default for new sessions; sessions that exist\n"
    "already keep their own setting."
)

_LIMIT = re.compile(r"^(\d+(?:\.\d+)?)\s*(k|m|%)?$", re.IGNORECASE)

#: No model's window is anywhere near this; a limit past it is a typo (120000k for 120k) that would never compact.
MAX_LIMIT_TOKENS = 10_000_000


def _share(ratio: float) -> str:
    """``ratio`` as a percentage, with the decimal that was typed (``60.5%``): ``:.0%`` showed it as 60% or 61%."""
    return f"{round(ratio * 100, 2):g}%"


class AutoCompactError(ValueError):
    """The argument is no setting /autocompact knows; the message says what is wrong."""


def parse_changes(word: str) -> dict[str, Any] | None:
    """What ``word`` changes in the ``context`` section: key -> new value, None = remove the key (the default applies).
    None for ``reset``. Raises :class:`AutoCompactError` on anything else."""
    text = word.strip().lower().replace(",", "").replace("_", "")
    if text in ("auto", "default"):
        return {"autocompact": None, "compact_at_tokens": None, "compact_at_ratio": None}
    if text in ("on", "enable", "enabled", "true"):
        return {"autocompact": None}  # on again, at the limit it had
    if text in ("off", "disable", "disabled", "false", "never"):
        return {"autocompact": False}
    if text == "reset":
        return None
    match = _LIMIT.match(text)
    if match is None:
        raise AutoCompactError(f"Unknown setting: {word}")
    number, unit = float(match.group(1)), (match.group(2) or "").lower()
    if unit == "%":
        ratio = number / 100
        if not MIN_COMPACT_RATIO <= ratio <= MAX_COMPACT_RATIO:
            raise AutoCompactError(
                f"{word}: a share of the window between {_share(MIN_COMPACT_RATIO)} and {_share(MAX_COMPACT_RATIO)}"
            )
        return {"autocompact": None, "compact_at_tokens": None, "compact_at_ratio": round(ratio, 4)}
    tokens = int(number * {"": 1, "k": 1_000, "m": 1_000_000}[unit])
    if tokens < MIN_COMPACT_TOKENS:
        hint = f" (for a share of the window, write {number:g}%)" if not unit and 0 < number <= 100 else ""
        raise AutoCompactError(f"{word}: a limit is at least {MIN_COMPACT_TOKENS:,} tokens{hint}")
    if tokens > MAX_LIMIT_TOKENS:
        raise AutoCompactError(f"{word}: a limit is at most {MAX_LIMIT_TOKENS:,} tokens (no model's window is larger)")
    return {"autocompact": None, "compact_at_tokens": tokens, "compact_at_ratio": None}


def apply_changes(section: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """``section`` (a ``context`` mapping) with ``changes`` applied."""
    out = dict(section)
    for key, value in changes.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = value
    return out


def write_user_config(changes: dict[str, Any]) -> tuple[Any, Any]:
    """Save ``changes`` into the user's config.yaml (validated first, the old file kept as a backup)."""
    path = user_config_path()
    with confio.locked(path):  # one read-modify-write: a second edit does not drop this one's change
        data = confio.read_yaml(path)
        section = data.get("context")
        section = apply_changes(section if isinstance(section, dict) else {}, changes)
        if section:
            data["context"] = section
        else:
            data.pop("context", None)
        confio.validate(data)
        return path, confio.write_yaml(path, data)


def _context_of(path: Any) -> dict[str, Any]:
    """The ``context`` section of the config file at ``path`` (empty when it has none)."""
    section = confio.read_yaml(path).get("context")
    return section if isinstance(section, dict) else {}


def describe(policy: AutoCompact, config: Any, model: str, used: int | None = None) -> str:
    """One status paragraph: whether and when it compacts, and how far the session is from that."""
    if not policy.enabled:
        return "Auto-compact is off: the context grows until you run /compact."
    window = context_window(config, model)
    limit = compact_threshold(config, model, policy)
    if policy.tokens:
        how = f"at {limit:,} tokens"
    elif policy.ratio:
        how = f"at {_share(policy.ratio)} of the window ({limit:,} of {window:,} tokens for {model})"
    else:
        how = f"auto: at {_share(COMPACT_AT_RATIO)} of the window ({limit:,} of {window:,} tokens for {model})"
    text = f"Auto-compact is on, {how}."
    if limit >= window:
        text += f" That is past the {window:,}-token window of {model}: the provider rejects the request first."
    if used is not None:
        text += f"\nThis session's next request is ~{used:,} tokens: " + (
            f"~{limit - used:,} left before it compacts." if used < limit else "it compacts before the next turn."
        )
    return text


def _check_limit(text: str) -> None:
    """A typed answer is a limit, never one of the words (``reset``, ``--session``)."""
    if not _LIMIT.match(text.replace(",", "").replace("_", "")):
        raise NothingToChoose(f"{text}: type a number of tokens (120k) or a share of the window (60%).")
    try:
        parse_changes(text)
    except AutoCompactError as e:
        raise NothingToChoose(str(e)) from e


_PRESETS = ("60%", "80%", "120k", "200k")


def _past_window(state: MenuState, word: str) -> int:
    """The model's window when ``word`` is a limit at or past it (it would never compact), else 0."""
    try:
        changes = parse_changes(word)
    except AutoCompactError:
        return 0
    if not changes:
        return 0
    live = _live_of(state)
    model = AutoCompactCommand._model(state.ctx, live)
    config = AutoCompactCommand._config(state.ctx, live)
    window = context_window(config, model)
    policy = autocompact_policy(SimpleNamespace(context=apply_changes({}, changes)))
    return window if compact_threshold(config, model, policy) >= window else 0


def _live_of(state: MenuState) -> Any:
    return state.ctx.sessions.get(state.session_id) if state.session_id else None


async def _limits(state: MenuState) -> list[Choice]:
    """The presets; one at or past this model's window says it would never compact."""
    out = [
        Choice("auto", ("auto",), f"at {_share(COMPACT_AT_RATIO)} of the model's context window"),
        Choice("off", ("off",), "never on its own: run /compact yourself"),
        Choice("on", ("on",), "on again, at the limit it had"),
    ]
    for limit in _PRESETS:
        window = _past_window(state, limit)
        out.append(
            Choice(limit, (limit,), f"past this model's {window:,}-token window: never compacts" if window else "")
        )
    return out


async def _warn_past_window(state: MenuState) -> str:
    """The Run page of a limit that can never trigger asks with Cancel first and says why; else the usual Run page."""
    window = _past_window(state, state.args[-1]) if state.args else 0
    return (
        f"{state.args[-1]} is past this model's {window:,}-token window: it would never compact. Run anyway?"
        if window
        else ""
    )


_WHEN = ((Step("Limit", "Compact at which size? (or type 120k, 60%)", _limits, text=(), check=_check_limit),),)

MENU = Menu(
    "When should the conversation be compacted on its own?",
    (
        Action("Set", (), "for this session only", _WHEN, confirm=_warn_past_window),
        Action("Set as default", ("--global",), "this session and new ones", _WHEN, confirm=_warn_past_window),
        Action("Reset", ("reset",), "back to the default"),
        Action("Show", (NO_UI_FLAG,), "the current setting"),
    ),
)


class AutoCompactCommand(CommandDef):
    menu = MENU

    def __init__(self) -> None:
        super().__init__(
            name="autocompact",
            help="Show or set when the conversation is compacted on its own: /autocompact [auto|off|120k|60%]",
            aliases=["auto-compact"],
        )

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        args = split_args(arg)
        everywhere = pop_flag(args, "--global")
        if pop_flag(args, "--session") and everywhere:
            return reply("--global and --session cannot be combined")
        if len(args) > 1 or any(a.startswith("--") for a in args):
            return reply(USAGE)
        live = ctx.sessions.get(session_id) if session_id else None
        if args and (stale := not_active(ctx, session_id)):
            return stale
        if args and live is None and not everywhere:
            return reply("No active session: --global sets the default for new sessions.")
        if not args:
            return reply(self._status(ctx, live), autocompact=self._payload(ctx, live))
        try:
            changes = parse_changes(args[0])
        except AutoCompactError as e:
            return reply(f"{e}\n{USAGE}")
        if everywhere and changes is None:
            return reply("reset is for one session: /autocompact reset")
        lead = ""
        if everywhere:  # saved first: a config that cannot be written changes nothing
            try:
                path, backup = write_user_config(changes)
            except confio.ConfigError as e:
                return reply(f"Invalid config: {e}")
            ctx.apply_file_config(live.perms.cwd if live is not None else None)
            lead = f"Saved in {path}" + (f" (backup: {backup.name})." if backup else ".")
            lead += " It applies to this session and to new ones; your other sessions keep their own setting."
            wanted = autocompact_policy(SimpleNamespace(context=_context_of(path)))
            if autocompact_policy(ctx.config) != wanted:
                # the config is shared by every session: the only project overlay in it is the gateway's own project
                overlay = project_config_path(default_project_dir())
                lead += f" A `context:` section in the gateway project's config ({overlay}) replaces it: edit that."
        if live is not None:
            if changes is None:
                live.stored.meta.pop("autocompact", None)
                live.stored.meta["defaults"]["autocompact"] = session_defaults(ctx.config)["autocompact"]
                lead = "Auto-compact is back to the default for this session."
            else:
                now = ctx.autocompact_policy(live)
                section = {"autocompact": now.enabled, "compact_at_tokens": now.tokens, "compact_at_ratio": now.ratio}
                new = autocompact_policy(SimpleNamespace(context=apply_changes(section, changes)))
                live.stored.meta["autocompact"] = {"enabled": new.enabled, "tokens": new.tokens, "ratio": new.ratio}
                lead = lead or "For this session only:"
            ctx.store.save(live.stored)
        return reply(f"{lead}\n{self._status(ctx, live)}", autocompact=self._payload(ctx, live))

    @staticmethod
    def _model(ctx: Any, live: Any) -> str:
        """The model whose window the session is compacted by: the one its next turn runs on."""
        return ctx._active_model(live) if live is not None else ctx.config.default_model

    @staticmethod
    def _config(ctx: Any, live: Any) -> Any:
        return ctx.config_for(live) if live is not None else ctx.config

    @staticmethod
    def _own(live: Any) -> bool:
        """The session's setting was chosen in it, not taken over from the default it started with."""
        return live is not None and bool(live.stored.meta.get("autocompact"))

    def _status(self, ctx: Any, live: Any) -> str:
        policy = ctx.autocompact_policy(live) if live is not None else autocompact_policy(ctx.config)
        used = ctx._request_tokens(live) if live is not None else None
        text = describe(policy, self._config(ctx, live), self._model(ctx, live), used)
        fixed = int(getattr(live, "overhead_tokens", 0) or 0)
        if policy.enabled and policy.tokens and fixed and policy.tokens <= fixed:
            text += (
                f"\nThat is not above the ~{fixed:,} tokens every request carries before any conversation (the system "
                "prompt and the tool list): the session would be compacted on every turn, with nothing left to fold."
            )
        if self._own(live):
            text += "\nSet for this session (/autocompact reset undoes that)."
        return text

    def _payload(self, ctx: Any, live: Any) -> dict[str, Any]:
        policy = ctx.autocompact_policy(live) if live is not None else autocompact_policy(ctx.config)
        model = self._model(ctx, live)
        return {
            "enabled": policy.enabled,
            "mode": policy.mode,
            "threshold": compact_threshold(self._config(ctx, live), model, policy),
            "window": context_window(self._config(ctx, live), model),
            "session_only": self._own(live),
        }
