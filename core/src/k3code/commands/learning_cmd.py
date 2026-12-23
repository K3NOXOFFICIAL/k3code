"""M5 commands: /permissions suggest, /update-config, /optimizer, /self-improve, /learn."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from k3code.commands import CommandDef, permissions_cmd
from k3code.commands._util import reply, session_cwd, split_args
from k3code.commands.menu import Action, Choice, Menu, MenuState, NothingToChoose, Step
from k3code.learning import optimizer, permrules, updateconfig
from k3code.paths import user_config_path


class PermissionsCommand(CommandDef):
    def __init__(self) -> None:
        super().__init__(name="permissions", help=permissions_cmd.USAGE)

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        args = split_args(arg)
        if args[:1] != ["suggest"]:
            return permissions_cmd.handle(ctx, session_id, args) or reply(permissions_cmd.USAGE)
        hub = ctx.learning
        c = hub.cfg
        cwd = str(session_cwd(ctx, session_id))
        cands = permrules.mine(
            hub.log,
            min_approvals=int(c["perm_min_approvals"]),
            min_denials=int(c["perm_min_denials"]),
            user_projects=int(c["user_scope_projects"]),
            cwd=cwd,
        )
        live = ctx.sessions.get(session_id) if session_id else None
        made = permrules.to_proposals(cands, hub.store, session_id or "")
        if live is not None:
            hub.emit(live, made)
        return reply(permrules.format_candidates(cands))


class UpdateConfigCommand(CommandDef):
    def __init__(self) -> None:
        super().__init__(name="update-config", help="Change settings in plain words: /update-config <request>")

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        return reply(await updateconfig.run(ctx, session_id, arg, user_config_path()))


def _undoable(state: MenuState) -> list[dict[str, Any]]:
    """The experiments ``rollback`` takes, newest first."""
    return [x for x in reversed(state.ctx.learning.experiments.all()) if x["status"] in ("active", "kept")]


async def _experiment_choices(state: MenuState) -> Sequence[Choice]:
    found = _undoable(state)
    if not found:
        raise NothingToChoose("No experiment to roll back.")
    return [Choice(f"{x['id']}: {' '.join(x['title'].split())[:100]}", (x["id"],), x["status"]) for x in found]


async def _confirm_run(state: MenuState) -> str:
    """Only an enabled optimizer changes anything by itself."""
    if not state.ctx.learning.cfg["optimizer"]["enabled"]:
        return ""
    return "Run the optimizer? It is on, so it may apply an overlay or change your config by itself."


async def _confirm_rollback(state: MenuState) -> str:
    exp = next((x for x in _undoable(state) if x["id"] == state.args[-1]), None)
    if exp is None:
        raise NothingToChoose(f"No active experiment {state.args[-1]}.")
    if exp["kind"] != "config":
        how = "Its overlay file is deleted."
    elif "prev" in exp:  # as ``Experiments.rollback``: only then was the config written
        how = "Its config change is undone."
    else:
        how = "It changed nothing in your config; the experiment is only closed."
    return f"Roll back this {exp['status']} experiment for good? {how}\n{' '.join(exp['title'].split())[:200]}"


OPTIMIZER_MENU = Menu(
    "What should the optimizer do?",
    (
        Action("Status", ("status",), "its switch, this week's numbers and the experiments"),
        Action("Run", ("run",), "analyse the last 7 days and propose overlays now", confirm=_confirm_run),
        Action(
            "Rollback",
            ("rollback",),
            "undo one experiment",
            ((Step("Experiment", "Roll back which experiment?", _experiment_choices),),),
            confirm=_confirm_rollback,
        ),
    ),
)


class OptimizerCommand(CommandDef):
    menu = OPTIMIZER_MENU

    def __init__(self) -> None:
        super().__init__(name="optimizer", help="/optimizer status | run | rollback <id>")

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        hub = ctx.learning
        parts = arg.split()
        sub = parts[0] if parts else "status"
        if sub == "status":
            on = "on" if hub.cfg["optimizer"]["enabled"] else "off (opt in: learning.optimizer.enabled: true)"
            week = optimizer.describe_success(hub.metrics(since=hub.clock() - 7 * 86400))
            return reply(f"Optimizer: {on}\nThis week: {week}\n{hub.experiments.format_status()}")
        if sub == "run":
            live = ctx.sessions.get(session_id) if session_id else None
            m = hub.metrics(since=hub.clock() - 7 * 86400)
            known = {x["id"] for x in hub.experiments.all()}
            made = await hub.run_optimizer(live)  # metric proposals, replayed token candidates, gated auto-apply
            lines = [
                f"Analysed {m['sessions']} sessions (score {optimizer.score(m)}); {len(made)} new overlay proposal(s).",
                f"This week: {optimizer.describe_success(m)}",
            ]
            applied = [x for x in hub.experiments.all() if x["id"] not in known]
            if not hub.cfg["optimizer"]["enabled"]:
                lines.append(
                    "Optimizer is off (learning.optimizer.enabled: true opts in): analysis only, nothing was applied."
                )
            elif applied:
                lines.append("Applied automatically:")
                lines += [f"- {x['id']}: {x['title']} (undo: /optimizer rollback {x['id']})" for x in applied]
            return reply("\n".join(lines))
        if sub == "rollback":
            if len(parts) < 2:
                return reply("Usage: /optimizer rollback <id>")
            return reply("Rolled back." if hub.experiments.rollback(parts[1]) else f"No active experiment {parts[1]}.")
        return reply("Usage: /optimizer status|run|rollback <id>")


class SelfImproveCommand(CommandDef):
    def __init__(self) -> None:
        super().__init__(name="self-improve", help="Draft an issue about improving k3code: /self-improve <title>")

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        if not arg:
            return reply("Usage: /self-improve <what should be improved>")
        path = optimizer.write_issue_draft(session_cwd(ctx, session_id), arg[:80], arg)
        return reply(f"Issue draft written to {path} (opening a PR is not automated yet).")


class LearnCommand(CommandDef):
    def __init__(self) -> None:
        super().__init__(name="learn", help="/learn run — distill preferences and curate skills now | prefs")

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        hub = ctx.learning
        if arg.strip() == "prefs":
            prefs = hub.preferences(20)
            return reply("\n".join(f"- {p}" for p in prefs) or "Nothing learned yet.")
        live = ctx.sessions.get(session_id) if session_id else None
        done = await hub.maintenance(live, force=True)
        return reply(f"Learning pass done: {done}")


__all__ = ["PermissionsCommand", "UpdateConfigCommand", "OptimizerCommand", "SelfImproveCommand", "LearnCommand"]
