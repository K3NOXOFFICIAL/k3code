"""Background agent jobs (``/jobs``): one named prompt re-sent into one session, in the daemon, until it stops.

Interval mode ticks on a schedule. Continuous mode (no interval) sends the next request as soon as the previous one
completed: a fully autonomous worker, so the guards matter: error backoff, a loop guard (identical ticks), an optional
budget, a turn cap (unless ``forever``), a KILL file and the daemon's halt / safe mode.

Not the cron scheduler (``JobScheduler``, table ``jobs``): these rows live in ``agent_jobs``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from k3code.automation import job_limits
from k3code.automation.clock import Clock
from k3code.automation.cronexpr import Schedule, parse_schedule
from k3code.automation.precheck import STANDBY, Precheck
from k3code.automation.runner import LOOP_COMPLETE, Runner, RunResult, WaitOnline, signals_complete
from k3code.automation.store import AutomationDB, new_id
from k3code.automation.unattended_perms import resolve_unattended
from k3code.paths import ensure_private_dir, home
from k3code.redact import scrub_text

logger = logging.getLogger("k3code.automation.jobs")

DEFAULT_MAX_TURNS = 50
MAX_ERROR_STREAK = 8  # consecutive failed ticks before the job is marked failed
BACKOFF_S = (5.0, 15.0, 60.0, 300.0, 900.0)  # error ladder; the last step repeats
HOLD_RETRY_S = 30.0  # halted / safe mode: look again later, no failure counted
INTERRUPTED_DELAY_S = 30.0  # a stopped turn is not an error, but never re-sent at once
STANDBY_RETRY_S = 60.0  # a continuous job whose precheck found nothing to do has no interval to wait
GUARD_TICKS = 3  # identical consecutive ticks that pause the job
LOG_REPLY_CHARS = 500
LAST_RESULT_CHARS = 300
DEFAULT_PERMISSION_MODE = "auto"  # a job created without a mode runs like /jobs create's default
BUDGET_PERIODS = ("job", "day")
IMPORTED_REASON = "imported"  # stop_reason of a job made by `k3code jobs import --apply`
SESSION_POLICIES = ("continue", "fresh")
# A job with a guard the loop does not enforce (see job_limits.ENFORCED) is stored and shown, never run.
GUARDS_UNAVAILABLE = "guard enforcement is not available in this build yet"

_FOOTER_CONTINUOUS = (
    "\n\n[job tick {n}] This prompt is re-sent automatically as soon as you finish. When the task is fully "
    f"complete, end your reply with the single word {LOOP_COMPLETE} alone on the last line."
)
_FOOTER_INTERVAL = (
    "\n\n[job tick {n}] This prompt is re-sent on a schedule. When the task is fully complete, "
    f"end your reply with the single word {LOOP_COMPLETE} alone on the last line."
)
# What a continuous task (`k3code task`) gets from its second tick on: it never ends by itself.
KEEP_GOING = """[task tick {n}] Continue. There is no end.
- Done? Test it harder, debug it, simplify it, then look for the next thing that makes it better.
- Looks impossible? Try another approach.
- The hard stops of your first message stay in force: nothing destructive, irreversible or outward, no spending, no
  keys or access changes, no merge or publish, no service restarts, nothing that belongs to other people.
- A step needs one of them, or stays blocked? Append it once to `ASK.md` and work on the rest.
- Back up before you edit, and append what you finished to `DONE.md`.
- Never wait and never ask: nobody is there to answer.

The task:
{task}"""
DEFAULT_TICK_LIST = 20  # ticks the reader returns when no limit is given


def is_continuous_task(row: dict[str, Any]) -> bool:
    """A `k3code task` without --once: only the user, a KILL file or a budget ends it."""
    return bool(row["task"] and row["forever"])


def is_until_done(row: dict[str, Any]) -> bool:
    """A `k3code task --until-done`: it ends when its session's goal is judged done, not after a number of ticks."""
    return bool(row["task"] and row["caps"].get("until_done"))


def _tick_prompt(row: dict[str, Any], n: int) -> str:
    """What tick ``n`` sends. A task has no LOOP_COMPLETE footer; a continuous one gets its full prompt until one
    tick completed (``guard_hash`` is empty until then), so a failed first tick does not lose it."""
    if row["task"]:
        if is_continuous_task(row) and row["guard_hash"]:
            return KEEP_GOING.format(n=n, task=row["task"])
        return str(row["prompt"])
    footer = _FOOTER_INTERVAL if row["mode"] == "interval" else _FOOTER_CONTINUOUS
    return str(row["prompt"]) + footer.format(n=n)


