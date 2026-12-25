"""Agent loop: system prompt + messages → router → tool calls → repeat."""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import hashlib
import itertools
import logging
import os
import re
import stat
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from k3code import checkpoints, compaction, context_budget, spans
from k3code.paths import home as k3code_home
from k3code.permissions import EXIT_PLAN_TOOL, Decision, PermissionMode
from k3code.permissions.engine import home_read_only
from k3code.permissions.state import PermissionState, log_audit
from k3code.providers.types import (
    CONTINUATION_META,
    INVALID_TOOL_CALL,
    SYSTEM_CACHE_KEY,
    Message,
    StreamEvent,
    ToolCall,
    is_continuation,
    is_late_result,
    result_id,
)
from k3code.redact import scrub_text
from k3code.reliability import Reliability, ReliabilitySettings, sandbox
from k3code.reliability.journal import interrupted_result
from k3code.reliability.loopguard import (
    REPEAT_BLOCKED,
    RUN_STOP_KINDS,
    GuardOutcome,
    RepeatBlocker,
    Verdict,
)
from k3code.reliability.progress import bash_changes
from k3code.router import Router, RouterEvent
from k3code.routing.tiers import TaskKind
from k3code.toolerrors import Failure, describe_call, failure_of
from k3code.tools import (
    FILE_TOOLS,
    MAX_TOOL_RESULT_CHARS,
    SESSION_TOOLS,
    FileStamps,
    _resolve_path,
    build_registry,
    format_tool_result,
)
from k3code.tools.mcpcalls import (
    CANCELLED,
    PLACEHOLDER_META,
    UNTRUSTED_META,
    BackgroundCalls,
    StillRunning,
    UntrustedResult,
    fence_untrusted,
    is_untrusted_tool,
    late_message,
)
from k3code.tools.safe_open import Guard, file_guard, search_roots, write_beneath
from k3code.tools.validate import Normalized, invalid_arguments, normalize_arguments
from k3code.userhooks import HookOutcome, HookRunner

#: how often a turn that waits for its background calls looks for a steering message, an interrupt and a pause
BACKGROUND_POLL_S = 0.25


def _reminder(text: str) -> str:
    """Harness text sent as a user message, in the tags the system prompt says mark it as k3code's, not the user's."""
    return f"<system-reminder>\n{text}\n</system-reminder>"


CUT_OFF_CONTINUE = _reminder(
    "Your previous answer was cut off at the output token limit. Continue exactly where it stopped; "
    "do not repeat what you already wrote."
)
STALLED_CONTINUE = _reminder(
    "Your last message ended without a tool call and without a final answer. "
    "If you were about to act, call the tool now. If the task is done, give your final answer in plain text."
)
CHECKPOINT_CONTINUE = _reminder(
    "Checkpoint noted. If the task is done, repeat the final answer. If you need a decision from the user, ask for it "
    "now. Otherwise take the next concrete action you named."
)
CHECKPOINT_SKIPPED = "Not run: this step is a checkpoint without tools. Say what you learned and what you do next."
#: A word a model often starts its last line with, before an announcement as before a closing phrase
_LEAD = r"(?:now,? |next,? |first,? |ok,? |okay,? )?"
_ANNOUNCES = re.compile(_LEAD + r"(?:let me|let's|i'll|i will|i need to|i should)\b", re.I)
#: What makes the rest of a line an announced action: "let me ..." (not "let me know"), "so I'll ...", "and update ..."
_LET_ME = r"\b(?:let me(?! know\b)|let's)\b"
_THEN_I = r"(?:[.;:,]|\b(?:so|and|then|but|now|next)) +(?:i'll|i will|i need to|i should)\b"
_AND_DO = (
    r"\b(?:and|then) (?:then |now |also |just )?(?:add|apply|commit|continue|create|delete|edit|fix|implement|inspect"
    r"|look (?:at|into)|open|proceed|read|rebuild|refactor|remove|rename|replace|re-?run|restart|retry|run|search"
    r"|start|switch|update|verify|write)\b"
)
#: "first" or "by reading ..." says how the thing will be done: a step, not a remark
_HOW = r"\bfirst(?: by\b|[.!]*$)|\bby (?!the\b)\w+ing\b"
#: "that" opening a clause ("add that the cache is stale"), not pointing at a thing ("add that import")
_THAT_CLAUSE = (
    r"that (?:the|this|it|there|i|we|you|your|my|our|they|its|these|those|a|an|no|not|all|both|some|any|nothing)\b"
)
#: Openings that _ANNOUNCES also matches but that close a finished answer (an offer, a wait for the user, a remark),
#: each with what later in the line makes it an announced action after all. The first opening that matches decides.
_CLOSES = tuple(
    (re.compile(_LEAD + opening, re.I), re.compile(acts, re.I))
    for opening, acts in (
        # up to the user: "let me know ..., and I'll add it" is still an offer
        (
            r"(?:let me know\b|(?:i'll|i will) (?:be (?:happy|glad|here)\b|stop here\b|wait (?:for|until) you))",
            _LET_ME,
        ),
        # a verb inside a that-clause is part of the remark ("mention that you can install it and run the tests")
        (
            r"(?:i need to know\b|(?:i should|i need to) (?:also |just )?"
            rf"(?:(?:note|mention|point out|stress) that\b|(?:add|clarify) {_THAT_CLAUSE}))",
            rf"{_LET_ME}|{_THEN_I}",
        ),
        (
            r"(?:(?:i should|i need to) (?:also |just )?(?:note|mention|point out|clarify|stress)\b"
            r"|(?:i'll|i will) leave\b)",
            rf"{_LET_ME}|{_THEN_I}|{_AND_DO}|{_HOW}",
        ),
    )
)


def _closes(line: str) -> bool:
    """``line`` closes a finished answer: it opens like an offer or a remark and announces no action after that."""
    for opening, acts in _CLOSES:
        if m := opening.match(line):
            return not acts.search(line, m.end())
    return False


def looks_stalled(text: str | None) -> bool:
    """True for a reply that is not a finished answer: empty, a tool call written as text, or one that ends by
    announcing an action ("Let me check ..."). A local model often stops there; the nudge asks it to go on
    (``nudge_stalled_turns``)."""
    t = (text or "").strip()
    if not t:
        return True
    if t.startswith("{") and '"name"' in t[:40]:
        return True
    last = t.splitlines()[-1].strip().replace("\u2019", "'")
    return t.endswith(":") or bool(_ANNOUNCES.match(last) and not _closes(last))


GUARD_SKIPPED = "Not run: the loop guard stopped the turn before this call."
NOT_RUN = (GUARD_SKIPPED, CHECKPOINT_SKIPPED)
#: ``Message.meta`` of the loop guard's run-level notes (refusal, output cap): they never hold back a repeat reminder
RUN_NOTE_META: dict[str, Any] = {"loop_guard": "run"}
CUT_OFF_CALL = (
    "Your reply hit the output token limit before this call's arguments were complete, so it did not run. "
    "Re-send it; split large content (a long file, a big edit) into several smaller calls."
)
UNATTENDED_BWRAP_REFUSAL = (
    f"bubblewrap is unusable here: unattended bash is refused; see /doctor, {sandbox.OFF_SWITCH_HINT}"
)
#: Follows a refusal of unattended bash only when the cwd itself is the refused root (adding a dir never fixes that).
PROJECT_ROOT_HINT = (
    "Unattended work needs a project directory as its root: start it there; read, glob and grep still work here"
)
#: Heads the deny a permission check that raised gives (fail closed: never a crash of the turn, never an allow)
PERMISSION_CHECK_FAILED = "Permission check failed"

logger = logging.getLogger(__name__)


# A continued (``k3code term``) transcript is cut to about this many characters before the next call.
CONTINUE_MAX_CHARS = 400_000


def _cap_transcript(messages: list[Message], max_chars: int) -> list[Message]:
    """Drop the oldest whole turns until the rest fits. A cut is only made before a user message, so a tool call and
    its result stay together. The system prompt and the newest turn are always kept."""
    sizes = [len(str(m.content or "")) + sum(len(str(c.arguments)) for c in m.tool_calls or []) for m in messages]
    head = 1 if messages and messages[0].role == "system" else 0
    total = sum(sizes)
    start = head
    for i in range(head + 1, len(messages)):
        if total <= max_chars:
            break
        if messages[i].role == "user" and not is_late_result(messages[i]):  # that one comes inside a turn
            total -= sum(sizes[start:i])
            start = i
    return [*messages[:head], *messages[start:]]


@dataclass
class ApprovalResult:
    """User's answer to an approval prompt."""

    choice: str = "deny"  # once | session | always | deny
    reason: str = ""

    @property
    def allowed(self) -> bool:
        return self.choice != "deny"

    def __bool__(self) -> bool:
        return self.allowed


#: Asked when the engine says "ask": (tool, arguments, decision) → answer.
ApprovalCallback = Callable[[str, dict[str, Any], Decision], Awaitable[ApprovalResult]]
#: exit_plan: (plan text) → mode to switch to ("default"/"accept-edits"), or None if rejected.
PlanCallback = Callable[[str], Awaitable[str | None]]
#: Told about every side effect the mode auto-allowed: (tool, arguments, decision).
AutoAllowCallback = Callable[[str, dict[str, Any], Decision], None]
#: Told about every call refused without a prompt (deny rule, hardline, an ask nobody is there to answer):
#: (tool, arguments, decision).
DeniedCallback = Callable[[str, dict[str, Any], Decision], None]

#: Valid tool names listed in an "Unknown tool" error.
_UNKNOWN_TOOL_LIST = 30
#: Starts a sub-agent (subagents.tools): several in one reply run together, see _batch_kind.
TASK_TOOL = "task"
#: The most calls of one reply that run at once; a longer run of parallel-safe calls is split.
MAX_PARALLEL_CALLS = 8
#: The note after a call refused for its shape (unknown tool, invalid block or arguments), not for an execution error.
RETRY_HINT = "The previous tool call was malformed: {error} Fix the call and retry once; do not repeat the same call."

#: Cap for AgentLoop._notes (decision-model notes): one entry per elided result; past the cap the
#: stalest-by-last-access is evicted (see _notes_at).
_NOTES_MAX = 50


