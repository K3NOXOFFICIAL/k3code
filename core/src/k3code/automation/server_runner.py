"""Runner backed by the gateway: unattended runs are background sessions of the daemon."""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from k3code.automation.precheck import Precheck
from k3code.automation.precheck import run as run_precheck
from k3code.automation.retry_policy import classify_failure
from k3code.automation.runner import RunResult, TickContext
from k3code.automation.unattended_perms import apply_unattended, resolve_unattended
from k3code.permissions import hardline
from k3code.providers.types import ToolSpec
from k3code.routing.tiers import TaskKind

if TYPE_CHECKING:
    from k3code.gateway.server import GatewayServer

_STATUS = {
    "done": "completed",
    "error": "failed",
    "needs_input": "blocked",  # waiting for a human: never reported as completed or silently stopped
    "interrupted": "interrupted",
    "paused": "interrupted",  # the user paused the task mid-run: not a failure
    "halted": "interrupted",  # /daemon pause stopped the run: it is not a failure
}
KEEP_FINISHED_RUNS = 20  # finished unattended sessions kept live (visible in the strip)
BUSY_POLL_S = 1.0
SHELL_TIMEOUT_S = 600.0


def _default_cwd(cwd: str) -> tuple[str, str]:
    """``(workdir, error)``: an unset cwd falls back to the daemon's, unless that is ``$HOME`` (or ``/``): the run
    would then work on the whole home directory, so it fails and asks for an explicit cwd instead."""
    if cwd:
        return cwd, ""
    from k3code.reliability import sandbox

    here = Path.cwd()
    if sandbox.exposes_home(here):
        return "", f"no working directory set and the daemon runs in {here}: give this job an explicit cwd"
    return str(here), ""


def _schedule_next_installer(tick: TickContext) -> Any:
    async def handler(arguments: dict[str, Any], *, cwd: Path | None = None) -> dict[str, Any]:
        try:
            seconds = float(arguments.get("seconds"))
        except (TypeError, ValueError):
            return {"error": "schedule_next needs a numeric `seconds`"}
        applied = tick.schedule_next(seconds, str(arguments.get("reason") or ""))
        note = "" if applied == seconds else f" (clamped from {seconds:g}s to the 60-3600s range)"
        return {"content": f"Next tick in {applied:g}s{note}."}

    spec = ToolSpec(
        name="schedule_next",
        description="Self-paced /loop only: say how many seconds from now the next tick should run (60-3600) and why.",
        parameters={
            "type": "object",
            "properties": {"seconds": {"type": "number"}, "reason": {"type": "string"}},
            "required": ["seconds"],
        },
        side_effect=False,
    )

    def install(reg: Any) -> None:
        reg.register(spec, handler)

    return install