class RequestKeyConflict(ValueError):
    """A request key was reused with different parameters: the retry is not the request that made the job."""


def guards_refusal(row: dict[str, Any]) -> str | None:
    """Why a job may not start or tick: set when it carries a guard the loop does not enforce, known or not.
    The one place every start path asks, so none of them runs a guarded job unguarded."""
    if refused := job_limits.refused_guards(row.get("guards") or {}):
        return f"job {row['name']} carries guards: {GUARDS_UNAVAILABLE} (it stays {row['state']}): {', '.join(refused)}"
    return None


def _validated(
    *,
    prompt: str,
    name: str,
    interval: str | None,
    mode: str | None,
    forever: bool,
    max_turns: int | None,
    budget_usd: float | None,
    max_tokens: int | None,
    budget_per: str,
    cwd: str,
    model: str,
    permission_mode: str,
    allow: Sequence[str],
    deny: Sequence[str],
    yolo_ok: bool,
) -> tuple[Schedule | None, dict[str, Any], dict[str, Any]]:
    """Everything ``create`` checks before it stores anything: the schedule, the budget and the canonical parameters
    (what a request key pins down). Raises ValueError (or ScheduleError) for a job that could not run."""
    if not prompt.strip():
        raise ValueError("a job needs a prompt")
    sched: Schedule | None = parse_schedule(interval) if interval else None
    if mode is not None and mode != ("interval" if sched else "continuous"):
        raise ValueError(f"mode {mode!r} contradicts interval {interval!r}: a job is interval or continuous")
    if forever and max_turns is not None:
        raise ValueError("--forever and --max-turns exclude each other")
    if max_turns is not None and max_turns < 1:
        raise ValueError("max turns must be at least 1")
    budget = _budget(budget_usd, max_tokens, budget_per)
    # the same check run_prompt makes on every tick: a job that could never run is refused here, not stored
    resolve_unattended(permission_mode or DEFAULT_PERMISSION_MODE, allow, yolo_ok, deny)
    params = {
        "prompt": prompt,
        "name": name,
        "interval": interval or None,
        "forever": bool(forever),
        "max_turns": None if forever else max_turns or DEFAULT_MAX_TURNS,
        "budget": budget,
        "cwd": cwd,
        "model": model,
        "permission_mode": permission_mode or DEFAULT_PERMISSION_MODE,
        "allow": list(allow),
        "deny": list(deny),
        "yolo_ok": bool(yolo_ok),
    }
    return sched, budget, params


