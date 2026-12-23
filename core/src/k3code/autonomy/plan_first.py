"""Plan-first: scope-gate every new task, run a read-only strong-tier planning turn when warranted."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from k3code import userhooks
from k3code.agent.loop import AgentLoop
from k3code.autonomy import advisor as advisor_mod
from k3code.autonomy import autonomy_cfg, scope
from k3code.autonomy.proposals import ProposalStore, propose
from k3code.autonomy.scope import ScopeLog, ScopeVerdict
from k3code.context_budget import router_window, tool_output_chars
from k3code.permissions import PermissionMode
from k3code.permissions.state import PermissionState
from k3code.prompting import build_system_prompt, plan_base
from k3code.routing.tiers import TaskKind, Tier

logger = logging.getLogger(__name__)

PLAN_SECTIONS = ("Goal", "Steps", "Files", "Risks", "Verification", "Estimate")


def planner_permissions(perms: PermissionState) -> PermissionState:
    """The permissions of a planning turn for the session whose permissions are ``perms``: plan mode (read-only: no
    bash, no edits, no other side-effect tool, whatever a rule says), the session's roots and project, its session
    approvals (the same list, so a read approved for the session is not asked again while planning, and one approved
    while planning holds for the turn after it), and for reads outside the roots the session's own policy
    (``plan_for``): in an auto session a toolchain read runs and any other is refused with a hint, as in the turn that
    carries out the plan, instead of asking a person (engine.decide)."""
    return PermissionState(
        mode=PermissionMode.PLAN,
        cwd=perms.cwd,
        add_dirs=list(perms.add_dirs),
        session_rules=perms.session_rules,
        project_dir=perms.project_dir,
        plan_for=perms.mode,
        containment=perms.containment,
    )


PLAN_ADDENDUM = (
    "\n\nYou are in PLANNING mode: read-only. Explore the repo as needed, then call exit_plan ONCE with a "
    "plan in markdown with exactly these sections: "
    + ", ".join(f"## {s}" for s in PLAN_SECTIONS)
    + ". Estimate = rough size/time. Do not implement anything."
)


@dataclass
class GateResult:
    """What ``_run_turn`` should do next."""

    prompt: str
    proceed: bool = True
    refused: bool = False  # not proceeding because the plan was not approved: no goal may carry the task on
    verdict: ScopeVerdict | None = None
    plan: str = ""
    message: str = ""
    scope_hash: str = ""


@dataclass
class _Captured:
    plan: str = ""
    approved: bool = False
    auto: bool = False
    mode: str | None = None
    asked: int = field(default=0)


def parse_plan(text: str) -> dict[str, str]:
    """Split a markdown plan into its known sections (missing ones are simply absent)."""
    sections: dict[str, str] = {}
    current: str | None = None
    for line in text.splitlines():
        m = re.match(r"^\s*#{1,4}\s*(\w+)", line)
        if m and m.group(1).capitalize() in PLAN_SECTIONS:
            current = m.group(1).capitalize()
            sections[current] = ""
        elif current is not None:
            sections[current] += line + "\n"
    return {k: v.strip() for k, v in sections.items()}


def learning_project(session: Any) -> str:
    from k3code.learning.decisions import project_id

    return project_id(session.stored.cwd or ".")


class PlanFirst:
    """Scope gate + planning turn + proposer/advisor hooks, bound to a GatewayServer."""

    def __init__(self, server: Any) -> None:
        self.server = server
        self.proposals = ProposalStore(server._home())
        self.scope_log = ScopeLog(server._home())
        self._tasks: set[asyncio.Task[Any]] = set()

    # ── config ──

    @property
    def cfg(self) -> dict[str, Any]:
        return autonomy_cfg(self.server.config)

    def gate_applies(self, session: Any) -> bool:
        # the session's own settings: a concurrent config experiment on gate_modes reaches its treatment arm only
        from k3code.learning.optimizer import session_settings

        cfg = autonomy_cfg(session_settings(self.server.config, getattr(session, "session_id", None)))
        if session.background and not cfg["gate_unattended"]:
            return False  # unattended runs are pre-approved: nobody is there to approve a plan
        override = getattr(session, "scope_override", None)
        if override:
            return True
        return bool(cfg["plan_first"]) and session.perms.mode.value in cfg["gate_modes"]

    def advisor_applies(self, session: Any, key: str) -> bool:
        cfg = self.cfg
        return bool(cfg.get(key)) and session.perms.mode.value in cfg["advisor_modes"]

    def spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Wait for background proposer passes (tests, shutdown)."""
        while self._tasks:
            # A finished task leaves the set only when its done-callback runs. Awaiting a gather of tasks that are
            # all done already does not yield to the loop, so drop them here and yield once, or this spins forever.
            for task in [t for t in self._tasks if t.done()]:
                self._tasks.discard(task)
            pending = list(self._tasks)
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            await asyncio.sleep(0)

    # ── the gate ──

    async def mode_verdict(self, session: Any, text: str) -> ScopeVerdict:
        """The scope of ``text`` for the ultracode mode. When the prompt then runs as a normal turn, ``prepare`` reuses
        this verdict instead of asking the classifier a second time."""
        override = getattr(session, "scope_override", None)
        if override:  # /scope applies to the next task: ``prepare`` consumes it if this runs as a normal turn
            return scope.from_override(override, text)
        verdict = await self._classify(session, text)
        session.mode_verdict = (text, verdict)
        return verdict

    def drop_mode_verdict(self, session: Any) -> None:
        """The prompt went to the pipeline, not to ``prepare``: its verdict and any ``/scope`` are spent."""
        session.mode_verdict = None
        session.scope_override = None

    async def _classify(self, session: Any, text: str) -> ScopeVerdict:
        return await scope.classify(
            self.server.model_caller,
            text,
            Path(session.stored.cwd or "."),
            recent=advisor_mod.transcript_text(session.stored.messages[-6:], per_message=400),
            session_id=session.session_id,
        )

    async def prepare(self, session: Any, text: str) -> GateResult:
        cached = getattr(session, "mode_verdict", None)  # classified a moment ago for the ultracode mode
        session.mode_verdict = None
        regate = getattr(session, "regate", False)  # this goal's plan was refused: always plan and ask again
        pre = getattr(session, "preapproved_plan", None)
        # /go after /ultraplan: the plan is approved, skip the gate and let fan-out take it. Not for the goal's own
        # turn after a refusal: another task's plan approves no goal
        if pre and not (regate and getattr(session, "goal_own_turn", False)):
            from k3code.autonomy.ultra import plan_verdict

            session.preapproved_plan = None
            plan = str(pre["plan"])
            return GateResult(
                prompt=f"{text}\n\nApproved plan (follow it):\n{plan}", verdict=plan_verdict(plan), plan=plan
            )
        if not regate and not self.gate_applies(session):
            return GateResult(prompt=text)
        sid = session.session_id
        override = getattr(session, "scope_override", None)
        session.scope_override = None  # applies to the next task only
        if regate:  # high risk: no mode approves it by itself, and no plan is not a go-ahead
            verdict = replace(scope.from_override("large", text), risk="high")
        elif override:
            verdict = scope.from_override(override, text)
        elif cached is not None and cached[0] == text:
            verdict = cached[1]
        else:
            verdict = await self._classify(session, text)
        h = self.scope_log.verdict(text, verdict, sid)
        session.emit("scope.verdict", {"session_id": sid, "hash": h, **verdict.as_dict()})
        if not verdict.wants_plan:
            return GateResult(prompt=text, verdict=verdict, scope_hash=h)

        captured = await self._planning_turn(session, text, verdict)
        if not captured.approved and self._run_unplanned(session, verdict, captured):
            # The planner spent its turns exploring and never produced a plan (nobody refused one). In auto mode,
            # below high risk, the task runs directly instead of being dropped with "Plan not approved".
            logger.warning("planner produced no plan for session %s; running the task directly", sid)
            session.emit(
                "notification.show",
                {
                    "text": "The planner produced no plan; running the task directly.",
                    "level": "warning",
                    "kind": "info",
                    "key": "plan",
                },
            )
            return GateResult(prompt=text, verdict=verdict, scope_hash=h)
        if not captured.approved:
            return GateResult(
                prompt=text,
                proceed=False,
                refused=True,
                verdict=verdict,
                scope_hash=h,
                message="Plan not approved; nothing was executed. Rephrase the task or send it again.",
            )
        # no proposer pass on the plan: ``finish`` runs one after the task, when there is a result to propose from
        prompt = f"{text}\n\nApproved plan (follow it):\n{captured.plan}"
        return GateResult(prompt=prompt, verdict=verdict, plan=captured.plan, scope_hash=h)

    @staticmethod
    def _run_unplanned(session: Any, verdict: ScopeVerdict, captured: _Captured) -> bool:
        """No plan came out of the planning turn, and auto mode would have approved one: run the task directly.
        A plan somebody refused (high risk asks) stays refused."""
        return not captured.plan and session.perms.mode is PermissionMode.AUTO and verdict.risk != "high"

    # ── planning turn ──

    async def _planning_turn(self, session: Any, text: str, verdict: ScopeVerdict) -> _Captured:
        server = self.server
        sid = session.session_id
        router = server.tier_routers().get(Tier.STRONG)
        cap = _Captured()
        plan_id = f"plan-{uuid.uuid4().hex[:8]}"

        def show(status: str, **extra: Any) -> None:
            session.emit(
                "plan.show",
                {
                    "session_id": sid,
                    "plan_id": plan_id,
                    "status": status,
                    "plan": cap.plan,
                    "sections": parse_plan(cap.plan),
                    "scope": verdict.scope,
                    "risk": verdict.risk,
                    "fanout_candidate": verdict.fanout_candidate,
                    "parallelizable": verdict.parallelizable,
                    "subtasks": verdict.suggested_subtasks,
                    **extra,
                },
                importance="essential",
            )

        async def on_plan(plan: str) -> str | None:
            cap.plan = plan
            cap.asked += 1
            show("proposed")
            from k3code.learning.permrules import auto_do_allowed

            # a high-risk plan is auto-approved only in a project the user accepted it for (per-project, learned)
            auto_ok = verdict.risk != "high" or auto_do_allowed(self.cfg, learning_project(session))
            if session.perms.mode is PermissionMode.AUTO and auto_ok:
                cap.approved, cap.auto, cap.mode = True, True, "auto"
            elif session.perms.mode is PermissionMode.AUTO:
                cap.approved = await server._confirm_plan(session, plan, verdict.risk)
                cap.mode = "auto" if cap.approved else None
            else:
                cap.mode = await server._plan_callback_for(session, pause_goal=True)(plan)  # exit_plan approval flow
                cap.approved = cap.mode is not None
            if cap.approved:
                loop.interrupt()  # the planning loop must not go on to implement
                return cap.mode
            return None

        perms = planner_permissions(session.perms)
        # The same composed prompt as the session's normal loop (project memory, facts, gotchas, style, overlay), so
        # the plan follows the rules the execution turn runs under. No skills index, MCP names or advisor note: this
        # loop has none of those tools.
        base = build_system_prompt(
            plan_base(session.system_prompt),
            cwd=session.perms.cwd,
            config=server.config,
            session_meta=session.stored.meta,
            skills=False,
            advisor=False,
            session_id=session.session_id,
        )
        loop = AgentLoop(
            router,
            system_prompt=base + PLAN_ADDENDUM,
            max_turns=8,
            headless=False,
            on_event=server._on_router_event,
            cwd=session.perms.cwd,
            approval_callback=await server._approval_callback_for(session),
            plan_callback=on_plan,
            permissions=perms,
            reliability=await server._reliability_for(session),
            session=sid,
            task_kind=TaskKind.PLAN,
            tool_output_chars=tool_output_chars(server.config),
            context_window=router_window(server.config, router, server._active_model(session)),
        )
        loop.hooks = userhooks.load(session.perms.cwd, sid)  # the planner's read tools see the user's hooks too
        loop.max_turns_stop_message = False  # its last text is taken as the plan: a stop notice is not one
        session.current_kind = TaskKind.PLAN.value
        session.emit("status.update", {"kind": "status", "text": "planning", "state": "working"})
        prompt = f"Task:\n{text}\n\nScope: {verdict.scope}. Risk: {verdict.risk}. {verdict.reason}"
        if verdict.suggested_subtasks:
            mark = " (parallelizable)" if verdict.parallelizable else ""
            prompt += f"\nSuggested subtasks{mark}: " + "; ".join(verdict.suggested_subtasks)
        # The conversation so far goes in as a condensed transcript (long tool results clipped, the old part
        # summarized on the cheap tier past ``advisor_compact_chars``), not as the full message history: the planner
        # needs the context, not every byte of it.
        ctx = await advisor_mod.condensed_context(
            server.model_caller,
            session.stored.messages,
            threshold=int(self.cfg["advisor_compact_chars"]),
            session_id=sid,
        )
        if ctx:
            prompt += f"\n\nConversation so far:\n{ctx}"
        last_text = ""
        try:
            async for event in loop.run(prompt, max_tokens=server.config.max_tokens, history=[]):
                server._on_stream_event(session, event)
                msg = event.message
                if event.type == "done" and msg and msg.role == "assistant" and msg.content:
                    last_text = msg.content
            if not cap.plan and last_text.strip() and not loop.interrupted and not loop.escalation_reason:
                # the model answered with a plan but skipped exit_plan; a loop-guard or tool-error stop is not one
                await on_plan(last_text.strip())
        except Exception:  # noqa: BLE001 - the caller runs the task directly on an error: never past an unapproved plan
            if not cap.asked or cap.approved:
                raise
            logger.warning("planning ended without an approval for session %s", sid, exc_info=True)
        if not cap.approved:
            if cap.plan:
                show("rejected")
            return cap

        extra: dict[str, Any] = {"auto_approved": cap.auto}
        # a strong-tier critique is worth its call for a large/huge or high-risk plan; a medium one runs as approved
        weighty = verdict.scope in ("large", "huge") or verdict.risk == "high"
        if weighty and self.advisor_applies(session, "advisor_on_plan"):
            try:
                extra["advisor"] = await advisor_mod.advise(
                    server.model_caller,
                    f"Task: {text}\n\nPlan:\n{cap.plan}",
                    "Critique this approved plan.",
                    session_id=sid,
                    brief=True,
                    timeout=60,
                )
            except Exception:  # noqa: BLE001 - a missing critique must not stop the task
                logger.warning("advisor critique after plan failed", exc_info=True)
        show("approved", **extra)
        return cap

    # ── proposer ──

    async def propose_from(self, session: Any, context: str) -> None:
        if not self.cfg["proposals"]:
            return
        hub = getattr(self.server, "learning", None)
        project = learning_project(session)
        kw: dict[str, Any] = {}
        if hub is not None and hub.enabled:
            kw = {"ranker": hub.ranker(project), "preferences": hub.preferences(), "project": project}
        for p in await propose(self.server.model_caller, self.proposals, context, session_id=session.session_id, **kw):
            self.emit_proposal(session, p)

    def emit_proposal(self, session: Any, p: Any) -> None:
        session.emit(
            "proposal.show",
            {
                "session_id": session.session_id,
                "id": p.id,
                "kind": p.kind,
                "text": p.text,
                "action": p.action,
                "key": p.key,
            },
        )

    # ── after the task ──

    def finish(self, session: Any, result: GateResult, status: str, final_text: str, text: str) -> None:
        """Record the outcome and (when it went well) spawn the post-task proposer."""
        if result.scope_hash:
            self.scope_log.outcome(
                result.scope_hash,
                status,
                planned=bool(result.plan),
                fanout_candidate=bool(result.verdict and result.verdict.fanout_candidate),
            )
        if status == "done" and self.cfg["proposals"] and self.gate_applies(session) and final_text:
            self.spawn(self.propose_from(session, f"Task: {text}\n\nResult:\n{final_text[-3000:]}"))