class ServerRunner:
    def __init__(self, server: GatewayServer, origin: str = "automation") -> None:
        self.server = server
        self.origin = origin

    async def judge(self, system: str, user: str, kind: str = "goal_judge") -> str:
        """Tool-less side call through ModelCaller (tier policy, usage rows): ``goal_judge`` / ``classification``."""
        return await self.server.oneshot(system, user, kind=TaskKind(kind), max_tokens=512)

    async def run_prompt(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        cwd: str = "",
        model: str = "",
        name: str = "",
        mode: str = "auto",
        tick: TickContext | None = None,
        kind: str = "background_turn",
        permission_mode: str | None = None,
        allow_rules: list[str] | None = None,
        deny_rules: list[str] | None = None,
        yolo_ok: bool = False,
        busy_wait_s: float | None = None,
        cycle_timeout_s: float | None = None,
        precheck: Precheck | None = None,
    ) -> RunResult:
        """``busy_wait_s``: how long to wait for a turn that already runs in ``session_id`` (None: as long as it takes);
        past it the result is a failure marked ``extra["busy"]`` and nothing ran.
        ``cycle_timeout_s``: how long the turn may run (None: no limit); past it the turn ends and the run failed.
        ``precheck``: a job's command that runs first, contained, behind the same checks as the turn; the turn starts
        only when it says that there is work."""
        # a per-job permission request is validated before any session is created or changed (ValueError)
        perm_mode, perm_rules = resolve_unattended(permission_mode, allow_rules, yolo_ok, deny_rules)
        srv = self.server
        if (stop := self._daemon_held()) is not None:
            return stop
        existing = session_id is not None
        if existing:
            live = srv.live.get(session_id or "")
            if live is None:
                stored = srv.store.get(session_id or "")
                if stored is None:  # session_gone: a schedule then starts a new session instead
                    return self._session_gone(session_id or "")
                live = srv.live_for(stored)
        else:
            cwd, err = _default_cwd(cwd)
            if err:
                return RunResult(status="failed", error=err, failure_kind="other")
            stored = srv.store.create(title=name or "automation", model=model or srv.config.default_model, cwd=cwd)
            stored.meta.update({"background": True, "mode": mode, "origin": self.origin})
            srv.store.save(stored)
            live = srv.live_for(stored)
            live.background = True
        # One unattended run per session at a time: the busy check below and the point where the turn marks itself
        # streaming are separated by awaits, so two callers (two /loop commands on one session, an overdue loop
        # resumed twice) both passed it and ran concurrently, clobbering each other's background/tool flags.
        async with live.run_lock:
            if (stop := await self._not_now(live, kind, busy_wait_s)) is not None:
                return stop
            if precheck is not None:
                # it may have waited for the lock and for a user's turn
                if (stop := self._called_off(live, precheck)) is not None:
                    return stop
                skipped = await self._precheck(live, precheck, cycle_timeout_s)
                # it may have run for minutes: the daemon, the user or another turn can have changed everything
                if (stop := self._called_off(live, precheck) or skipped) is not None:
                    return stop
                if (stop := await self._not_now(live, kind, busy_wait_s)) is not None:
                    return stop
                # it may have waited for a user's turn again
                if (stop := self._called_off(live, precheck)) is not None:
                    return stop
            if kind == "job_tick":
                prompt = srv.take_task_resume(live) or srv.goal_tick_prompt(live) or prompt
            apply_unattended(live, perm_mode, perm_rules)
            prev_background = live.background
            live.background = True
            live.extra_tools = [_schedule_next_installer(tick)] if tick is not None else []
            tick_start = time.time()
            turns_before = state.turns_used if (state := srv.goal_manager(live).state) else 0
            live.tick_started = tick_start if kind == "job_tick" else 0.0
            live.task_kind = kind  # tier policy: loop_tick / cron_job / background_turn (cheap by default)
            if model and not existing:
                live.stored.model = model
            task = asyncio.get_running_loop().create_task(
                srv._run_turn(live, prompt, drain=not existing), name=f"auto-{live.session_id}"
            )
            live.turn_task = task
            live.timed_out = False
            timer = None
            if cycle_timeout_s is not None:
                timer = asyncio.get_running_loop().call_later(cycle_timeout_s, srv.time_out_turn, live)
            srv.broadcast_active_list()
            status, text = "interrupted", ""  # unless the turn returns; read by the finally below
            error, exc = "", None  # what an exception out of the turn said
            try:
                outcome = await task
                if (me := asyncio.current_task()) is not None and me.cancelling():
                    raise asyncio.CancelledError  # the turn swallowed our cancel (plan approval at shutdown)
                status, text = outcome
            except asyncio.CancelledError:
                me = asyncio.current_task()
                if task.cancelled() and not (me is not None and me.cancelling()):
                    # /stop (or deleting the session) cancelled the *turn*; this caller is fine. Re-raising took the
                    # cron job / loop / automation supervisor down with it (next_run_at never advanced, so a cron job
                    # re-fired at once; a loop task died while its row stayed 'active').
                    status, text = "interrupted", ""
                else:
                    task.cancel()
                    raise
            except Exception as e:  # noqa: BLE001
                status, error, exc = "error", str(e) or type(e).__name__, e
            finally:
                if timer is not None:
                    timer.cancel()
                if timed_out := live.timed_out:  # however the turn ended: a user's stop meanwhile cleared the flag
                    live.timed_out = False
                    status, error = "error", f"cycle timed out after {cycle_timeout_s} s"
                    live.run_result = "failed"
                    live.emit("error", {"message": error})
                live.background = prev_background if existing else True
                live.extra_tools = []
                live.task_kind = ""
                live.tick_started = 0.0
                if not existing:
                    await self._release(live)
                elif not live.turn_in_flight and (queued := srv._next_prompt(live, status)) is not None:
                    # the user queued prompts behind this run: they start now as their own, attended turn
                    live.turn_task = asyncio.get_running_loop().create_task(srv._run_turn(live, queued))
                srv.broadcast_active_list()
        result = RunResult(
            status=_STATUS.get(status, "failed"),
            text=text,
            api_calls=live.last_api_calls,
            error=error or live.last_error,
            session_id=live.session_id,
            extra=_turn_usage(srv, live.session_id, tick_start),
        )
        if kind == "job_tick":
            result.extra.update(srv.goal_outcome(live))
            if (state := srv.goal_manager(live).state) and state.turns_used > turns_before:
                result.extra["progress"] = True  # the tick's goal loop had good turns, also when its last one failed
        if timed_out:  # its text would read as a network failure
            result.failure_kind = "other"
        elif result.status == "failed":
            result.failure_kind, result.retry_after = classify_failure(result.error or text, exc or live.last_exc)
        return result

    @staticmethod
    def _held(why: str, session_id: str, **extra: Any) -> RunResult:
        return RunResult(
            status="failed", error=why, failure_kind="other", session_id=session_id, extra={"held": True, **extra}
        )

    @staticmethod
    def _session_gone(session_id: str) -> RunResult:
        return RunResult(
            status="failed",
            error=f"session {session_id} no longer exists",
            failure_kind="other",
            extra={"session_gone": True},
        )

    def _called_off(self, live: Any, precheck: Precheck) -> RunResult | None:
        """What happened around the precheck that ends the cycle without a turn (None: go on): the job's KILL file,
        a halted daemon, or a session that was deleted or closed."""
        if precheck.killed():
            return self._held("the job's KILL file waits", live.session_id, killed=True)
        if (stop := self._daemon_held()) is not None:
            return stop
        if self.server.live.get(live.session_id) is live:
            return None
        if self.server.store.get(live.session_id) is None:
            return self._session_gone(live.session_id)
        return self._held("the session was closed", live.session_id)  # still stored: the next try opens it again

    async def _precheck(self, live: Any, precheck: Precheck, cycle_timeout_s: float | None) -> RunResult | None:
        """Run the precheck as a task that ``/stop`` can end (``interrupt_turn``): the cycle is then interrupted."""
        root = self.server.config.jobs.work_root
        task = asyncio.get_running_loop().create_task(run_precheck(live, precheck, root, cycle_timeout_s))
        live.precheck_task, live.precheck_stopped = task, False
        result = None
        try:
            result = await task
        except asyncio.CancelledError:
            me = asyncio.current_task()
            if not live.precheck_stopped or (me is not None and me.cancelling()):
                raise  # this caller is cancelled, not only the precheck
        finally:
            live.precheck_task = None
        return RunResult(status="interrupted", session_id=live.session_id) if live.precheck_stopped else result

    def _daemon_held(self) -> RunResult | None:
        """Why the daemon starts nothing unattended now, or None."""
        if getattr(self.server, "halted", False):  # /daemon pause: catch-all for every unattended start
            return RunResult(status="interrupted", error="daemon halted (/daemon pause)", extra={"held": True})
        if self.server.background_paused:  # held, not failed: a job retries later instead of counting an error
            return RunResult(
                status="failed",
                error="background work is paused (restart-storm safe mode)",
                failure_kind="other",
                extra={"held": True},
            )
        return None

    async def _not_now(self, live: Any, kind: str, busy_wait_s: float | None) -> RunResult | None:
        """Wait for the turn that runs in the session, then say why this run may not start (None: it may)."""
        srv = self.server
        # turn_in_flight, not streaming: a user turn that is still compacting or starting MCP does not stream yet
        waited = 0.0
        while live.turn_in_flight:  # the user (or another run) is mid-turn in this session: wait for it
            if busy_wait_s is not None and waited >= busy_wait_s:
                return RunResult(
                    status="failed",
                    error=f"session {live.session_id} was busy with another turn for {int(waited)}s",
                    failure_kind="other",
                    session_id=live.session_id,
                    extra={"busy": True},
                )
            await asyncio.sleep(BUSY_POLL_S)
            waited += BUSY_POLL_S
        # a loop or schedule bound to a stopped task's session runs nothing either; a session stopped with x or
        # /stop counts too: no job row may say so (an external keeper's session, or a done job that stop skips)
        over = live.task_over
        held = bool(live.stored.meta.get("held"))
        if kind == "job_tick" and not (over or held or live.task_paused):
            if outcome := srv.goal_outcome(live):  # an until-done task whose goal ended or waits: nothing to run
                waits = str(outcome.get("goal_waits", ""))
                return RunResult(
                    status="blocked" if waits else "completed",
                    error=waits,
                    session_id=live.session_id,
                    extra=outcome,
                )
            # before the plan check: a goal that is gated again and then failed a turn would be held forever
            srv.retry_task_goal(live)
        refused = srv.goal_manager(live).plan_refused  # a paused goal is not gated: the tick would run its task
        if over or held or live.task_paused or refused:  # held, not failed: a job looks again later
            why = "the goal's plan was not approved" if refused else "this task session is paused"
            why = "this task is stopped" if over else "this session is stopped" if held else why
            return self._held(why, live.session_id)
        return None

    async def _release(self, live: Any) -> None:
        """A finished unattended session must not keep a netwatch loop alive, and ``server.live`` must not grow
        without bound with a ``* * * * *`` job: stop its reliability bundle and keep only the newest finished runs."""
        if live.reliability is not None:
            with contextlib.suppress(Exception):
                await live.reliability.stop()  # re-arms on the next turn
        finished = [
            s
            for s in self.server.live.values()
            if s.stored.meta.get("origin") == self.origin and not s.turn_in_flight and s.pending_approval is None
        ]
        finished.sort(key=lambda s: s.stored.updated_at)
        for old in finished[: max(0, len(finished) - KEEP_FINISHED_RUNS)]:
            self.server.live.pop(old.session_id, None)  # stays in the session store, resumable by id
            if old.reliability is not None:  # an evicted session's netwatch tasks would otherwise run forever
                with contextlib.suppress(Exception):
                    await old.reliability.stop()

    async def run_shell(self, command: str, cwd: str) -> tuple[int, str]:
        """Run a shell command inside the bwrap sandbox. Unattended, so it fails closed when bwrap is unusable."""
        from k3code.reliability import sandbox
        from k3code.tools import tool_bash

        denied = hardline.check(command)
        if denied:
            return 126, f"denied by hardline rule: {denied}"
        workdir, err = _default_cwd(cwd)
        if err:
            return 1, err
        try:
            # usable() spawns bwrap (up to 10 s on first use): unattended_prefix runs off the event loop
            argv = await asyncio.to_thread(sandbox.unattended_prefix, workdir)
        except sandbox.SandboxRefused as exc:
            return 126, f"refused: {exc}"
        res = await tool_bash({"command": command, "timeout": SHELL_TIMEOUT_S}, cwd=Path(workdir), sandbox=argv)
        out = (res.get("stdout") or "") + (res.get("stderr") or "") + (res.get("error") or "")
        return int(res.get("exit_code") if res.get("exit_code") is not None else 1), out.strip()

    async def start_goal(self, objective: str, session_id: str | None, cwd: str) -> RunResult:
        """Create (or reuse) a session, set a /goal on it and let the goal loop drive it."""
        srv = self.server
        created = session_id is None
        if session_id is None:
            cwd, err = _default_cwd(cwd)
            if err:
                return RunResult(status="failed", error=err, failure_kind="other")
            stored = srv.store.create(title=f"goal: {objective[:40]}", model=srv.config.default_model, cwd=cwd)
            stored.meta.update({"background": True, "mode": "auto", "origin": self.origin})
            srv.store.save(stored)
            live = srv.live_for(stored)
            live.background = True
            session_id = stored.session_id
        else:
            live = srv.live.get(session_id)
            if live is None:
                stored = srv.store.get(session_id)
                if stored is None:  # deleted since the automation was set up: live_for(None) crashed
                    return RunResult(
                        status="failed", error=f"session {session_id} no longer exists", failure_kind="other"
                    )
                live = srv.live_for(stored)
        mgr = srv.goal_manager(live)
        mgr.set(objective, max_turns=None, check=None)
        srv.emit_goal(live)
        try:
            return await self.run_prompt(mgr.kick_prompt() or objective, session_id=session_id)
        finally:
            if created:  # run_prompt sees an existing session here and skips its own release: do it for the fresh one
                await self._release(live)

    def notify(self, text: str, level: str = "info", key: str = "") -> None:
        payload: dict[str, Any] = {"text": text, "level": level, "kind": "ttl", "ttl_ms": 12000}
        if key:
            payload["key"] = key
        self.server.broadcast("notification.show", payload)


def _turn_usage(srv: Any, session_id: str, since: float) -> dict[str, Any]:
    """Tokens, cost and tool calls the session spent since ``since`` (a job's budget and loop-guard read these)."""
    try:
        rows = [r for r in srv.usage.rows(since=since) if r["session"] == session_id]
    except Exception:  # noqa: BLE001 - usage accounting must never fail a turn
        return {}
    calls = [r for r in rows if r["kind"] == "call"]
    return {
        "tokens": sum(int(r["tokens_in"] or 0) + int(r["tokens_out"] or 0) for r in calls),
        "cost_usd": sum(float(r["cost_usd"] or 0.0) for r in calls),
        "tool_calls": [str(r["detail"]) for r in rows if r["kind"] == "tool"],
    }