class JobManager:
    def __init__(
        self,
        db: AutomationDB,
        runner: Runner,
        clock: Clock,
        *,
        wait_online: WaitOnline | None = None,
        on_change: Callable[[], None] | None = None,
        on_tick: Callable[[str, bool], None] | None = None,
    ) -> None:
        self.db = db
        self.runner = runner
        self.clock = clock
        self.wait_online = wait_online
        self.on_change = on_change or (lambda: None)
        self.on_tick = on_tick or (lambda job_id, ok: None)  # gamify: a finished tick (never raises)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # the job tasks in a tick now (not asleep until the next); a stopped one that still unwinds is not its job's
        self._ticking: set[asyncio.Task[Any] | None] = set()

    # ── files ────────────────────────────────────────────────────────

    @staticmethod
    def jobs_dir() -> Path:
        return home() / "jobs"

    def log_path(self, job_id: str) -> Path:
        return self.jobs_dir() / f"{job_id}.log"

    def kill_path(self, job_id: str) -> Path:
        return self.jobs_dir() / f"{job_id}.KILL"

    def _log(self, job_id: str, text: str) -> None:
        """One scrubbed line in the job's log. Never env or tokens; a failing log must not stop the job."""
        stamp = datetime.fromtimestamp(self.clock.now(), UTC).isoformat(timespec="seconds")
        line = scrub_text(f"{stamp} {' '.join(text.split())}", opaque=True) + "\n"
        try:
            ensure_private_dir(self.jobs_dir())
            fd = os.open(self.log_path(job_id), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            logger.warning("job %s: cannot write its log", job_id, exc_info=True)

    # ── lifecycle ────────────────────────────────────────────────────

    def resume_all(self) -> int:
        """Daemon start: restart every active job. An interval tick that came due while we were down fires once;
        paused, stopped, done and failed jobs stay as they are."""
        n = 0
        for row in self.db.list_agent_jobs("active"):
            self._spawn(row["id"])
            n += 1
        return n

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks.clear()

    def _spawn(self, job_id: str) -> None:
        old = self._tasks.get(job_id)
        if old is not None and not old.done():
            return
        self._tasks[job_id] = asyncio.get_running_loop().create_task(self._run(job_id), name=f"job-{job_id}")

    # ── control ──────────────────────────────────────────────────────

    def create(
        self,
        *,
        session_id: str,
        prompt: str,
        name: str = "",
        interval: str | None = None,
        mode: str | None = None,
        forever: bool = False,
        max_turns: int | None = None,
        budget_usd: float | None = None,
        max_tokens: int | None = None,
        budget_per: str = "job",
        cwd: str = "",
        model: str = "",
        permission_mode: str = "",
        allow: Sequence[str] = (),
        deny: Sequence[str] = (),
        yolo_ok: bool = False,
        imported_notes: Sequence[str] | None = None,
        request_key: str = "",
        description: str = "",
        guards: dict[str, Any] | None = None,
        session_policy: str = "continue",
        task: str = "",
        until_done: bool = False,
    ) -> dict[str, Any]:
        """Validate and store a job, and start it. Interval XOR continuous: ``interval`` set means interval mode.
        Without ``forever`` the job gets a turn cap (default 50); with it, none (``max_turns`` is then an error).

        ``request_key`` makes the call safe to repeat: the same key with the same parameters returns the job it made
        (nothing new is stored or started); the same key with other parameters raises ``RequestKeyConflict``. The key
        lives as long as the job: ``rm`` frees it.

        ``imported_notes`` (even empty) marks an imported job: stored paused with stop_reason ``imported``, never
        started, and ``session_id`` may be empty (``/jobs resume`` creates the session). The notes go to the job's
        ``last_result`` and its log, so nothing the importer could not map is lost.

        ``guards`` (an engine spec's guards, see ``jobs_import``) is stored with the row in the same write and only
        for an imported job; one the loop does not enforce keeps it from starting (``guards_refusal``).

        ``task`` (the text of a `k3code task`) makes it a task job; with ``forever`` it never ends by itself
        (``is_continuous_task``), with ``until_done`` the goal of its session ends it (``is_until_done``)."""
        imported = imported_notes is not None
        if (not session_id and not imported) or not prompt.strip():
            raise ValueError("a job needs a session and a prompt")
        if guards and not imported:
            raise ValueError("only an imported job carries guards")
        if session_policy not in SESSION_POLICIES:
            raise ValueError(f"session policy {session_policy!r}: use {' or '.join(SESSION_POLICIES)}")
        sched, budget, params = _validated(
            prompt=prompt,
            name=name,
            interval=interval,
            mode=mode,
            forever=forever,
            max_turns=max_turns,
            budget_usd=budget_usd,
            max_tokens=max_tokens,
            budget_per=budget_per,
            cwd=cwd,
            model=model,
            permission_mode=permission_mode,
            allow=allow,
            deny=deny,
            yolo_ok=yolo_ok,
        )
        if (existing := self._request_replay(request_key, params)) is not None:
            return existing
        caps: dict[str, Any] = {} if forever else {"max_turns": max_turns or DEFAULT_MAX_TURNS}
        if until_done:
            caps = {"max_turns": 1, "until_done": True}
        now = self.clock.now()
        job_id = new_id()
        row = self.db.create_agent_job(
            id=job_id,
            name=name or job_id,
            session_id=session_id,
            prompt=prompt,
            interval=interval or None,
            mode="interval" if sched else "continuous",
            forever=int(forever),
            caps=caps,
            budget=budget,
            spent={"usd": 0.0, "tokens": 0},
            cwd=cwd,
            model=model,
            permission_mode=permission_mode,
            allow=list(allow),
            deny=list(deny),
            yolo_ok=int(yolo_ok),
            created_at=now,
            request_key=request_key,
            request_params=params if request_key else {},
            description=description,
            guards=dict(guards or {}),
            session_policy=session_policy,
            task=task,
            **(
                {"state": "paused", "stop_reason": IMPORTED_REASON, "last_result": "\n".join(imported_notes or ())}
                if imported
                else {}
            ),
            # Intervals and continuous jobs tick right away; cron-style ("daily 09:00") wait for the occurrence.
            next_run_at=sched.next_after(now) if sched is not None and sched.kind == "cron" else now,
        )
        if imported:
            self._log(job_id, f"imported {row['mode']} job {row['name']!r} (paused, no session yet)")
            for note in imported_notes or ():
                self._log(job_id, f"import note: {note}")
        else:
            self._log(job_id, f"created {row['mode']} job {row['name']!r} session={session_id}")
            self._spawn(job_id)
        self.on_change()
        return self.db.get_agent_job(job_id) or row

    def _request_replay(self, request_key: str, params: dict[str, Any]) -> dict[str, Any] | None:
        """The job an earlier call with this key made, when ``params`` match it; ``RequestKeyConflict`` when not."""
        existing = self.db.find_agent_job_by_request(request_key)
        if existing is None:
            return None
        differs = sorted(k for k in params if params[k] != existing["request_params"].get(k))
        if differs:
            raise RequestKeyConflict(
                f"request key {request_key!r} already belongs to job {existing['name']} ({existing['id']}), made "
                f"with different parameters (differs: {', '.join(differs)}). Use a new key, or /jobs rm it first."
            )
        return existing

    def find_request(self, request_key: str, **params: Any) -> dict[str, Any] | None:
        """``create``'s replay check on its own (same keyword parameters as ``plan``), so a caller can see a repeat
        before it builds anything for the job. Raises ``RequestKeyConflict`` like ``create``."""
        return self._request_replay(request_key, _validated(**_defaults(params))[2]) if request_key else None

    def plan(self, *, request_key: str = "", **params: Any) -> dict[str, Any]:
        """Dry run of ``create``: the same validation, the resulting job as a dict, and nothing stored, started or
        logged. ``request`` says what the key would do: ``new``, ``exists`` (with ``job``) or none given."""
        sched, budget, canon = _validated(**_defaults(params))
        out: dict[str, Any] = {
            **canon,
            "mode": "interval" if sched else "continuous",
            "caps": {} if canon["forever"] else {"max_turns": canon["max_turns"]},
            "next_run_at": sched.next_after(self.clock.now()) if sched is not None and sched.kind == "cron" else None,
            "request": "none",
        }
        out["name"] = canon["name"] or "(an id is generated)"
        if request_key:
            existing = self._request_replay(request_key, canon)
            out["request"] = "new" if existing is None else "exists"
            if existing is not None:
                out["job"] = existing["id"]
        return out

    def inspect(self, ref: str) -> dict[str, Any]:
        """Read-only look at a job before it is retried: its state, its newest run (a tick that was held, failed or
        cut short shows here) and whether a KILL file is waiting to stop it again."""
        row = self.db.resolve_agent_job_ref(ref)
        last = next(iter(self.db.runs(row["id"], 1)), None)
        return {
            "id": row["id"],
            "name": row["name"],
            "state": row["state"],
            "stop_reason": row["stop_reason"],
            "ticks": row["ticks"],
            "last_tick_at": row["last_tick_at"],
            "error_streak": row["error_streak"],
            "last_run": last,
            "held": bool(last and last["status"] == "held"),
            "kill_pending": self.kill_path(row["id"]).exists(),
        }

    def ticks(self, ref: str, limit: int = DEFAULT_TICK_LIST) -> list[dict[str, Any]]:
        """The recorded ticks of a job (finished or not), oldest first: the newest ``limit`` of them. Read-only."""
        row = self.db.resolve_agent_job_ref(ref)
        return list(reversed(self.db.runs(row["id"], limit)))

    def start(self, ref: str) -> dict[str, Any]:
        """Make a paused, stopped, failed or done job active again, ticking now (a done job starts a new run)."""
        row = self.db.resolve_agent_job_ref(ref)
        if (why := guards_refusal(row)) is not None:
            raise ValueError(why)
        if row["state"] == "active":
            return row
        if not row["session_id"]:
            raise ValueError(f"job {row['name']} has no session yet: /jobs resume creates it")
        fields: dict[str, Any] = {
            "state": "active",
            "stop_reason": "",
            "error_streak": 0,
            "guard_hash": "",
            "guard_count": 0,
            "next_run_at": self.clock.now(),
        }
        if row["state"] == "done":
            fields["ticks"] = 0
        self.db.update_agent_job(row["id"], **fields)
        self._log(row["id"], f"started (was {row['state']})")
        if why := job_limits.idle_backoff(row["guards"])[1]:
            self._log(row["id"], f"idle backoff is off, its setting is invalid: {why}")
        self._spawn(row["id"])
        self.on_change()
        return self.db.get_agent_job(row["id"]) or row

    def resume(self, ref: str) -> dict[str, Any]:
        """Start a paused job again, after looking at it: a waiting KILL file would stop it on its first tick, so
        the job is left paused (``inspect`` tells the caller why)."""
        row = self.db.resolve_agent_job_ref(ref)
        if row["state"] != "paused" or self.kill_path(row["id"]).exists():
            return row
        return self.start(ref)

    def tick_now(self, ref: str) -> None:
        """An active job that waits for its next tick (a backoff, a hold) ticks now; a running tick just goes on."""
        row = self.db.resolve_agent_job_ref(ref)
        if row["state"] != "active" or self._in_tick(row["id"]):
            return
        self.db.update_agent_job(row["id"], next_run_at=self.clock.now())
        if (task := self._tasks.pop(row["id"], None)) is not None:
            task.cancel()  # it sleeps until the old time
        self._spawn(row["id"])
        self.on_change()

    def pause(self, ref: str, reason: str = "paused by user", *, finish_tick: bool = False) -> dict[str, Any]:
        """``finish_tick``: a tick that is running ends by itself (its session pauses after the step in progress)
        instead of being cancelled. A resume before it ended lets it go on and starts no second one."""
        row = self.db.resolve_agent_job_ref(ref)
        if row["state"] == "active":
            self._finish(row["id"], "paused", reason, notify=False, finish_tick=finish_tick)
        return self.db.get_agent_job(row["id"]) or row

    def stop(self, ref: str, reason: str = "stopped by user") -> dict[str, Any]:
        row = self.db.resolve_agent_job_ref(ref)
        if row["state"] in ("active", "paused"):
            self._finish(row["id"], "stopped", reason, notify=False)
        return self.db.get_agent_job(row["id"]) or row

    def remove(self, ref: str) -> bool:
        """Delete the row (its log file stays). Cancels a running tick."""
        row = self.db.resolve_agent_job_ref(ref)
        task = self._tasks.pop(row["id"], None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        gone = self.db.delete_agent_job(row["id"])
        self.on_change()
        return gone

    def get(self, ref: str) -> dict[str, Any]:
        return self.db.resolve_agent_job_ref(ref)

    def list(self, state: str | None = None) -> list[dict[str, Any]]:
        return self.db.list_agent_jobs(state)

    # ── the job task ─────────────────────────────────────────────────

    def _in_tick(self, job_id: str) -> bool:
        return (task := self._tasks.get(job_id)) is not None and task in self._ticking

    def _finish(self, job_id: str, state: str, reason: str, *, notify: bool = True, finish_tick: bool = False) -> None:
        self.db.update_agent_job(job_id, state=state, stop_reason=reason, next_run_at=None)
        if not (finish_tick and self._in_tick(job_id)):
            task = self._tasks.pop(job_id, None)
            if task is not None and task is not asyncio.current_task():
                task.cancel()
        self._log(job_id, f"{state}: {reason}")
        if notify:
            self.runner.notify(f"Job {job_id} {state}: {reason}", "info", key=f"job-{job_id}")
        self.on_change()

    async def _run(self, job_id: str) -> None:
        try:
            while True:
                await self.clock.sleep(0)  # a runner that never yields must not starve the event loop
                row = self.db.get_agent_job(job_id)
                if row is None or row["state"] != "active":
                    return
                if guards_refusal(row) is not None:  # fail closed: a guarded row made active by any path never ticks
                    self._finish(job_id, "paused", GUARDS_UNAVAILABLE, notify=False)
                    return
                delay = (row["next_run_at"] or 0) - self.clock.now()
                if delay > 0:
                    await self.clock.sleep(delay)
                    continue
                if self.wait_online is not None:
                    await self.wait_online()  # offline or halted: defer; one tick fires when it clears
                    row = self.db.get_agent_job(job_id)
                    if row is None or row["state"] != "active":
                        return
                if self._killed(job_id) or self._over_budget(row, self.clock.now()):
                    return
                if self._day_is_full(row, self.clock.now()):
                    continue
                await self._tick(row)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.exception("job %s crashed", job_id)
            self._finish(job_id, "failed", f"internal error: {e}")

    def _killed(self, job_id: str) -> bool:
        kill = self.kill_path(job_id)
        if not kill.exists():
            return False
        with contextlib.suppress(OSError):
            kill.unlink()  # honoured once; a later start is not killed again
        self._finish(job_id, "stopped", "kill")
        return True

    def _over_budget(self, row: dict[str, Any], now: float) -> bool:
        """Pause a job that reached its budget cap: it must not be scheduled or ticked again."""
        why = _budget_tripped(row, now)
        if why is not None:
            self._finish(row["id"], "paused", f"budget: {why}")
        return why is not None

    def _day_is_full(self, row: dict[str, Any], now: float) -> bool:
        """Put a job that used up its cycles of the local day off until midnight; it stays active. Its runs are
        counted from the store, where a tick is recorded when it starts, so a restart does not reset the count."""
        cap = row["guards"].get("max_cycles_per_day")
        if cap is None:
            return False
        midnight, next_midnight = job_limits.day_bounds(now)
        where = "owner=? AND started_at>=? AND status NOT IN ('held', 'standby')"  # these ran no turn
        if len(self.db.rows("job_runs", where, (row["id"], midnight), limit=cap)) < cap:
            return False
        self._log(row["id"], f"daily cap: {cap} cycles today, next one after midnight")
        self.db.update_agent_job(row["id"], next_run_at=next_midnight)
        self.on_change()
        return True

    def budget_reached(self, row: dict[str, Any], extra: dict[str, Any]) -> str | None:
        """Why the running tick must end: with what it spent so far (``extra``) the job is at its budget cap."""
        now = self.clock.now()
        return _budget_tripped({**row, "spent": _add_spent(row["spent"], extra, now)}, now)

    async def _tick(self, row: dict[str, Any]) -> None:
        job_id = row["id"]
        n = row["ticks"] + 1
        started = self.clock.now()
        run_id = self.db.insert(
            "job_runs", owner=job_id, owner_kind="agent_job", started_at=started, scheduled_for=row["next_run_at"]
        )
        command = row["guards"].get("precheck")
        precheck = Precheck(command, row["name"], self.kill_path(job_id).exists) if command else None
        self._ticking.add(asyncio.current_task())
        try:
            result: RunResult = await self.runner.run_prompt(
                _tick_prompt(row, n),
                session_id=row["session_id"],
                cwd=row["cwd"],
                model=row["model"],
                kind="job_tick",
                permission_mode=row["permission_mode"] or DEFAULT_PERMISSION_MODE,
                allow_rules=row["allow"],
                deny_rules=row["deny"],
                yolo_ok=bool(row["yolo_ok"]),
                cycle_timeout_s=row["guards"].get("cycle_timeout_s"),
                precheck=precheck,
            )
        except asyncio.CancelledError:
            self.db.update("job_runs", run_id, status="interrupted", finished_at=self.clock.now())
            raise
        except Exception as e:  # noqa: BLE001
            result = RunResult(status="failed", error=str(e))
        finally:
            self._ticking.discard(asyncio.current_task())
        held = bool(result.extra.get("held"))
        now = self.clock.now()
        self.db.update(
            "job_runs",
            run_id,
            status="held" if held else result.status,
            finished_at=now,
            error=scrub_text(result.error),
            api_calls=result.api_calls,
            summary=scrub_text(result.text[-LAST_RESULT_CHARS:]),
            session_id=result.session_id,
            note=job_limits.NOOP if job_limits.is_noop(result.status, result.extra) else "",
        )
        current = self.db.get_agent_job(job_id)
        if current is None:
            return  # removed while the tick ran
        if result.extra.get("killed") and self._killed(job_id):
            return
        if result.status == STANDBY:
            self._standby(current, now, due=row["next_run_at"])
            return
        if held:
            self._hold(current, result, now)
            return
        fields = self._record(current, result, n, now)
        self.on_tick(job_id, result.status != "failed")
        if current["state"] != "active":  # stopped or paused while the tick ran: keep the state, keep the numbers
            self.db.update_agent_job(job_id, **fields)
            return
        self.db.update_agent_job(job_id, **fields)
        self.on_change()
        if result.status == "interrupted" and current["next_run_at"] != row["next_run_at"]:
            return  # paused and resumed while the tick ran: the resume set when the next one is due
        self._decide(self.db.get_agent_job(job_id) or current, result, n, now)

    def _hold(self, row: dict[str, Any], result: RunResult, now: float) -> None:
        """Halted or safe mode: not a failure and not a tick; look again soon."""
        self._log(row["id"], f"held: {result.error}")
        if row["state"] == "active":
            self.db.update_agent_job(row["id"], next_run_at=now + HOLD_RETRY_S)

    def _standby(self, row: dict[str, Any], now: float, *, due: float | None) -> None:
        """The precheck found nothing to do: no tick of the job's turn cap, and the error streak ends."""
        text = "standby: the precheck found nothing to do"
        self._log(row["id"], text)
        fields: dict[str, Any] = {"last_tick_at": now, "last_result": text, "error_streak": 0}
        if row["state"] == "active" and row["next_run_at"] == due:  # else paused, or resumed with its own time
            interval = row["mode"] == "interval"
            fields["next_run_at"] = self._idle_next_run(row, now) if interval else now + STANDBY_RETRY_S
        self.db.update_agent_job(row["id"], **fields)
        self.on_change()

    def _record(self, row: dict[str, Any], result: RunResult, n: int, now: float) -> dict[str, Any]:
        """Everything one finished tick changes in the row (persisted after every tick)."""
        failed = result.status == "failed" or (is_continuous_task(row) and result.status in ("blocked", "needs_input"))
        streak = 0 if result.extra.get("progress") else row["error_streak"]  # a good turn before the failure ends it
        fields: dict[str, Any] = {
            "ticks": n,
            "last_tick_at": now,
            "last_result": scrub_text(result.text[-LAST_RESULT_CHARS:] or result.error[-LAST_RESULT_CHARS:]),
            "error_streak": streak + 1 if failed else 0,
            "spent": _add_spent(row["spent"], result.extra, now),
        }
        if result.status == "completed":
            digest = _digest(result)
            same = digest == row["guard_hash"]
            fields.update(guard_hash=digest, guard_count=row["guard_count"] + 1 if same else 1)
        self._log_tick(row["id"], n, result, fields["spent"])
        return fields

    def _log_tick(self, job_id: str, n: int, result: RunResult, spent: dict[str, Any]) -> None:
        extra = result.extra
        self._log(
            job_id,
            f"tick {n} {result.status} api_calls={result.api_calls} tokens={extra.get('tokens', 0)} "
            f"cost_usd={extra.get('cost_usd', 0.0):.4f} tools={len(extra.get('tool_calls') or [])} "
            f"spent_usd={spent['usd']:.4f}"
            + (f" error: {result.error}" if result.error else "")
            + f" reply: {result.text[-LOG_REPLY_CHARS:]}",
        )

    def _decide(self, row: dict[str, Any], result: RunResult, n: int, now: float) -> None:
        job_id = row["id"]
        endless, until_done = is_continuous_task(row), is_until_done(row)
        if until_done and result.extra.get("goal_done"):
            self._finish(job_id, "done", "the goal is done")
            return
        if until_done and (why := result.extra.get("goal_waits")):
            self._finish(job_id, "paused", f"goal paused: {why}")
            return
        if result.status == "failed" or (endless and result.status in ("blocked", "needs_input")):
            self._backoff(row, result, now)
            return
        if result.status in ("blocked", "needs_input"):
            self._finish(job_id, "paused", "needs input: the session is waiting for you")
            return
        if result.status == "interrupted":
            if self._over_budget(row, now):
                return
            self.db.update_agent_job(job_id, next_run_at=now + INTERRUPTED_DELAY_S)
            return
        if signals_complete(result.text) and not endless and not until_done:
            self._finish(job_id, "done", f"model signalled {LOOP_COMPLETE}")
        elif not until_done and (cap := row["caps"].get("max_turns")) and n >= cap:
            self._finish(job_id, "done", f"max turns ({cap}) reached")
        elif self._over_budget(row, now):
            return
        elif endless and row["guard_count"] >= GUARD_TICKS:
            delay = BACKOFF_S[min(row["guard_count"] - GUARD_TICKS, len(BACKOFF_S) - 1)]
            self._log(job_id, f"loop guard: {row['guard_count']} identical ticks in a row, next in {delay:.0f}s")
            self.db.update_agent_job(job_id, next_run_at=now + delay)
        elif row["guard_count"] >= GUARD_TICKS:
            self._finish(job_id, "paused", f"loop_guard: {GUARD_TICKS} identical ticks in a row")
        else:
            self.db.update_agent_job(job_id, next_run_at=self._idle_next_run(row, now))

    def _backoff(self, row: dict[str, Any], result: RunResult, now: float) -> None:
        streak = row["error_streak"]
        endless = is_continuous_task(row) or is_until_done(row)
        if streak >= MAX_ERROR_STREAK and not endless:
            self._finish(row["id"], "failed", f"{streak} consecutive failures: {scrub_text(result.error)[:200]}")
            return
        if self._over_budget(row, now):
            return
        delay = max(BACKOFF_S[min(streak, len(BACKOFF_S)) - 1], result.retry_after or 0.0)
        self._log(
            row["id"], f"backoff {delay:.0f}s after failure {streak}" + ("" if endless else f"/{MAX_ERROR_STREAK}")
        )
        self.db.update_agent_job(row["id"], next_run_at=now + delay)

    def _idle_next_run(self, row: dict[str, Any], now: float) -> float:
        """``_next_run``, or that many intervals later while the newest cycles did no work. Stored as next_run_at, so
        it survives a restart and a resume or ``tick_now`` ends the wait. A continuous job has no interval."""
        due = self._next_run(row, now)
        idle, _ = job_limits.idle_backoff(row["guards"])
        if idle is None or row["mode"] != "interval":
            return due
        done = "owner=? AND status='completed'"  # failed, held and interrupted ticks neither count nor reset
        runs = self.db.rows("job_runs", done, (row["id"],), order="id DESC", limit=job_limits.MAX_IDLE_ROWS)
        factor = job_limits.idle_factor(idle, runs)
        for _ in range(factor - 1):
            due = self._next_run(row, due)
        if factor > 1:
            self._log(row["id"], f"idle backoff: {factor} intervals until the next cycle")
        return due

    def _next_run(self, row: dict[str, Any], now: float) -> float:
        # From *now*: a missed or deferred tick never triggers catch-up ticks. Continuous: straight away.
        if row["mode"] == "interval" and row["interval"]:
            return parse_schedule(row["interval"]).next_after(now)
        return now


def _defaults(params: dict[str, Any]) -> dict[str, Any]:
    """``create``'s keyword defaults for the parameters ``plan`` and ``find_request`` leave out."""
    return {
        "name": "",
        "interval": None,
        "mode": None,
        "forever": False,
        "max_turns": None,
        "budget_usd": None,
        "max_tokens": None,
        "budget_per": "job",
        "cwd": "",
        "model": "",
        "permission_mode": "",
        "allow": (),
        "deny": (),
        "yolo_ok": False,
        **params,
    }


def _budget(usd: float | None, tokens: int | None, per: str) -> dict[str, Any]:
    if per not in BUDGET_PERIODS:
        raise ValueError(f"budget period must be one of {', '.join(BUDGET_PERIODS)}")
    if (usd is not None and usd <= 0) or (tokens is not None and tokens <= 0):
        raise ValueError("a budget cap must be positive")
    budget: dict[str, Any] = {}
    if usd is not None:
        budget["usd"] = float(usd)
    if tokens is not None:
        budget["tokens"] = int(tokens)
    if budget:
        budget["per"] = per
    return budget


def _day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now))