class AgentLoop:
    """Runs the conversation loop with tool execution."""

    def __init__(
        self,
        router: Router,
        *,
        system_prompt: str,
        max_turns: int = 0,
        nudge_stalled: int = 0,
        permission_mode: str = "ask",
        headless: bool = True,
        on_event: Callable[[RouterEvent], None] | None = None,
        on_text_delta: Callable[[str], Awaitable[None]] | None = None,
        cwd: Path | None = None,
        approval_callback: ApprovalCallback | None = None,
        reliability: Reliability | ReliabilitySettings | None = None,
        session: str = "default",
        plan_callback: PlanCallback | None = None,
        on_auto_allow: AutoAllowCallback | None = None,
        on_denied: DeniedCallback | None = None,
        permissions: PermissionState | None = None,
        background: bool = False,
        unattended: bool = False,
        unattended_network: bool = False,
        task_kind: str = "interactive_turn",
        max_tool_errors: int = 0,
        tool_output_chars: int | None = None,
        context_window: int | None = None,
    ) -> None:
        self.router = router
        #: the session this loop runs for: background bash jobs are filed under it
        self.session_id = session
        #: Tokens the model takes; past ELIDE_AT_RATIO of it, old tool results are elided from requests (None = never)
        self.context_window = context_window
        #: Per run(): tool results elided from requests so far (they stay elided), results an "unchanged" read points
        #: at (never elided), and successful reads by (path, mtime, size, range) → (step, tool call id).
        self._elided: set[str] = set()
        self._pinned: set[str] = set()
        #: Per run(): what the decision model said is still worth knowing of an elided result (tool call id → note)
        self._notes: dict[str, str] = {}
        #: Per run(): last self._step at which a note was written or rendered (LRU clock for _notes).
        self._notes_at: dict[str, int] = {}
        #: The decision model (k3code.context_select), when one is configured: (request, candidates) → {tool call id:
        #: "keep" | note}. It is asked before a batch of old results is elided; None = plain elision.
        self.decide_context: Callable[[list[Message], list[Message]], Awaitable[dict[str, str]]] | None = None
        #: Auto mode's permission classifier (k3code.permissions.classifier), when one is configured: (call, history,
        #: cwd=, interactive=) → verdict on a call only auto mode allowed. None = auto mode allows it, as before.
        self.classify_call: Callable[..., Awaitable[Any]] | None = None
        #: share of the context window past which old tool results are elided
        self.elide_at_ratio = context_budget.ELIDE_AT_RATIO
        #: real tokens per estimated token, learned from the provider's reports; the gateway shares a session's own
        self.calibration = context_budget.TokenCalibration()
        self._last_estimate = 0  # estimated size of the request last sent (paired with the provider's count of it)
        self._max_tokens = 8192
        self._reads: dict[tuple[Any, ...], tuple[int, str, int, int, int]] = {}  # (step, call id, first, last, wanted)
        self._step = 0
        #: What this loop's model has seen of each file; write and edit refuse one it has not, or that changed since.
        #: Kept across run()s; the gateway hands every loop of a session the session's own (turns and tiers share it).
        self.file_stamps = FileStamps()
        #: M1: how much of one tool result the model is sent (the transcript keeps all of it); None = the default
        self.tool_output_chars = tool_output_chars
        #: M4a: what this loop is for (routes to a tier; tagged on usage rows).
        self.task_kind = task_kind
        #: Stop the loop once this many tool calls in a row failed (0 = never); see escalation_reason.
        self.max_tool_errors = max_tool_errors
        self._tool_errors = 0
        self._malformed: set[str] = set()  # ids of calls refused for their shape (see _execute_tool): one retry hint
        self._truncated: set[str] = set()  # ids of tool calls cut off by the output limit: never executed
        self._continuations = 0  # "continue" nudges after a text answer cut off by the output limit
        #: "continue" nudges allowed per run when a turn ends empty or announcing an action (0 = off)
        self.nudge_stalled = nudge_stalled
        self._nudges = 0
        #: the consecutive failed calls behind _tool_errors: (call, first error line), listed when the turn stops
        self._failed: list[tuple[str, str]] = []
        #: end a tool-error stop with an assistant message listing the failures (off when a higher tier continues)
        self.tool_error_stop_message = True
        #: called after every tool call with (call, result, failure or None, reply=): the gateway's learning hub
        #: records tool errors with it. ``reply`` is one object per model reply, shared by the calls it asked for
        #: together. A string it returns is a lesson for the failure, sent after the step's tool results.
        self.on_tool_outcome: Callable[..., str | None] | None = None
        #: (tool, signature) pairs whose lesson was already sent this run: one reminder per signature per turn
        self._learned: set[tuple[str, str]] = set()
        #: Set when the loop stopped before the task was done: "tool_errors" | "loop_guard" (the attempt looks stuck)
        #: or "max_turns" (the configured cap on model calls was reached).
        self.escalation_reason: str | None = None
        self._denied: dict[str, str] = {}  # see run()
        #: set by the gateway on the loop that re-runs a stalled task one tier up: it keeps the run-level guard counts
        self.continues_run = False
        #: several `task` calls of one reply run at once (see _batch_kind); off in a sub-agent's loop: its own
        #: children take no session slot, so they run one after another
        self.parallel_tasks = True
        #: ``mcp.background_after_s``: a read-only MCP call of a trusted server that runs longer than this goes on in
        #: the background and its result joins the conversation later (see _call); 0 = every call is waited for
        self.background_after_s = 0.0
        self._background_calls = BackgroundCalls()
        #: tool-call id -> set once the call's intent is journaled (approved, about to be sent): see _call
        self._sent: dict[str, asyncio.Event] = {}
        self._guard_stop: GuardOutcome | None = None
        self._bash_before: dict[str, tuple[int, str, str, dict[Path, str]]] = {}  # see run()
        self._checkpoint = ""  # see run()
        self.system_prompt = system_prompt
        #: Model calls one run() may make; 0 (the default) = no cap: a task runs until the model answers without a
        #: tool call. A cap that is reached ends the run with a message saying so (it used to end silently).
        self.max_turns = max_turns
        #: end a max_turns stop with an assistant message (off for the planning loop, whose last text is the plan)
        self.max_turns_stop_message = True
        #: ``-p --max-tool-repetitions``: the N-th identical tool call in a row is not run (see RepeatBlocker); 0 = off
        self.max_tool_repetitions = 0
        self._repeats = RepeatBlocker()
        self._repeat_blocked: set[str] = set()  # ids of the current step's calls the repeat blocker held back
        self.cwd = cwd or Path.cwd()
        self.permissions = permissions or PermissionState(mode=PermissionMode(permission_mode), cwd=self.cwd)
        self.plan_callback = plan_callback
        self.on_auto_allow = on_auto_allow
        self.on_denied = on_denied
        self.headless = headless
        #: Background/cron/loop sessions run bash sandboxed (like auto/yolo mode).
        self.background = background
        #: No human is watching this run (goal continuation, sub-agent): bash is sandboxed whatever the mode.
        self.unattended = unattended
        #: Unattended bash keeps the network only when configured (``autonomy.unattended_network``).
        self.unattended_network = unattended_network
        self._sandbox_warned = False
        #: called (on the event loop, once per loop) when an interactive auto/yolo bash runs or asks to run without the
        #: sandbox because bwrap is unusable here; the gateway shows the session a notice
        self.on_unsandboxed: Callable[[], None] | None = None
        self._unsandboxed_told = False
        #: called once per loop, at the start of a run, when an interactive session's cwd is $HOME
        self.on_home_started: Callable[[], None] | None = None
        self._home_told = False
        self.on_event = on_event
        #: True while the on_event sink keeps failing: the first failure warns, repeats stay at debug (#495)
        self._event_sink_failing = False
        self.on_text_delta = on_text_delta
        #: called when a retry makes the streamed text so far void (the consumer clears its copy)
        self.on_text_reset: Callable[[], Awaitable[None]] | None = None
        #: called when the assistant's tool call joined the conversation, before the tool runs (the gateway persists)
        self.on_checkpoint: Callable[[], None] | None = None
        #: the gateway's turn: write/edit keep what a file held before they change it, for /undo (k3code.checkpoints)
        self.checkpoint: checkpoints.Turn | None = None
        #: awaited once the user's prompt joined the conversation, before the first model call (the gateway persists)
        self.on_turn_start: Callable[[], Awaitable[None]] | None = None
        #: returns user messages typed mid-turn (session.steer); they join the conversation before the next model call
        self.take_steer: Callable[[], list[str]] | None = None
        #: called before each model request is built, in the run's own task (ACP: follow a changed model or effort)
        self.before_request: Callable[[], None] | None = None
        #: true once the user paused the session: the run ends before its next model call, every tool call answered
        self.pause_requested: Callable[[], bool] | None = None
        self.approval_callback = approval_callback
        #: the user's PreToolUse/PostToolUse hooks (k3code.userhooks); None = none
        self.hooks: HookRunner | None = None
        self.tools = build_registry()
        self._interrupt = asyncio.Event()
        #: Conversation messages of the most recent run(), in order (system first).
        #: The gateway persists these after each turn.
        self.turn_messages: list[Message] = []
        # M2: reliability stack; on by default, off via ReliabilitySettings(enabled=False).
        # Journal writes to $K3CODE_HOME unless the passed bundle set another home. Read at call time: a module
        # constant would freeze the import-time home (the real ~/.k3code under test imports).
        if reliability is None:
            reliability = Reliability.from_settings(None, session=session, home=k3code_home())
        elif isinstance(reliability, ReliabilitySettings):
            reliability = Reliability.from_settings(reliability, session=session, home=k3code_home())
        self.reliability = reliability
        self.reliability.attach_router(router)
        self.reliability.events.add(self._forward_reliability_event, key="loop")

    @property
    def permission_mode(self) -> PermissionMode:
        return self.permissions.mode

    @permission_mode.setter
    def permission_mode(self, mode: PermissionMode | str) -> None:
        self.permissions.mode = PermissionMode(mode)

    def tool_specs(self) -> list[Any]:
        """Tool specs for the model; ``exit_plan`` is only offered in plan mode."""
        plan = self.permissions.mode == PermissionMode.PLAN
        return [s for s in self.tools.specs() if plan or s.name != EXIT_PLAN_TOOL]

    def interrupt(self) -> None:
        """Request cancellation of the running turn (checked between steps and between streamed events)."""
        self._interrupt.set()

    def reset_interrupt(self) -> None:
        self._interrupt.clear()

    @property
    def interrupted(self) -> bool:
        return self._interrupt.is_set()

    def _forward_reliability_event(self, event: Any) -> None:
        """M2: forward reliability.* / net.state events through the loop's on_event."""
        if self.on_event is not None:
            try:
                self.on_event(event)  # type: ignore[arg-type]
                self._event_sink_failing = False
            except Exception:
                # #495: visible at the default level; a permanently broken sink warns once, not per event
                level = logging.DEBUG if self._event_sink_failing else logging.WARNING
                self._event_sink_failing = True
                logger.log(
                    level,
                    "reliability event sink failed for %s; the event was dropped",
                    getattr(event, "kind", type(event).__name__),
                    exc_info=True,
                )

    async def run(
        self,
        user_prompt: str,
        *,
        model: str | None = None,
        max_tokens: int = 8192,
        temperature: float | None = None,
        history: list[Message] | None = None,
        resume: bool = False,
        continue_session: bool = False,
        prompt_meta: dict[str, Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Run the agent loop, yielding stream events.

        ``history`` is prior conversation messages (no system entry); when given,
        the loop continues that conversation instead of starting fresh. ``prompt_meta``: the harness's notes on the
        prompt's message (``Message.meta``; a goal continuation's).

        ``continue_session`` (``k3code term run``) continues the session's saved transcript with ``user_prompt``: a
        call left open by a Ctrl-C or a crash is closed as interrupted, never run, and a clean finish keeps the
        transcript for the next call. ``resume`` is crash recovery: it re-runs the open calls instead.
        """
        events = self._run(
            user_prompt,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            history=history,
            resume=resume,
            continue_session=continue_session,
            prompt_meta=prompt_meta,
        )
        try:
            async with contextlib.aclosing(events):
                async for event in events:
                    yield event
        finally:
            self.cancel_background_calls()  # however the run ended, no call outlives it

    async def _run(
        self,
        user_prompt: str,
        *,
        model: str | None,
        max_tokens: int,
        temperature: float | None,
        history: list[Message] | None,
        resume: bool,
        continue_session: bool,
        prompt_meta: dict[str, Any] | None,
    ) -> AsyncGenerator[StreamEvent]:
        # The reliability bundle is shared per session; bind its retry wrapper to *this* loop's router
        # (another loop on a different tier may have attached its own since construction).
        self.reliability.attach_router(self.router)
        # a goal's continuation turn keeps the guard's run-level counts; a prompt the user sent starts them afresh
        # (and so does a tier climb's re-run of the same task, ``continues_run``); so does a /goal resume (RESUME_META)
        continuation = is_continuation(prompt_meta) and not (prompt_meta or {}).get("resumed")
        self.reliability.begin_turn(fresh=not (continuation or self.continues_run))
        #: tool-call id -> refusal reason of the calls the permission policy refused in the current step
        self._denied: dict[str, str] = {}
        #: a loop-guard STOP met while the step's tool results were still coming in: applied once they are all in
        self._guard_stop: GuardOutcome | None = None
        self._checkpoint = (
            ""  # the guard's request for a no-tools checkpoint step, sent when this step's results are in
        )
        self._in_checkpoint = False  # the model call answers that request: no tool runs in it
        #: per bash call that ran: its start (wall clock), command and cwd, and the marks of the files it names
        self._bash_before = {}
        self._repeats, self._repeat_blocked = RepeatBlocker(self.max_tool_repetitions), set()
        self._tell_home_started()
        self._elided, self._pinned, self._reads, self._step, self._learned = set(), set(), {}, 0, set()
        self._max_tokens = max_tokens
        self._notes, self._notes_at = {}, {}
        # an earlier run's failed calls must not count toward (or be listed in) this run's tool-error stop
        self._tool_errors, self._failed, self._truncated, self._continuations = 0, [], set(), 0
        self._nudges = 0
        self.escalation_reason = None  # the REPL reuses one loop: a stop in an earlier run is not this run's
        messages: list[Message] = [
            Message(role="system", content=self.system_prompt, meta=self._system_meta()),
            *(history or []),
            Message(role="user", content=user_prompt, meta=prompt_meta),
        ]
        # The same list object the loop keeps appending to: a cancelled or crashed turn can still be persisted
        # (turn_messages used to be assigned only when a step finished, so /stop or SIGTERM lost the whole turn).
        self.turn_messages = messages
        if resume or continue_session:
            # M2: continue a crashed session from its persisted transcript.
            saved = self.reliability.load_transcript()
            if saved:
                messages = saved
                if continue_session:  # a fresh system prompt: the cwd and project rules may have changed since
                    system = Message(role="system", content=self.system_prompt, meta=self._system_meta())
                    messages = [system, *(messages[1:] if messages[0].role == "system" else messages)]
                answered = {m.tool_call_id for m in messages if m.role == "tool"}
                last = messages[-1]
                if continue_session:  # a Ctrl-C between two results of one step leaves a tool message last
                    last = next((m for m in reversed(messages) if m.role != "tool"), last)
                open_calls = [c for c in last.tool_calls if c.id not in answered] if last.role == "assistant" else []
                for tc in open_calls:
                    # Side-effect tools with an intent but no done are NOT re-run.
                    if continue_session:
                        result = interrupted_result(tc.name)  # the user moved on: never re-run a stale call
                    else:
                        result = self.reliability.interrupted_for(tc) or await self._execute_tool(tc)
                    tool_msg = self._tool_message(tc, result)
                    messages.append(tool_msg)
                    yield StreamEvent(type="done", message=tool_msg)
                if continue_session or (not open_calls and last.role != "tool"):
                    messages.append(Message(role="user", content=user_prompt))
                if continue_session:
                    messages = _cap_transcript(messages, CONTINUE_MAX_CHARS)
                self.turn_messages = messages  # the resumed transcript replaced the list
        _close_placeholders(messages)  # of a run that died with calls in the background
        self.reliability.save_transcript(messages)
        if self.on_turn_start:
            await self.on_turn_start()  # the prompt is on disk before a slow first answer: a dropped terminal keeps it

        waits = 0  # replies that only waited for background calls: free, as the wait inside a foreground call is
        for turn in itertools.count():
            if 0 < self.max_turns <= turn - waits:
                # the last call's result belongs in the history the user continues from, as any other call's does
                await self._wait_for_background()
                if self.interrupted or (self._background_calls.pending and self._pausing()):
                    return
                if (stop_events := self._deliver_late(messages)) is not None:
                    for stop_event in stop_events:
                        yield stop_event
                    return
                break
            if self.interrupted:
                logger.info("Turn %d interrupted before start", turn + 1)
                return
            if self._pausing():
                logger.info("Paused before turn %d", turn + 1)
                return
            logger.info("Turn %d%s", turn + 1, f"/{self.max_turns}" if self.max_turns > 0 else "")
            self._drain_steer(messages)
            # not into a checkpoint: its request stays what the model answers, and the results come right after it
            if not self._in_checkpoint:
                if (stop_events := self._deliver_late(messages)) is not None:
                    for stop_event in stop_events:
                        yield stop_event
                    return
                self._begin_checkpoint(messages)
            # M2: disk guard + budget check before starting new work.
            self._check_disk_guard()
            self._check_budgets("turn start")
            # M2: the stream goes through persistent retry (pause/park/resume). The model gets head+tail clips of
            # long tool results; ``messages`` (transcript, session, gateway) keeps every full result.
            if self.before_request is not None:
                self.before_request()
            specs = self.tool_specs()
            request_messages = await self._request_messages(messages, specs)
            spans.mark("context_built", session=self.session_id, turn=turn, estimated_tokens=self._last_estimate)
            stream = self.reliability.stream(
                self.router,
                request_messages,
                specs,
                model=model,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            # one span per request: the first is request_sent, every later one follows a tool batch
            spans.mark(
                "next_request_sent" if turn else "request_sent",
                session=self.session_id,
                turn=turn,
                messages=len(request_messages),
            )

            tool_calls: list[ToolCall] = []
            final_message: Message | None = None
            text_parts: list[str] = []
            cut_note = ""  # the loop guard's output-cap note for this step, if any
            first_event = True
            first_token = False

            async for event in stream:
                if first_event:
                    first_event = False
                    spans.mark("first_byte", session=self.session_id, turn=turn, kind=event.type)
                if self.interrupted and final_message is None:
                    break  # /stop while the model is still answering: stop reading (and paying for) the rest
                if event.type == "text_delta" and event.text:
                    text_parts.append(event.text)
                    if self.on_text_delta:
                        await self.on_text_delta(event.text)
                    if not first_token:
                        first_token = True
                        spans.mark("first_token_rendered", session=self.session_id, turn=turn)
                elif event.type == "reset":
                    # the router is retrying after partial output: forget what this attempt streamed
                    text_parts.clear()
                    tool_calls.clear()
                    if self.on_text_reset:
                        await self.on_text_reset()
                elif event.type == "tool_call" and event.tool_call:
                    # Some providers may emit per-call events incrementally as they're
                    # parsed off the stream; both real providers (openai_compat,
                    # anthropic) currently don't — they only attach the fully-parsed
                    # list to the final "done" message below, which is the
                    # authoritative source. Accumulate here too in case a future/
                    # other provider relies on this instead.
                    tool_calls.append(event.tool_call)
                elif event.type == "done" and event.message:
                    final_message = event.message
                    # M2: usage accounting + budget check from every completion.
                    self._record_usage(event)
                    self._check_budgets("after model completion")
                yield event

            if final_message is None and self.interrupted:
                aclose = getattr(stream, "aclose", None)
                if aclose is not None:
                    try:
                        await aclose()  # closes the HTTP response: the provider stops generating
                    except Exception:
                        logger.debug("closing the interrupted stream failed", exc_info=True)
            if final_message:
                messages.append(final_message)
                self.reliability.save_transcript(messages)
                cut = final_message.stop_reason == "max_tokens"
                # a call cut off mid-arguments is answered with an error instead of running half-parsed input
                self._truncated = (
                    {c.id for c in final_message.tool_calls if "_unparsed" in c.arguments} if cut else set()
                )
                if final_message.tool_calls and self.on_checkpoint:
                    self.on_checkpoint()  # the tool call is about to run (maybe for an hour): persist what exists
                # loop guard on replies that keep running to the output cap (degenerate output): a note, then a stop
                cut_guard = self.reliability.observe_cut(cut)
                cut_note = cut_guard.note if cut_guard is not None and cut_guard.verdict is Verdict.NOTE else ""
                # The final message's tool_calls is the authoritative list (see note
                # above); prefer it over whatever was accumulated from live events.
                if final_message.tool_calls:
                    tool_calls = final_message.tool_calls
                    if cut_guard is not None and cut_guard.verdict is Verdict.STOP:
                        self._guard_stop = cut_guard  # after the calls' results: an unanswered call is a 400
                else:
                    if cut_guard is not None and cut_guard.verdict is Verdict.STOP:
                        self.turn_messages = messages
                        for stop_event in self._stop_for_input(messages, cut_guard):
                            yield stop_event
                        return
                    if self._in_checkpoint:
                        self._in_checkpoint = False
                        if not final_message.content:
                            final_message.content = "(no reply)"  # some servers reject an empty assistant message
                        content = f"{CHECKPOINT_CONTINUE}\n{_reminder(cut_note)}" if cut_note else CHECKPOINT_CONTINUE
                        messages.append(Message(role="user", content=content, meta=dict(CONTINUATION_META)))
                        continue
                    if cut and self._continuations < 3:
                        # the answer hit the output limit: it is not finished, so ask for the rest
                        self._continuations += 1
                        logger.info("Answer cut off at max_tokens: asking the model to continue")
                        content = f"{CUT_OFF_CONTINUE}\n{_reminder(cut_note)}" if cut_note else CUT_OFF_CONTINUE
                        messages.append(Message(role="user", content=content, meta=dict(CONTINUATION_META)))
                        continue
                    reply = "".join(text_parts) or (
                        final_message.content if isinstance(final_message.content, str) else ""
                    )
                    if self._background_calls.pending:
                        # not finished: the results still on their way belong to this turn
                        if not reply.strip():
                            final_message.content = "(no reply)"  # some servers reject an empty assistant message
                        waits += 1
                        await self._wait_for_background(messages)
                        continue  # the top of the loop ends an interrupted turn and delivers what is done
                    if self._nudges < self.nudge_stalled and looks_stalled(reply):
                        # the turn ended empty or announcing an action: it is not finished, so ask the model to go on
                        self._nudges += 1
                        logger.info("Turn ended without a tool call or a final answer: asking the model to continue")
                        if not reply.strip():
                            final_message.content = "(no reply)"  # some servers reject an empty assistant message
                        messages.append(Message(role="user", content=STALLED_CONTINUE, meta=dict(CONTINUATION_META)))
                        continue
                    if self._drain_steer(messages):
                        continue  # the user steered while the model answered: answer that too, in this turn
                    logger.info("Agent finished (no tool calls)")
                    self.turn_messages = messages
                    # M2: loop guard on repeated assistant messages.
                    if self._guard_assistant("".join(text_parts), messages):
                        for stop_event in self._stop_for_input(messages):
                            yield stop_event
                    elif continue_session:
                        self.reliability.save_transcript(messages)  # the next call in this terminal continues it
                    else:
                        self.reliability.clear_transcript()
                    return
            elif self.interrupted:
                # Stream aborted without a final message (e.g. interrupt during
                # streaming): nothing more to execute.
                self.turn_messages = messages
                return

            # M2: loop guard on tool calls (corrective note once, then stop). The note is appended after the tool
            # results: a message between an assistant tool_calls message and its results is a 400 on
            # OpenAI-compatible providers.
            notes: list[Message] = (
                [Message(role="system", content=cut_note, meta=dict(RUN_NOTE_META))] if cut_note else []
            )
            stop = await self._guard_tool_calls(tool_calls, notes)
            if stop:
                for stop_event in self._stop_for_input(messages):
                    yield stop_event
                return

            # Execute the tool calls and yield their results in the model's order. Consecutive read-only calls run
            # together, and so do consecutive `task` calls (see _batches); every other call runs alone.
            retry_hinted = False  # one note per turn, whatever number of calls were malformed
            reply = object()  # tells the outcome hook which calls the model asked for before it saw any result
            for batch in self._batches(tool_calls):
                if self.interrupted:
                    logger.info("Interrupted before tool %s", batch[0].name)
                    self.turn_messages = messages
                    return
                steps = []
                for _ in batch:  # in call order, before dispatch: the "unchanged since the read at step N" pointers
                    self._step += 1
                    steps.append(self._step)
                names = ",".join(tc.name for tc in batch)
                spans.mark("tool_start", session=self.session_id, turn=turn, tools=names, calls=len(batch))
                started = time.monotonic()
                if self._in_checkpoint:
                    results = [{"error": CHECKPOINT_SKIPPED} for _ in batch]
                elif self._guard_stop is not None:  # the guard stopped the turn: the rest get a result, not a run
                    results = [{"error": GUARD_SKIPPED} for _ in batch]
                elif len(batch) == 1:
                    results = [await self._call(batch[0], steps[0])]
                else:
                    results = await self._run_batch(batch, steps, messages)
                spans.mark(
                    "tool_end",
                    session=self.session_id,
                    turn=turn,
                    tools=names,
                    calls=len(batch),
                    ms=round((time.monotonic() - started) * 1000, 3),
                )
                # every result of the batch is in the history before anything below can end the turn: a call that ran
                # and is missing there would be made again
                tool_msgs = [self._tool_message(tc, result) for tc, result in zip(batch, results, strict=True)]
                messages.extend(tool_msgs)
                # saved before the first yield: a process that dies while a result is shown must not make them again.
                # One write per batch: rewriting the whole conversation after every result made N results cost N full
                # serialisations of an ever-growing transcript
                self.reliability.save_transcript(messages)
                errors_stop = False
                for tc, result, tool_msg in zip(batch, results, tool_msgs, strict=True):
                    # Yield the tool result as a stream event
                    yield StreamEvent(type="done", message=tool_msg)
                    if isinstance(result, StillRunning):  # neither a success nor a failure yet: see _deliver_late
                        if (pending := self._background_calls.pending.get(result.call_id)) is not None:
                            pending.reply = reply
                        continue
                    failure = self._observe_result(tc, result, notes, reply)
                    if errors_stop:
                        continue  # ran beside the call that reached the limit: reported, but the stop stands
                    if result.get("error") in NOT_RUN or tc.id in self._repeat_blocked:
                        continue  # never ran: not a failed call (it must not turn the guard's stop into tool_errors)
                    if tc.id in self._malformed:
                        self._malformed.discard(tc.id)
                        if not retry_hinted:
                            retry_hinted = True
                            first = str(result.get("error", "")).split("\n", 1)[0]
                            notes.append(Message(role="system", content=RETRY_HINT.format(error=first)))
                    self._count_result(tc, result, failure)
                    if self.max_tool_errors and self._tool_errors >= self.max_tool_errors and self._guard_stop is None:
                        errors_stop = True
                if errors_stop:
                    self.escalation_reason = "tool_errors"
                    if self.tool_error_stop_message:
                        for stop_event in self._stop_for_tool_errors(messages):
                            yield stop_event
                    self.turn_messages = messages
                    self.reliability.save_transcript(messages)
                    return

            if self._guard_stop is not None:
                # a run-level loop-guard stop (refusals, wandering, output cap): every call of the step has its result
                self.turn_messages = messages
                for stop_event in self._stop_for_input(messages, self._guard_stop):
                    yield stop_event
                self.reliability.save_transcript(messages)
                return
            if self._repeats.exhausted:
                # every call of the step has its result: end the run as the max_turns cap does
                self.escalation_reason = "max_tool_repetitions"
                text = (
                    f"I stopped after {self._repeats.blocked} blocked calls: each repeated an identical tool call "
                    f"{self.max_tool_repetitions} times in a row (the `--max-tool-repetitions` cap)."
                )
                if self.on_text_delta:
                    await self.on_text_delta(text)
                stop_msg = Message(role="assistant", content=text)
                messages.append(stop_msg)
                self.turn_messages = messages
                self.reliability.save_transcript(messages)
                yield StreamEvent(type="done", message=stop_msg)
                return
            messages.extend(notes)
            self._in_checkpoint = False
            self._begin_checkpoint(messages)
            self.turn_messages = messages

        # Only a configured cap gets here. Ending as if the task were finished hid it: the gateway reported the turn
        # done and an active goal judged a half-done reply. Say so and let the gateway end the turn as needs_input.
        logger.warning("Max turns (%d) reached", self.max_turns)
        self.escalation_reason = "max_turns"
        if self.max_turns_stop_message:
            text = (
                f"I stopped after {self.max_turns} model calls: the configured `max_turns` cap ({self.max_turns}) "
                "was reached before the task was finished. Reply to continue where I left off, or raise "
                "`max_turns` in the config (0 = no limit)."
            )
            if self.on_text_delta:
                await self.on_text_delta(text)
            stop_msg = Message(role="assistant", content=text)
            messages.append(stop_msg)
            self.reliability.save_transcript(messages)
            yield StreamEvent(type="done", message=stop_msg)
        self.turn_messages = messages

    # Parallel read-only calls. Safe because a call joins a batch only if its spec says side_effect=False (it changes
    # nothing another call of the batch could observe), it is not `bash` (which can do anything whatever its spec
    # says) or exit_plan (it changes the mode and may prompt), and the permission decision of every call in the batch
    # is a plain allow (no approval prompt can overlap another). Everything else is a barrier that runs alone, in order.
    # Results are appended, journaled and observed in call order after the batch finishes, and each call carries the
    # step number it would have had when run alone.
    # `task` (start a sub-agent) is the one side-effect tool that batches, and only with other `task` calls: the model
    # fans out several sub-agents in one reply and they run at once, as many as the session's limit allows (see
    # subagents.runner.MAX_PARALLEL_TASKS); a child's own approval prompts are shown one at a time by the gateway.
    # Every MCP tool is registered side_effect=True (nothing vouches for it). One batches like a read if the user does:
    # a read-only tool of a trusted server, or any tool of a server in mcp.parallel_servers (engine.parallel_mcp). What
    # only the latter vouches for may write, so it batches with its own kind alone, never with a read.
    # The stop checks (max_tool_errors, the loop guard, an interrupt) act between batches, so the rest of a batch has
    # run when one of its calls trips a limit. That overshoot (up to MAX_PARALLEL_CALLS - 1 calls) is accepted for
    # reads; a batch of calls that may write (or of `task`) is kept too short to pass max_tool_errors (_batch_cap).
    def _batch_kind(self, tc: ToolCall) -> str | None:
        """Which calls ``tc`` may run beside: those of the same kind; None: it runs alone."""
        if tc.name in ("bash", EXIT_PLAN_TOOL) or tc.name == INVALID_TOOL_CALL:
            return None
        found = self.tools.get(tc.name)
        if found is None:
            return None
        if not found[0].side_effect:
            return "read"
        if tc.name == TASK_TOOL:
            return "task" if self.parallel_tasks else None
        return self.permissions.parallel_mcp(tc.name)

    def _batch_cap(self, kind: str | None) -> int:
        """The most calls of ``kind`` in the next batch."""
        if kind not in ("write", "task") or not self.max_tool_errors:
            return MAX_PARALLEL_CALLS
        return max(1, min(MAX_PARALLEL_CALLS, self.max_tool_errors - self._tool_errors))

    def _batches(self, tool_calls: list[ToolCall]) -> Iterator[list[ToolCall]]:
        """Split the calls of one reply into batches: runs of consecutive calls of one kind, and singletons. Lazy: each
        batch is cut after the one before it ran, so _batch_cap counts that one's errors."""
        run: list[ToolCall] = []
        run_kind: str | None = None

        def flush() -> list[list[ToolCall]]:
            calls = list(run)
            run.clear()
            together = len(calls) > 1 and all(self._plain_allow(tc) for tc in calls)
            return [calls] if together else [[tc] for tc in calls]

        for tc in tool_calls:
            kind = self._batch_kind(tc)
            if run and (kind != run_kind or len(run) >= self._batch_cap(run_kind)):
                yield from flush()
            if kind is None:
                yield [tc]
            else:
                run.append(tc)
                run_kind = kind
        yield from flush()

    async def _run_batch(
        self, batch: list[ToolCall], steps: list[int], messages: list[Message]
    ) -> list[dict[str, Any]]:
        """Run the calls of ``batch`` at once. None is left running and none is left out of ``messages``: when the turn
        is cancelled the unfinished ones are cancelled, when one raises the others finish; every call's result is then
        recorded here before the exception goes on."""
        tasks = [asyncio.create_task(self._call(tc, n)) for tc, n in zip(batch, steps, strict=True)]
        try:
            await asyncio.wait(tasks)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            try:
                await asyncio.wait(tasks)
            finally:
                self._record_cut_batch(batch, tasks, messages)
            raise
        if any(t.cancelled() or t.exception() is not None for t in tasks):
            self._record_cut_batch(batch, tasks, messages)
        return [t.result() for t in tasks]  # raises what a call raised

    def _record_cut_batch(
        self, batch: list[ToolCall], tasks: list[asyncio.Task[dict[str, Any]]], messages: list[Message]
    ) -> None:
        for tc, task in zip(batch, tasks, strict=True):
            if not task.done() or task.cancelled():
                result = interrupted_result(tc.name)
            elif (exc := task.exception()) is not None:
                result = {"error": f"Tool execution failed: {type(exc).__name__}: {exc}"}
            else:
                result = task.result()
            messages.append(self._tool_message(tc, result))
        self.reliability.save_transcript(messages)

    async def _call(self, tc: ToolCall, step: int) -> dict[str, Any]:
        """Run one call. A read-only MCP call of a trusted server that takes longer than ``background_after_s`` goes on
        in the background: its result is a :class:`StillRunning` now and a message of its own later (_deliver_late).
        Never a call that may write (mcp.parallel_servers alone): the model would go on without knowing if it did."""
        if self.background_after_s <= 0 or self.permissions.parallel_mcp(tc.name) != "read":
            return await self._execute_tool(tc, step=step)
        sent = self._sent[tc.id] = asyncio.Event()
        task = asyncio.create_task(self._execute_tool(tc, step=step))
        waiter = asyncio.create_task(sent.wait())
        try:
            # the clock starts when the call is sent: the time a person takes to approve it does not count
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            await asyncio.wait({task}, timeout=self.background_after_s)
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.wait({task})
            raise
        finally:
            waiter.cancel()
            self._sent.pop(tc.id, None)
        if not task.done() and (running := self._background_calls.add(tc, task)) is not None:
            logger.info("Tool %s goes on in the background as %s", tc.name, running.call_id)
            return running
        return await task  # done, or too many are in the background: wait for it

    def _pausing(self) -> bool:
        return self.pause_requested is not None and self.pause_requested()

    def _begin_checkpoint(self, messages: list[Message]) -> None:
        """The first wandering stop: ask for one step without tools, then the run goes on. The calls still in the
        background were asked for before it, so they are not calls without progress after it."""
        if not self._checkpoint:
            return
        messages.append(Message(role="system", content=self._checkpoint, meta=dict(RUN_NOTE_META)))
        self._checkpoint, self._in_checkpoint = "", True
        for call in self._background_calls.pending.values():
            call.counted = False

    async def _wait_for_background(self, messages: list[Message] | None = None) -> None:
        """Wait until every background call is done, the user steers, or the turn is interrupted or paused. Without
        ``messages`` (no model call follows that could answer) a steering message stays queued and does not end the
        wait."""
        while (
            not self.interrupted and not self._pausing() and not (messages is not None and self._drain_steer(messages))
        ):
            tasks = [c.task for c in self._background_calls.pending.values() if not c.task.done()]
            if not tasks:
                return
            await asyncio.wait(tasks, timeout=BACKGROUND_POLL_S, return_when=asyncio.ALL_COMPLETED)

    def _deliver_late(self, messages: list[Message]) -> list[StreamEvent] | None:
        """Append the results of the background calls that are done, each observed and counted like any other result.
        The events that end the turn when one of them trips a stop, else None."""
        done = self._background_calls.take_done()
        if not done:
            return None
        notes: list[Message] = []
        errors_stop = False
        limit = self.tool_output_chars or MAX_TOOL_RESULT_CHARS
        for late in done:
            result = late.result()
            note = result.note if isinstance(result, UntrustedResult) else ""
            text = late_message(late.id, late.call.name, str(self._stored_result(late.call, result)), limit, note)
            meta = {"late_result": late.id, "tool": late.call.name}
            messages.append(Message(role="user", content=text, meta=meta))
            failure = self._observe_result(late.call, result, notes, late.reply, counted=late.counted)
            if not errors_stop:  # as in a batch: a success after the call that reached the limit does not undo it
                self._count_result(late.call, result, failure)
                errors_stop = bool(self.max_tool_errors) and self._tool_errors >= self.max_tool_errors
        stop_events: list[StreamEvent] | None = None
        if self._guard_stop is not None:
            stop_events = list(self._stop_for_input(messages, self._guard_stop))
        elif errors_stop:
            self.escalation_reason = "tool_errors"
            stop_events = list(self._stop_for_tool_errors(messages)) if self.tool_error_stop_message else []
        else:
            messages.extend(notes)
        self.reliability.save_transcript(messages)
        return stop_events

    def cancel_background_calls(self) -> None:
        """Stop the calls still in the background and put an outcome where their placeholders are: the result of one
        that finished undelivered, else "cancelled". Safe to call again."""
        calls = {c.id: c for c in self._background_calls.cancel_all()}
        if not calls:
            return
        messages = self.turn_messages
        for i, m in enumerate(messages):
            late = calls.get((m.meta or {}).get(PLACEHOLDER_META, "")) if m.role == "tool" else None
            if late is not None:
                result = late.result() if late.task.done() else {"error": CANCELLED}
                messages[i] = self._tool_message(late.call, result)
        self.reliability.save_transcript(messages)

    def _count_result(self, tc: ToolCall, result: dict[str, Any], failure: Failure | None) -> None:
        """Count failed calls in a row (max_tool_errors); a call that worked starts the count afresh."""
        if "error" in result and "content" not in result:
            self._tool_errors += 1
            self._failed.append((describe_call(tc.name, tc.arguments), failure.first_line if failure else ""))
        else:
            self._tool_errors, self._failed = 0, []

    def _tool_message(self, tc: ToolCall, result: dict[str, Any]) -> Message:
        meta = None
        content = self._stored_result(tc, result)
        if isinstance(result, StillRunning):
            meta = {PLACEHOLDER_META: result.call_id}
        elif isinstance(result, UntrustedResult):
            meta = {UNTRUSTED_META: result.note}
            if result.note:  # after the text was cut and stored, so it is always the end of the content
                content = f"{content}{result.note}"
        return Message(role="tool", content=content, tool_call_id=tc.id, name=tc.name, meta=meta)

    def _plain_allow(self, tc: ToolCall) -> bool:
        spec = self.tools.get(tc.name)[0]
        norm = normalize_arguments(tc.name, spec.parameters, tc.arguments)  # decided as _execute_tool decides it
        if norm.error is not None or invalid_arguments(tc.name, spec.parameters, norm.args) is not None:
            return True  # answered with an error before any permission check
        decision = self._decide(tc.name, norm.args)
        if decision.action != "allow":
            return False
        # a call that may still be asked about (the classifier's no-verdict, a PreToolUse hook's `ask`) must not run
        # in a parallel batch: each would raise its own approval prompt and the screen holds one
        if decision.auto_allowed and self.classify_call is not None:
            return False
        return not (self.hooks and self.hooks.for_event("PreToolUse", tc.name))

    def _decide(self, tool: str, args: dict[str, Any]) -> Decision:
        """The permission engine's decision; a check that raises is a deny (fail closed), never a crash or an allow."""
        try:
            return self.permissions.decide(tool, args, headless=self.headless)
        except Exception as e:  # noqa: BLE001 - see the docstring
            logger.exception("permission check of %s failed", tool)
            return Decision(action="deny", message=f"{PERMISSION_CHECK_FAILED}: {type(e).__name__}: {str(e)[:200]}")

    def _audit(self, tool: str, args: dict[str, Any], action: str, source: str, reason: str | None = None) -> None:
        """One permission_audit.jsonl row for this call's outcome (state.log_audit never raises)."""
        log_audit(
            session=self.session_id,
            tool=tool,
            mode=str(getattr(getattr(self.permissions, "mode", None), "value", "")),
            action=action,
            source=source,
            reason=reason or "",
            args=args,
        )

    def _unknown_tool_error(self, name: str) -> str:
        """``Unknown tool: x.`` plus the nearest registered name and the valid ones (sorted, capped)."""
        names = sorted(self.tools.names())
        near = difflib.get_close_matches(name, names, n=1, cutoff=0.6)
        shown = ", ".join(names[:_UNKNOWN_TOOL_LIST])
        more = f", …(+{len(names) - _UNKNOWN_TOOL_LIST} more)" if len(names) > _UNKNOWN_TOOL_LIST else ""
        guess = f" Did you mean '{near[0]}'?" if near else ""
        return f"Unknown tool: {name}.{guess} Available tools: {shown}{more}"

    def _audit_deny(self, tool_call: ToolCall, args: dict[str, Any], source: str, reason: str | None) -> None:
        """Audit a call the permission policy refused and mark it for the loop guard's refusal count (a person's
        "no" at the approval prompt is not marked: they are there to steer)."""
        self._denied[tool_call.id] = reason or "denied"
        self._audit(tool_call.name, args, "deny", source, reason)

    def _stored_result(self, tool_call: ToolCall, result: dict[str, Any]) -> Any:
        """What the transcript keeps of a result: a very large one is written whole under $K3CODE_HOME and replaced by
        its head+tail and the file's path (``compaction.offload_tool_result``)."""
        return compaction.offload_tool_result(
            self.session_id or "", tool_call.id, tool_call.name, format_tool_result(result)
        )

    async def _execute_tool(self, tool_call: ToolCall, *, step: int | None = None) -> dict[str, Any]:
        """Execute a single tool call with permission checking."""
        if tool_call.id in self._repeat_blocked:
            return {"error": REPEAT_BLOCKED.format(n=self.max_tool_repetitions)}
        if tool_call.name == INVALID_TOOL_CALL:
            # The provider could not parse the model's <tool_calls> block. Nothing ran, so no permission check, hook
            # or journal intent. The error result counts as a normal failed call (tool-error counter, loop guard),
            # so a model that keeps writing invalid blocks is stopped like one that keeps failing a tool.
            reason = tool_call.arguments.get("error", "unparseable")
            began = " ".join(str(tool_call.arguments.get("body", "")).split())[:200]
            self._malformed.add(tool_call.id)
            return {
                "error": f"Your <tool_calls> block was not valid JSON ({reason}). "
                "Re-send the calls as a valid JSON array."
                + (f" Your block began: {scrub_text(began)}" if began else "")
            }
        if tool_call.id in self._truncated:
            return {"error": CUT_OFF_CALL}
        spec, handler = self.tools.get(tool_call.name) or (None, None)
        if not handler:
            self._malformed.add(tool_call.id)
            return {"error": self._unknown_tool_error(tool_call.name)}

        args = tool_call.arguments
        if tool_call.name == EXIT_PLAN_TOOL:
            return await self._exit_plan(args)
        # Aliases, path forms and string numbers repaired in one place (tools.validate), before anything decides on the
        # arguments: the schema check, the permission engine, hooks, the approval prompt and the file guards all see
        # the normalised call. tool_call.arguments (transcript, journal) keeps what the model sent.
        norm = normalize_arguments(tool_call.name, spec.parameters, args)
        if norm.error is not None:
            self._malformed.add(tool_call.id)
            return {"error": norm.error}
        args = norm.args
        # before the permission prompt: a call the handler cannot run is not worth an approval
        if (invalid := invalid_arguments(tool_call.name, spec.parameters, args)) is not None:
            self._malformed.add(tool_call.id)
            return _noted({"error": invalid}, norm)
        if tool_call.name == "bash":
            # parsing a long command line takes a while (linear, about a second per 200 KB of simple commands): off the
            # event loop, so the daemon's other sessions, its socket and heartbeats keep running meanwhile (K3NOX-691)
            decision = await asyncio.to_thread(self._decide, tool_call.name, args)
        else:
            decision = self._decide(tool_call.name, args)
        if decision.action == "deny":  # hardline and deny rules: no hook can turn these into an allow
            if self.on_denied is not None:
                self.on_denied(tool_call.name, args, decision)
            error = decision.message or f"Permission denied: {tool_call.name}"
            self._audit_deny(tool_call, args, _source(decision), error)
            return {"error": error}
        if decision.always_ask and (self.background or self.unattended):  # nobody is there to confirm it
            if self.on_denied is not None:
                self.on_denied(tool_call.name, args, decision)
            error = f"Permission denied (unattended run): {decision.message}"
            self._audit_deny(tool_call, args, _source(decision), error)
            return {"error": error}
        # Only what auto mode alone allowed goes to the classifier: it lets the call run, blocks it, or (no verdict)
        # hands it to a person, whom no hook and no mode may answer for; with nobody there it is a deny.
        verdict = None
        if decision.auto_allowed and self.classify_call is not None:
            verdict, decision = await self._classify(tool_call, args, decision)
            if verdict.action == "deny":
                self._audit_deny(tool_call, args, "classifier", verdict.reason)
                return {"error": verdict.reason}
        # before the prompt too: approving bash the sandbox refuses runs nothing (the probe runs a subprocess)
        if tool_call.name == "bash" and (refused := await asyncio.to_thread(self._unattended_refusal)) is not None:
            error = self._bash_refusal(refused)
            self._audit_deny(tool_call, args, "engine", error)
            return {"error": error}
        # the bwrap probe behind _home_rooted/_bwrap_unusable runs a subprocess: off the event loop, like _sandbox_argv
        home_rooted = tool_call.name == "bash" and await asyncio.to_thread(self._home_rooted)
        no_bwrap = tool_call.name == "bash" and not home_rooted and await asyncio.to_thread(self._bwrap_unusable)
        # A command the builtin read-only allowlist allows (never a user/project/session allow such as `python3 *`,
        # which could read all of $HOME; never one only the mode allowed: yolo has no rule, auto's conversions are
        # auto_allowed) and that is a plain, non-recursive ls/cat/grep in every part (home_read_only: the winning rule
        # of `ls; python3 x` is the builtin `ls *`) runs without a prompt in a sandbox that shows $HOME read-only with
        # the credential folders hidden and no network. It cannot write anything but /tmp.
        readonly_home = (
            home_rooted
            and decision.action == "allow"
            and not decision.auto_allowed
            and not decision.sandbox_only
            and decision.rule is not None
            and decision.rule.action == "allow"
            and decision.rule.layer == 0
            and await asyncio.to_thread(home_read_only, str(args.get("command", "")))  # parses it again: off the loop
            and sandbox.readonly_home_ok(self.cwd, self.permissions.add_dirs)
        )
        # A test/build/lint command the builtin rules allow only inside the sandbox (accept-edits and auto): it runs
        # sandboxed when the sandbox can contain it, else a person approves it (and it runs as the mode runs bash).
        contained = (
            tool_call.name == "bash"
            and decision.sandbox_only
            and decision.action == "allow"
            and await asyncio.to_thread(self._can_contain)
        )
        # Auto mode, a runner the sandbox cannot contain: the classifier judges it as it judges what auto mode allowed
        # (allow runs it on the host, block denies, no verdict asks a person). Without one, a person approves it.
        if (
            decision.sandbox_only
            and decision.action == "allow"
            and not contained
            and self.permissions.mode is PermissionMode.AUTO
            and self.classify_call is not None
        ):
            verdict, decision = await self._classify(tool_call, args, decision)
            if verdict.action == "deny":
                self._audit_deny(tool_call, args, "classifier", verdict.reason)
                return {"error": verdict.reason}
            if verdict.action == "allow":
                decision = replace(decision, sandbox_only=False)  # runs as auto runs bash here: on the host, told once
        # The classifier stands in for the missing sandbox: what it allowed runs unsandboxed (the session is told once)
        # instead of becoming a human-only ask. No classifier: those asks stay (issue #135).
        classifier_allowed = verdict is not None and verdict.action == "allow"
        # A user/project/session rule allow for every part of the command (never the builtin rules or a mode-only
        # allow) runs at $HOME as in default mode: the user chose that command, the sandbox added nothing to it.
        rule_allowed = (
            decision.action == "allow"
            and not decision.auto_allowed
            and not decision.sandbox_only
            and decision.rule is not None
            and decision.rule.action == "allow"
            and decision.user_allowed
        )
        if decision.sandbox_only and decision.action == "allow" and not contained and not home_rooted:
            off = await asyncio.to_thread(sandbox.disabled)
            if off and (self.background or self.unattended):  # nobody is there to approve running it on the host
                error = "bash refused: the sandbox is off and nobody can approve this unattended command"
                self._audit(tool_call.name, args, "deny", "sandbox", error)
                return {"error": error}
            if off:
                why = "the sandbox is off: approve to run this on the host"
            elif await asyncio.to_thread(sandbox.usable):  # bwrap works; it is the root (e.g. $HOME) it refuses
                why = (
                    "no sandbox here: approve to run it on the host, or start k3code in a project to run this sandboxed"
                )
            else:
                why = "no sandbox can contain this here (bubblewrap is unusable): approve to run it on the host"
            # no_bwrap (auto/yolo, bwrap unusable): running on the host is a human-only call, as for auto_allowed below
            decision = replace(decision, action="ask", sandbox_only=False, needs_human=no_bwrap or off, message=why)
        if (
            home_rooted
            and not readonly_home
            and self.permissions.mode is not PermissionMode.YOLO
            and not (classifier_allowed or rule_allowed)
        ):
            # The sandbox will not bind $HOME (or a parent of it) writable: that hands every command ~/.ssh and the
            # k3code home. Rather than refusing all bash, a human approves each command and it runs unsandboxed.
            # yolo is the explicit no-prompt mode, as for no_bwrap below: it keeps the engine's allow and runs
            # unsandboxed (the hardline list still applies) and the session is told once, below.
            decision = replace(
                decision,
                action="ask",
                needs_human=True,
                auto_allowed=False,
                message="no sandbox at the home directory: approve to run unsandboxed, or start k3code in a project",
            )
        elif no_bwrap:
            self._tell_unsandboxed()
            if decision.auto_allowed and not classifier_allowed:
                # Auto mode allows what the sandbox would contain. Without bwrap the command runs on the host, so a
                # human approves what only auto mode allowed (rules and the read-only allowlist still apply, as in
                # accept-edits). yolo is the explicit no-prompt mode: it runs, and the session has been told.
                decision = replace(
                    decision,
                    action="ask",
                    needs_human=True,
                    auto_allowed=False,
                    message="no sandbox here (bubblewrap is unusable): approve to run this on the host, see /doctor",
                )
        elif home_rooted and not readonly_home:
            # yolo, a classifier allow or a rule allow (the first branch took the rest) at a refused root: on the host
            self._tell_unsandboxed()
        elif (
            tool_call.name == "bash"
            and self.permissions.mode in sandbox.SANDBOXED_MODES
            and await asyncio.to_thread(sandbox.disabled)
        ):
            self._tell_unsandboxed()  # the user switched the sandbox off: bash runs on the host, said once
            if decision.auto_allowed and not classifier_allowed:
                # Same rule as no_bwrap: auto mode allows what the sandbox would contain. With the sandbox off the
                # command runs on the host, so a human approves what only auto mode allowed. yolo keeps its allow.
                if self.background or self.unattended:  # nobody is there to approve it: refuse, never wait or run
                    error = "bash refused: the sandbox is off and nobody can approve this unattended command"
                    self._audit(tool_call.name, args, "deny", "sandbox", error)
                    return {"error": error}
                decision = replace(
                    decision,
                    action="ask",
                    needs_human=True,
                    auto_allowed=False,
                    message="the sandbox is off: approve to run this on the host",
                )
        pre = await self._run_hooks("PreToolUse", tool_call.name, {"tool_input": args})
        if pre.blocked:
            error = f"Blocked by a PreToolUse hook: {pre.reason}"
            # a hook may block to advise ("read it first"): not a policy refusal, so it does not count toward deny_stop
            self._audit(tool_call.name, args, "deny", "hook", error)
            return {"error": error}
        if pre.ask and decision.action == "allow":
            # a hook asked for a person: even where the mode, a rule or the classifier would have let the call run
            decision = replace(
                decision, action="ask", auto_allowed=False, message="a PreToolUse hook asked for your approval"
            )
            verdict = None
        # a hook's "approve" answers the prompt, but never one only a human may answer
        if decision.action == "ask" and not (pre.approved and not decision.needs_human):
            if self.approval_callback is None:
                why = f": {decision.message}" if decision.message else ""
                error = f"Permission denied: {tool_call.name} requires approval (no prompter){why}"
                self._audit_deny(tool_call, args, _source(decision), error)
                return {"error": error}
            answer = await self.approval_callback(tool_call.name, args, decision)
            if not answer.allowed:
                what = _preview(tool_call.name, args)
                error = f"User denied: {what}" + (f" — {answer.reason}" if answer.reason else "")
                self._audit(tool_call.name, args, "deny", "approval", error)
                return {"error": error}
            self._audit(tool_call.name, args, "allow", "approval", f"approved ({getattr(answer, 'choice', 'once')})")
        elif decision.action == "ask":
            self._audit(tool_call.name, args, "allow", "hook", "approved by a PreToolUse hook")
        else:
            if verdict is not None:
                self._audit(tool_call.name, args, "allow", "classifier", verdict.reason)
            else:
                why = "only auto mode allowed it" if decision.auto_allowed else decision.message
                self._audit(tool_call.name, args, "allow", _source(decision), why)
            if decision.auto_allowed and self.on_auto_allow is not None:
                self.on_auto_allow(tool_call.name, args, decision)

        read_key = self._read_key(args) if tool_call.name == "read" else None
        if read_key is not None and (seen := self._reads.get(read_key)) and seen[1] not in self._elided:
            if len(seen) == 5:
                step, call_id, first, last, wanted = seen
                if last < wanted:
                    return {
                        "content": f"[lines {last + 1}-{wanted} elided since the read at step {step} "
                        f"(call {call_id}); re-read with offset={last + 1}]"
                    }
            else:
                step, call_id = seen
            self._pinned.add(call_id)  # the earlier result must stay in the requests: this one points at it
            return {
                "content": f"[unchanged since the read at step {step} (call {call_id}): same path, size and "
                "modification time; that result above still holds]"
            }
        # after the approval (the user may have saved the file while it was open), never before it: a refusal there
        # would tell the model whether a file outside the project exists without anyone being asked
        if (stale := self._stale_file(tool_call.name, args)) is not None:
            return {"error": stale}
        # M2: fsync a journal intent before the tool runs.
        self.reliability.journal_intent(tool_call, side_effect=spec.side_effect)
        if (sent := self._sent.get(tool_call.id)) is not None:
            sent.set()
        checkpoint_note = None
        try:
            if tool_call.name == "bash":
                since, command, workdir = time.time_ns(), str(args.get("command", "")), str(args.get("cwd") or ".")
                marks = await asyncio.to_thread(_marks_before, command, self.cwd or Path.cwd(), workdir)
                self._bash_before[tool_call.id] = (since, command, workdir, marks)
                # A background job outlives this call: the handler returns as soon as the job has started, so the
                # git_writable scrub below would run before the job writes anything and miss what it plants in .git
                # later. Its sandbox therefore binds the git metadata read-only whatever sandbox.git_writable says
                # (False here, None = the user's setting); a commit or a branch is a foreground command.
                background = bool(args.get("background"))
                git_writable = False if background else None
                # the bwrap probe runs a subprocess (up to 10 s): never on the event loop that serves every session
                if readonly_home:
                    argv = await asyncio.to_thread(
                        sandbox.build_argv, self.cwd, self.permissions.add_dirs, readonly_home=True
                    )
                elif contained:
                    argv = await asyncio.to_thread(self._contained_argv, git_writable=git_writable)
                else:
                    argv = (
                        None if home_rooted else await asyncio.to_thread(self._sandbox_argv, git_writable=git_writable)
                    )
                # #101: with sandbox.git_writable the .git root stays writable for git's lock files, so a command can
                # plant a commondir / worktree admin dir / config.worktree code key that the next harness git (outside
                # the sandbox) would run. Snapshot the git metadata before, undo only what the command added after.
                # (A background job has no writable .git to scrub: see above.)
                guard = (
                    await asyncio.to_thread(sandbox.snapshot_git_writable, self.cwd, self.permissions.add_dirs)
                    if argv is not None and not background and sandbox.configured_git_writable()
                    else None
                )
                try:
                    result = await handler(args, cwd=self.cwd, sandbox=argv, session_id=self.session_id)
                finally:
                    if guard is not None:
                        for note in await asyncio.to_thread(sandbox.scrub_git_writable_changes, guard):
                            logger.warning("sandbox: %s", note)
            elif tool_call.name in SESSION_TOOLS:  # background jobs belong to the session that started them
                result = await handler(args, cwd=self.cwd, session_id=self.session_id)
            else:
                # what write/edit is about to change, kept for /undo once the change is made
                prior = None
                if (
                    self.checkpoint is not None
                    and self.permissions.containment is None  # a guarded job's files are not read by name here
                    and tool_call.name in FILE_TOOLS
                    and (target := self._tool_path(args)) is not None
                ):
                    prior = await asyncio.to_thread(checkpoints.capture, target)
                # grep and glob judge a search outside the roots by the session's roots (see search_withheld)
                roots = [str(self.cwd), *self.permissions.add_dirs]
                # a guarded job's write/edit open its clone component by component, never a link (safe_open)
                job = self.permissions.containment
                with (
                    file_guard(self._file_guard(tool_call.name, args, decision)),
                    search_roots(roots),
                    write_beneath(job.clone if job is not None else None),
                ):
                    result = await handler(args, cwd=self.cwd)
                if prior is not None and self.checkpoint is not None and result.get("ok"):
                    checkpoint_note = await asyncio.to_thread(self.checkpoint.record, prior)
        except sandbox.SandboxRefused as exc:  # raised before the handler: nothing was spawned
            result = {"error": self._bash_refusal(exc)}
        except Exception as e:
            logger.exception("Tool %s failed", tool_call.name)
            result = {"error": f"Tool execution failed: {type(e).__name__}: {e}"}
        result = _noted(result, norm)
        # M2: completion digest, so resume knows this call finished.
        self.reliability.journal_done(tool_call.id, result)
        if read_key is not None and "first" in result:
            try:
                self._reads[read_key] = (
                    self._step if step is None else step,
                    tool_call.id,
                    int(result["first"]),
                    int(result["last"]),
                    int(result.get("wanted_last", result["last"])),
                )
            except (KeyError, TypeError, ValueError):
                self._reads[read_key] = (self._step if step is None else step, tool_call.id, 0, 0, 0)
        seen = (tool_call.name == "read" and "first" in result) or (tool_call.name in FILE_TOOLS and result.get("ok"))
        if seen and (path := self._tool_path(args)) is not None:
            self.file_stamps.record(path)
        post = await self._run_hooks(
            "PostToolUse", tool_call.name, {"tool_input": args, "tool_response": format_tool_result(result)}
        )
        feedback = "\n".join(t for t in (post.reason if post.blocked else "", post.context_text()) if t)
        note = f"\n\n[PostToolUse hook] {feedback}" if feedback else ""
        if is_untrusted_tool(tool_call.name):  # the note joins the text in _tool_message, outside the fence
            return UntrustedResult({**result, "content": format_tool_result(result)} if note else result, note)
        if note:  # the tool already ran: the hook's word joins its result for the model
            result = {**result, "content": f"{format_tool_result(result)}{note}"}
        if checkpoint_note:  # never silent: this change is one /undo cannot take back
            result = {**result, "content": f"{format_tool_result(result)}\n\n[checkpoint] {checkpoint_note}"}
        return result

    def _file_guard(self, tool: str, args: dict[str, Any], decision: Decision) -> Guard | None:
        """What ``read`` and a named ``grep`` check on the file they open, and a guarded job's ``grep`` and ``glob`` on
        the directory they search (see tools.safe_open): the engine's decision for the path actually reached, so a
        directory swapped for a link after this call was decided cannot lead the tool to a file the engine did not
        allow (K3NOX-719). A call that was allowed needs an allow for that path
        too; one a person approved only needs it not to be refused (a deny rule, a hardline or credential path)."""
        if tool not in ("read", "grep", "glob"):
            return None
        approved = decision.action == "ask"

        def guard(real: str) -> bool:
            now = self._decide(tool, {**args, "path": real}).action
            return now != "deny" if approved else now == "allow"

        return guard

    async def _run_hooks(self, event: str, tool: str, payload: dict[str, Any]) -> HookOutcome:
        if not self.hooks:
            return HookOutcome()
        return await self.hooks.run(event, {"tool_name": tool, **payload}, tool_name=tool)

    def _tool_path(self, args: dict[str, Any]) -> Path | None:
        """The file a read, write or edit call names, resolved as the tool resolves it; None if it cannot be."""
        from k3code.tools import _resolve_path

        try:
            return _resolve_path(str(args.get("path", "")), self.cwd)
        except (OSError, ValueError):
            return None

    def _stale_file(self, name: str, args: dict[str, Any]) -> str | None:
        """write/edit: why the file may not be changed now (see FileStamps), or None."""
        if name not in FILE_TOOLS or (path := self._tool_path(args)) is None:
            return None
        return self.file_stamps.refusal(name, path)

    def _read_key(self, args: dict[str, Any]) -> tuple[Any, ...] | None:
        """What makes two reads the same: the file (path, mtime, size) and the requested range; None if no file."""
        from k3code.tools import _resolve_path

        try:
            path = _resolve_path(str(args.get("path", "")), self.cwd)
            st = path.stat()
        except (OSError, ValueError):
            return None
        window = tuple(args.get(k) for k in ("offset", "limit", "start", "end"))
        return (str(path), st.st_mtime_ns, st.st_size, window)

    def _system_meta(self) -> dict[str, Any] | None:
        """A sub-agent's system prompt is unique to it and only its own tool loop reads it back: tell the provider to
        keep that breakpoint at the 5m TTL (the tools breakpoint, shared by agents of one type, keeps 1h)."""
        return {SYSTEM_CACHE_KEY: "5m"} if self.task_kind == TaskKind.SUBAGENT.value else None

    def use_router(self, router: Router, context_window: int) -> None:
        """Send the requests from the next one on through ``router``, planned for ``context_window`` tokens."""
        self.router = router
        self.context_window = context_window
        self.reliability.attach_router(router)

    def fits_window(self, window: int) -> bool:
        """Whether the latest request stays under the size at which ``window`` would have old tool results elided."""
        limit = context_budget.elide_threshold(window, self.elide_at_ratio, self._max_tokens)
        return self._last_estimate * self.calibration.ratio <= limit

    async def _request_messages(self, messages: list[Message], specs: list[Any]) -> list[Message]:
        """What the provider is sent: long tool results clipped, and once the request passes ``elide_at_ratio`` of the
        context window, old tool results elided. ``messages`` (transcript, session) keeps every full result."""
        wire = fence_untrusted(messages, self.tool_output_chars or MAX_TOOL_RESULT_CHARS)
        if not self.context_window:
            return wire
        # Elide in batches, because every elision rewrites the request from that message on (the provider's prompt
        # cache misses there; a persistent claude-cli process no longer mirrors a prefix and is started afresh). What
        # was elided earlier stays elided; more is elided only once that request is over the threshold again, and then
        # every old result at once. Judging the unelided request instead elided one more result on every step.
        view = (
            context_budget.elide_old_results(
                wire, over=False, elided=self._elided, keep=self._pinned, notes=self._notes
            )
            if self._elided
            else wire
        )
        overhead = context_budget.overhead_tokens(self.system_prompt, specs)
        # the estimate runs `ratio` times under (or over) what the provider counts: compare in the provider's units by
        # moving the threshold, so the decision model's budget below stays in estimated tokens
        threshold = (
            context_budget.elide_threshold(self.context_window, self.elide_at_ratio, self._max_tokens)
            / self.calibration.ratio
        )
        if overhead + context_budget.message_tokens(view) > threshold:
            keep = set(self._pinned)
            if self.decide_context is not None:
                keep |= await self._ask_decision_model(wire, threshold - overhead)
            view = context_budget.elide_old_results(wire, over=True, elided=self._elided, keep=keep, notes=self._notes)
        # what the gateway's compaction check measures (`_request_tokens`): the system prompt is in `overhead`, so the
        # system messages of `view` are not counted again (a ratio learned on a double count would be applied to a
        # single one)
        self._last_estimate = overhead + context_budget.message_tokens([m for m in view if m.role != "system"])
        for m in view:
            if (rid := result_id(m)) in self._notes and "Still relevant:" in (m.content or ""):
                self._notes_at[rid] = self._step
        return view

    async def _ask_decision_model(self, wire: list[Message], budget: float) -> set[str]:
        """Ids of old results the decision model keeps whole (its notes for the others go to ``_notes``). What it keeps
        may fill at most half of what plain elision would leave free under ``budget`` (message tokens); past that, the
        oldest kept results are elided after all. Keeping up to the threshold itself made the next step's result start a
        new batch (and a new prefix) on almost every step."""
        candidates = context_budget.elision_candidates(wire, elided=self._elided, keep=self._pinned)
        if not candidates:
            return set()
        try:
            decision = await self.decide_context(wire, candidates)  # type: ignore[misc]
        except Exception:  # noqa: BLE001 - the decision model is an optimization: any failure means plain elision
            logger.warning("decision model failed; eliding old tool results without it", exc_info=True)
            return set()
        kept = [m for m in candidates if decision.get(result_id(m)) == "keep"]
        for m in candidates:
            rid = result_id(m)
            note = decision.get(rid)
            if note and note != "keep" and rid:
                self._notes[rid] = note
                self._notes_at[rid] = self._step
        # One entry per elided result: evict the stalest-by-last-access past the cap (an id-less result has no
        # stable key, so it is never noted).
        while len(self._notes) > _NOTES_MAX:
            victim = min(self._notes, key=lambda k: self._notes_at.get(k, -1))
            del self._notes[victim]
            self._notes_at.pop(victim, None)
        # the request with every candidate elided, then the kept ones added back newest first while they fit in half of
        # the room left under the threshold: the other half is what the turn grows into before the next batch
        floor = context_budget.message_tokens(
            context_budget.elide_old_results(
                wire, over=True, elided=set(self._elided), keep=self._pinned, notes=self._notes
            )
        )
        limit = floor + (budget - floor) / 2
        keep: set[str] = set()
        for m in reversed(kept):
            cost = len(m.content or "") // 4
            if floor + cost > limit:
                break
            floor += cost
            keep.add(result_id(m))
        logger.info("decision model: %d of %d old results kept, %d noted", len(keep), len(candidates), len(self._notes))
        return keep

    def _home_rooted(self) -> bool:
        """An interactive sandboxed session whose root the sandbox refuses (the home directory or above it). Never a
        guarded job's session: its bash runs in :func:`sandbox.contained_prefix` or not at all."""
        if self.background or self.unattended or self.permissions.containment is not None:
            return False  # nobody to approve: bash stays refused (fail closed) with a hint
        if not sandbox.should_sandbox(self.permissions.mode, self.background, self.unattended):
            return False
        if not sandbox.usable():
            return False  # no bwrap: see _bwrap_unusable
        return sandbox.root_refusal(self.cwd, self.permissions.add_dirs) is not None

    def _bwrap_unusable(self) -> bool:
        """An interactive sandboxed session (auto/yolo) on a host where bwrap is unusable: its bash runs on the host.
        Never a guarded job's session: _sandbox_argv refuses its bash instead."""
        if self.background or self.unattended or self.permissions.containment is not None:
            return False  # nobody to approve: _sandbox_argv refuses bash instead (fail closed)
        if not sandbox.should_sandbox(self.permissions.mode, self.background, self.unattended):
            return False
        return not sandbox.usable()

    def _tell_home_started(self) -> None:
        """Once per loop, for an interactive session whose cwd is $HOME: say that a project gives full auto mode (the
        gateway shows it once per session, see LiveSession.notify_home_started)."""
        if self._home_told or self.on_home_started is None or self.background or self.unattended:
            return
        self._home_told = True
        try:
            if Path(self.cwd).resolve() == Path.home().resolve():
                self.on_home_started()
        except Exception:  # noqa: BLE001 - a notice must never break a turn
            logger.warning("home-directory notice failed", exc_info=True)

    async def _classify(self, tool_call: ToolCall, args: dict[str, Any], decision: Decision) -> tuple[Any, Decision]:
        """The classifier's verdict on the call and the decision it leaves: no verdict is a human-only ask."""
        assert self.classify_call is not None
        verdict = await self.classify_call(
            ToolCall(id=tool_call.id, name=tool_call.name, arguments=args),
            self.turn_messages,
            cwd=self.cwd,
            interactive=not (self.headless or self.background or self.unattended),
        )
        if verdict.action == "ask":
            decision = replace(decision, action="ask", needs_human=True, auto_allowed=False, message=verdict.reason)
        return verdict, decision

    def _tell_unsandboxed(self) -> None:
        if self._unsandboxed_told or self.on_unsandboxed is None:
            return
        self._unsandboxed_told = True
        try:
            self.on_unsandboxed()
        except Exception:  # noqa: BLE001 - a notice must never break a turn
            logger.warning("unsandboxed notice failed", exc_info=True)

    def _unattended_refusal(self) -> sandbox.SandboxRefused | None:
        """What :meth:`_sandbox_argv` will raise for this session's bash (bwrap unusable, or a root the sandbox will
        not bind writable), or None. Only unattended sessions are refused; an interactive one falls back or asks.
        A guarded job's session (permissions.containment) is refused whenever its sandbox cannot run, attended or not
        and with the sandbox switched off too: its bash never runs on the host."""
        if self.permissions.containment is not None:
            try:
                sandbox.contained_prefix(self.permissions.containment)
            except sandbox.SandboxRefused as e:
                return e
            return None
        if not (self.background or self.unattended) or sandbox.disabled():
            return None
        if not sandbox.usable():
            return sandbox.SandboxUnavailable(UNATTENDED_BWRAP_REFUSAL)
        why = sandbox.root_refusal(self.cwd, self.permissions.add_dirs)
        return None if why is None else sandbox.SandboxRefused(why)

    def _bash_refusal(self, exc: sandbox.SandboxRefused) -> str:
        """The error for refused bash: the sandbox's reason, and the project-directory hint only when the refused root
        is the cwd (not when bwrap is unusable or an added dir is refused: moving the session fixes neither)."""
        if isinstance(exc, sandbox.SandboxUnavailable) or sandbox.root_refusal(self.cwd) is None:
            return f"bash refused: {exc}"
        return f"bash refused: {exc}. {PROJECT_ROOT_HINT}"

    def _can_contain(self) -> bool:
        """The bwrap sandbox can run a bash call here: it is on, bwrap is usable and it accepts the session's
        roots. Off (:func:`sandbox.disabled`), what the builtin rules allow only sandboxed is asked like any other."""
        return (
            not sandbox.disabled()
            and sandbox.usable()
            and sandbox.root_refusal(self.cwd, self.permissions.add_dirs) is None
        )

    def _contained_argv(self, git_writable: bool | None = None) -> list[str]:
        """bwrap prefix for a call that is allowed only sandboxed (Decision.sandbox_only), in any permission mode.
        ``git_writable``: as :func:`sandbox.build_argv` (None = the user's ``sandbox.git_writable``)."""
        if self.permissions.containment is not None:
            return sandbox.contained_prefix(self.permissions.containment)
        unattended = self.background or self.unattended
        network = self.unattended_network if unattended else True
        return sandbox.build_argv(self.cwd, self.permissions.add_dirs, network=network, git_writable=git_writable)

    def _sandbox_argv(self, git_writable: bool | None = None) -> list[str] | None:
        """bwrap prefix for bash in sandboxed sessions.

        None = run unsandboxed: interactive auto/yolo sessions when bwrap is unusable (warned once; the session is told
        and auto mode asks first, see _bwrap_unusable). An unattended session (background, goal continuation,
        sub-agent) has no human to see a warning, so it raises :class:`sandbox.SandboxUnavailable` instead: fail
        closed, nothing runs. ``git_writable``: as :func:`sandbox.build_argv` (None = the user's setting). A guarded
        job's session always gets :func:`sandbox.contained_prefix`, which raises rather than run anything unconfined.
        """
        if self.permissions.containment is not None:
            return sandbox.contained_prefix(self.permissions.containment)
        if not sandbox.should_sandbox(self.permissions.mode, self.background, self.unattended):
            return None
        unattended = self.background or self.unattended
        if not sandbox.usable():
            if unattended:
                raise sandbox.SandboxUnavailable(UNATTENDED_BWRAP_REFUSAL)
            if not self._sandbox_warned:
                self._sandbox_warned = True
                logger.warning("bwrap unavailable: running bash without the sandbox (see /doctor)")
            return None
        network = self.unattended_network if unattended else True
        return sandbox.build_argv(self.cwd, self.permissions.add_dirs, network=network, git_writable=git_writable)

    # ── M2 reliability helpers ──

    def _check_budgets(self, where: str) -> None:
        err = self.reliability.check_budgets()
        if err is not None:
            raise err

    def _check_disk_guard(self) -> None:
        err = self.reliability.check_disk()
        if err is not None:
            raise err

    def _record_usage(self, event: StreamEvent) -> None:
        msg = event.message
        model = (event.route or {}).get("model")
        self.reliability.record_usage(msg.usage if msg is not None else None, model)
        if msg is not None and msg.usage is not None and self._last_estimate:
            self.calibration.observe(msg.usage.prompt_tokens, self._last_estimate)

    def _drain_steer(self, messages: list[Message]) -> bool:
        """Append steering messages (never between an assistant tool_calls message and its results)."""
        texts = self.take_steer() if self.take_steer is not None else []
        for text in texts:
            messages.append(Message(role="user", content=text))
        if texts:
            self.reliability.save_transcript(messages)
        return bool(texts)

    async def _guard_tool_calls(self, tool_calls: list[ToolCall], notes: list[Message]) -> bool:
        """Observe tool calls; queue one corrective note into ``notes``, or True to stop the turn."""
        self._repeat_blocked = {tc.id for tc in tool_calls if self._repeats.blocks(tc.name, tc.arguments)}
        for tc in tool_calls:
            if tc.id in self._repeat_blocked:
                continue  # never runs: the blocker answers it, the loop guard does not count it
            outcome = self.reliability.observe_tool_request(tc)
            if outcome is None:
                continue
            if outcome.verdict is Verdict.NOTE and outcome.note:
                notes.append(Message(role="system", content=outcome.note))
                return False
            if outcome.verdict is Verdict.STOP:
                return True
        return False

    def _guard_assistant(self, text: str, messages: list[Message]) -> bool:
        """Observe a no-tool assistant message; note once, or True to stop."""
        outcome = self.reliability.observe_assistant(text)
        if outcome is None:
            return False
        if outcome.verdict is Verdict.NOTE and outcome.note:
            messages.append(Message(role="system", content=outcome.note))
            return False
        return outcome.verdict is Verdict.STOP

    def _observe_result(
        self, tc: ToolCall, result: dict[str, Any], notes: list[Message], reply: object, *, counted: bool = True
    ) -> Failure | None:
        """Tell the learning hook and the loop guard how a call went; queue into ``notes`` the hook's lesson for the
        failure (once per signature per run) and the guard's reminder (one per step: the request guard's note, when
        there is one, already says to change approach; a lesson does not count against it)."""
        tag = "[learned] "
        failure = failure_of(tc.name, tc.arguments, result)
        if result.get("error") in NOT_RUN or tc.id in self._repeat_blocked:
            return failure  # never ran: nothing to learn from and nothing for the guard to judge
        if self.on_tool_outcome is not None:
            try:
                learned = self.on_tool_outcome(tc, result, failure, reply=reply)
            except Exception:  # noqa: BLE001 - learning must never break a turn
                logger.warning("tool outcome hook failed", exc_info=True)
                learned = None
            if learned and failure is not None and (tc.name, failure.signature) not in self._learned:
                self._learned.add((tc.name, failure.signature))
                notes.append(Message(role="system", content=tag + learned))
        denied = self._denied.pop(tc.id, None)
        if self._guard_stop is not None:
            return failure  # the other results of a parallel batch: the turn is over, one stop is enough
        if denied is not None and (refusal := self.reliability.observe_denial(denied)) is not None:
            if refusal.verdict is Verdict.STOP:
                self._guard_stop = refusal
            elif refusal.verdict is Verdict.NOTE and refusal.note:
                notes.append(Message(role="system", content=refusal.note, meta=dict(RUN_NOTE_META)))
        path = tc.arguments.get("path") if tc.name in FILE_TOOLS else None
        # resolved: ``a.txt``, ``./a.txt`` and its absolute path are one file, not three steps of progress; with the
        # content: an edit/test cycle on one file is progress each time, flipping it back to an old content is not
        succeeded = failure is None and "error" not in result
        changed = _change_mark(_resolve_path(str(path), self.cwd)) if succeeded and path else None
        edited: list[str] = []
        if ran := self._bash_before.pop(tc.id, None):  # whatever the exit code: an edit and a failing test is an edit
            since, command, workdir, before = ran
            files = bash_changes(command, self.cwd or Path.cwd(), since, workdir)
            marks = {path: _change_mark(path) for path in files}
            edited = [mark for path, mark in marks.items() if mark != before.get(path)]
        outcome = self.reliability.observe_tool_result(
            tc,
            failure.signature if failure else None,
            describe_call(tc.name, tc.arguments),
            changed=changed,
            edited=edited,
            output=str(result.get("content") or "") if succeeded else "",
            counted=counted and not self._checkpoint,
        )
        if outcome is not None and outcome.verdict is Verdict.RECOVER:
            self._checkpoint = outcome.note
        if outcome is not None and outcome.verdict is Verdict.STOP:
            self._guard_stop = outcome
        # a lesson or a run-level note (refusal, output cap) is not a reminder to change approach: it holds none back
        guarded = any(not (n.content or "").startswith(tag) and n.meta != RUN_NOTE_META for n in notes)
        if outcome is not None and outcome.verdict is Verdict.NOTE and outcome.note and not guarded:
            notes.append(Message(role="system", content=outcome.note))
            self.reliability.note_delivered(outcome)
        return failure

    def _stop_for_tool_errors(self, messages: list[Message]) -> Any:
        """Yield a final assistant message listing the failed calls that stopped the turn."""
        counts: dict[tuple[str, str], int] = {}
        for item in self._failed:
            counts[item] = counts.get(item, 0) + 1
        lines = [
            f"- {call}: {error or 'failed'}" + (f" (×{n})" if n > 1 else "") for (call, error), n in counts.items()
        ]
        stop_msg = Message(
            role="assistant",
            content=f"I stopped because {self._tool_errors} tool calls in a row failed:\n"
            + "\n".join(lines)
            + "\nPlease tell me how to proceed (or fix what they need) and I will continue.",
        )
        messages.append(stop_msg)
        yield StreamEvent(type="done", message=stop_msg)

    def _stop_for_input(self, messages: list[Message], outcome: GuardOutcome | None = None) -> Any:
        """Yield a final assistant message marking the turn stopped (needs_input). A run-level stop (``outcome``:
        refusals, wandering, output cap) says why and sets ``loop_guard:<kind>``, which the gateway never escalates."""
        kind = outcome.key.split(":", 1)[0] if outcome is not None else ""
        if kind in RUN_STOP_KINDS and outcome is not None:
            self.escalation_reason = f"loop_guard:{kind}"
            content = outcome.note
        else:
            self.escalation_reason = "loop_guard"
            content = "I stopped because I was repeating myself (loop guard). Please give me more input to proceed."
        stop_msg = Message(role="assistant", content=content)
        messages.append(stop_msg)
        yield StreamEvent(type="done", message=stop_msg)

    async def _exit_plan(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.permissions.mode != PermissionMode.PLAN:
            return {"error": "exit_plan is only available in plan mode"}
        plan = str(args.get("plan", "")).strip()
        if not plan:
            return {"error": "exit_plan needs a non-empty plan"}
        if self.plan_callback is None:
            return {"error": "Plan not approved: no interactive approver (headless)"}
        try:
            target = await self.plan_callback(plan)
        except RuntimeError as e:  # nobody answered: not a rejection to revise and ask again
            return {"error": f"Plan not approved: {e}"}
        if target is None:
            return {"error": "User rejected the plan; revise it and call exit_plan again."}
        self.permissions.mode = PermissionMode(target)
        return {"content": f"Plan approved; mode is now {self.permissions.mode.value}. Implement it."}


def _close_placeholders(messages: list[Message]) -> None:
    """Mark the background calls whose result never came as cancelled (new messages: the history's are shared)."""
    waiting: dict[int, Message] = {}
    for i, m in enumerate(messages):
        if m.role == "tool" and PLACEHOLDER_META in (m.meta or {}):
            waiting[i] = m
        elif is_late_result(m):
            ref = (m.meta or {})["late_result"]
            hit = next((j for j, p in waiting.items() if (p.meta or {})[PLACEHOLDER_META] == ref), None)
            if hit is None:  # an older history names the model's call id, which may repeat: the oldest one waiting
                hit = next((j for j, p in waiting.items() if p.tool_call_id == ref), None)
            waiting.pop(hit, None)
    for i, m in waiting.items():
        messages[i] = replace(m, content=format_tool_result({"error": CANCELLED}), meta=None)


def _source(decision: Decision) -> str:
    """What a permission_audit.jsonl row names as the decider of an engine decision."""
    if decision.message and decision.message.startswith(PERMISSION_CHECK_FAILED):
        return "fail_closed"
    if decision.hardline is not None:
        return "hardline"
    if decision.rule is not None and decision.rule.layer > 0:  # the user's, the project's or the session's own
        return "rule"
    return "engine"


def _noted(result: dict[str, Any], norm: Normalized) -> dict[str, Any]:
    """A failed call whose arguments were repaired says so: the model sees which of its names the error is about."""
    if not norm.changes or "error" not in result:
        return result
    return {**result, "error": f"{result['error']} (arguments normalised: {'; '.join(norm.changes)})"}


def _preview(tool: str, args: dict[str, Any]) -> str:
    if tool == "bash":
        return str(args.get("command", ""))[:200]
    return f"{tool} {args.get('path', '')}".strip()


#: Most bytes of a file the progress mark reads.
_MARK_BYTES = 32 << 20


def _change_mark(path: Path) -> str:
    """``<resolved path>:<content digest>``: the loop guard's progress mark for a successful write/edit."""
    resolved = path.resolve()
    digest = ""
    try:  # on the event loop: a FIFO swapped onto the name would block here for good, a device never end
        with open(os.open(resolved, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC), "rb") as f:
            if stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                digest = hashlib.sha256(f.read(_MARK_BYTES)).hexdigest()[:16]
    except OSError:
        pass
    return f"{resolved}:{digest}"


def _marks_before(command: str, cwd: Path, workdir: str) -> dict[Path, str]:
    """Marks of the files ``command`` names, taken before it runs. At most ``_MARK_BYTES`` are read in all; a file left
    out counts as changed when its time is new."""
    marks: dict[Path, str] = {}
    left = _MARK_BYTES
    for path in bash_changes(command, cwd, 0, workdir):
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size <= left:
            left -= size
            marks[path] = _change_mark(path)
    return marks