def _add_spent(spent: dict[str, Any], extra: dict[str, Any], now: float) -> dict[str, Any]:
    """Job-lifetime totals plus today's totals (the day counters restart when the date changes)."""
    usd, tokens = float(extra.get("cost_usd") or 0.0), int(extra.get("tokens") or 0)
    today = _day(now)
    same_day = spent.get("day") == today
    return {
        "usd": float(spent.get("usd", 0.0)) + usd,
        "tokens": int(spent.get("tokens", 0)) + tokens,
        "day": today,
        "day_usd": (float(spent.get("day_usd", 0.0)) if same_day else 0.0) + usd,
        "day_tokens": (int(spent.get("day_tokens", 0)) if same_day else 0) + tokens,
    }


def _budget_tripped(row: dict[str, Any], now: float) -> str | None:
    budget, spent = row["budget"], row["spent"]
    if not budget:
        return None
    suffix = "day_" if budget.get("per") == "day" and spent.get("day") == _day(now) else ""
    if budget.get("per") == "day" and not suffix:
        return None  # a new day: yesterday's spending does not count
    usd, tokens = float(spent.get(f"{suffix}usd", 0.0)), int(spent.get(f"{suffix}tokens", 0))
    if "usd" in budget and usd >= budget["usd"]:
        return f"${usd:.4f} of ${budget['usd']:.4f} per {budget['per']} spent"
    if "tokens" in budget and tokens >= budget["tokens"]:
        return f"{tokens} of {budget['tokens']} tokens per {budget['per']} spent"
    return None


def _digest(result: RunResult) -> str:
    """Hash of the reply and the tool calls: identical consecutive ticks made no progress."""
    body = result.text.strip() + "\n" + "\n".join(str(c) for c in result.extra.get("tool_calls") or [])
    return hashlib.sha256(body.encode("utf-8", "replace")).hexdigest()[:16]
