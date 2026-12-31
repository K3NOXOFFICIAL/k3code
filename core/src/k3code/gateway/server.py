"""Asyncio JSON-RPC 2.0 stdio gateway: the M1-core server the vendored TUI talks to.

Implements the 33 M1-core methods, emits the 24 M1-core events and issues the
4 M1-core server→client requests (clarify, approval, sudo, secret) per
``docs/tui-contract.md``. One live session is supported for M1 (the TUI's
default flow); the session store persists to ``$K3CODE_HOME/sessions.db``.

Wire protocol (``gateway/protocol.py``):
- client→server request:  ``{"jsonrpc":"2.0","id":..,"method":..,"params":{..}}``
- client→server notification: same without ``id`` (no response)
- server→client response / error frames
- server→client event:    ``{"method":"event","params":{"type":..,"payload":{..}}}``
- server→client request:  ``{"id":"k3-N","method":"approval"|"clarify"|..}``

All logging goes to stderr; stdout carries only JSON-RPC frames.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import copy
import dataclasses
import hashlib
import hmac
import itertools
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import sys
import time
import urllib.parse
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import TypeAdapter, ValidationError

from k3code import ask_user, checkpoints, compaction, confio, mcpjson, spans, sudo_run, userhooks, wakewords
from k3code import skills as skills_mod
from k3code._version import build_version
from k3code.acp_bridge import register_agent_tools
from k3code.agent.loop import PERMISSION_CHECK_FAILED, AgentLoop, ApprovalResult
from k3code.artifacts import ArtifactStore
from k3code.automation.jobs import is_until_done
from k3code.automation.server_runner import _turn_usage
from k3code.autonomy import advisor, auto_continue_on, auto_continue_turns, autonomy_cfg, is_plain_question
from k3code.autonomy.fanout import FanoutExecutor
from k3code.autonomy.plan_first import GateResult, PlanFirst
from k3code.autonomy.scope import SCOPES
from k3code.autonomy.ultra import Ultra, ultra_cfg
from k3code.blockers import BlockerStore
from k3code.cache_watch import CacheWatch
from k3code.commands import CommandRegistry
from k3code.commands import menu as command_menu
from k3code.commands import tune as tune_cmd
from k3code.commands.builtin import build_registry as build_commands
from k3code.commands.ultra_cmd import JobSpec, typed_mode_word
from k3code.config import (
    Settings,
    default_project_dir,
    load_config,
    load_user_section,
    retention,
    session_archive_days,
)
from k3code.context_budget import (
    AutoCompact,
    TokenCalibration,
    autocompact_policy,
    compact_threshold,
    context_window,
    overhead_tokens,
    router_window,
    session_defaults,
)
from k3code.context_select import decide, decision_settings
from k3code.errors import AllProvidersUnreachable, ChainExhausted, ContextOverflow
from k3code.extratools import register_mcp_tools, register_skill_tool
from k3code.gamify import Gamify
from k3code.gateway import auth as gw_auth
from k3code.gateway import k3d as k3d_client
from k3code.gateway import tui_display
from k3code.gateway.asks import AskRecord, AskRing
from k3code.gateway.protocol import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    K3D_UNAVAILABLE,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    TOO_MANY_REQUESTS,
    UNAUTHORIZED,
    decode_frame,
    encode_error,
    encode_event,
    encode_response,
    encode_server_request,
    next_request_id,
)
from k3code.gateway.sessions import (
    EMPTY_SESSION_MAX_AGE_S,
    SessionStore,
    SessionSummary,
    StoredSession,
    summarize_messages,
)
from k3code.goals import MAX_KICKS_PER_WINDOW, GoalManager, TurnEvidence, _quoted, make_judge, turn_evidence
from k3code.halt import Halt, clear_halt, load_halt, set_halt
from k3code.learning import optimizer
from k3code.learning.hub import LearningHub
from k3code.mcpclient import McpManager, defined_servers
from k3code.memory import fenced
from k3code.paths import project_config_path as _proj_cfg
from k3code.paths import user_config_path as _user_cfg
from k3code.permissions import MODE_CYCLE_NAMES, PermissionMode, Rule, permission_mode_from_config, suggest_rules
from k3code.permissions.classifier import call_judge, classifier_settings
from k3code.permissions.containment import JobContainment
from k3code.permissions.state import (
    PermissionState,
    mcp_parallel_servers,
    mcp_trusted_servers,
    persist_rules,
    project_config_path,
)
from k3code.prompting import build_system_prompt, session_base_prompt
from k3code.providers import effort as effort_mod
from k3code.providers import make_providers, provider_signature
from k3code.providers.types import (
    CONTINUATION_META,
    RESUME_META,
    Message,
    StreamEvent,
    ToolCall,
    Usage,
    is_continuation,
    is_harness_text,
    is_late_result,
)
from k3code.redact import REDACTED, redact, scrub_text, scrub_urls
from k3code.reliability import BudgetExceeded, DiskGuardFull, Reliability, build_reliability, shared_netwatch
from k3code.reliability import events as rev
from k3code.reliability.journal import delete_session_journal, prune_journals
from k3code.reliability.loopguard import RUN_STOP_KINDS
from k3code.reliability.persistent_retry import PERMANENT_REASONS, TurnCancelled
from k3code.research.browser import BrowserManager
from k3code.research.fetch import WebFetcher
from k3code.research.flow import Research
from k3code.research.tools import register_web_tools
from k3code.router import CooldownStore, Router, RouterEvent, build_chain
from k3code.routing.caller import ATTEMPT, ModelCaller
from k3code.routing.tiers import (
    Escalation,
    TaskKind,
    Tier,
    TierRouters,
    active_provider,
    next_tier,
    router_options,
    tier_for,
    tier_model_specs,
)
from k3code.session_ai import compact_messages, make_title
from k3code.subagents import SubagentManager
from k3code.subagents import worktree as wt_mod
from k3code.subagents.tools import register_task_tools
from k3code.tools import FileStamps, clip_for_model, register_todo
from k3code.tools import build_registry as build_tool_registry
from k3code.tools import jobs as tool_jobs
from k3code.usage import UsageDB

logger = logging.getLogger("k3code.gateway")

#: Longest JSON-RPC line read from a client (a pasted prompt can be megabytes); asyncio's default is 64 KiB. A longer
#: one is answered with an error and skipped (it was 64 MiB: a few such frames, parsed twice each, held GBs).
MAX_FRAME_BYTES = 8 << 20
#: Long-running requests (CONCURRENT_METHODS) one connection may have in flight; more are refused, not queued.
MAX_CONCURRENT_PER_CLIENT = 8
#: Methods a socket peer may call before ``gateway.auth``: each reads k3code's own state and changes nothing (the
#: ``k3code doctor`` probe, listings, the settings view). Every other method needs an authenticated connection: a
#: turn (``prompt.submit``), a steer, an undo, attaching to or creating a session, a shell command, a mode or config
#: change, an attachment, a path listing, ... A method added to ``_HANDLERS`` is privileged until it is listed here.
#: The stdio client (the TUI's own child) is trusted.
OPEN_METHODS = frozenset(
    {
        "setup.status",
        "system.battery",
        "commands.catalog",
        "complete.slash",
        "model.options",
        "provider.get",
        "tune.get",
        "permissions.get",
        "settings.get",
        "config.get",
        "session.list",
        "session.archive_suggestions",
        "session.active_list",
        "session.most_recent",
        "session.status",
        "session.usage",
        "session.control.read",
        "session.events.since",
        "session.events.stats",
        "subagent.list",
        "subagent.tail",
        "process.list",
        "delegation.status",
    }
)


def _requires_auth(method: str, params: Any) -> bool:
    if method == "browser.manage":  # status is a read; connect attaches to a CDP endpoint, disconnect drops it
        action = params.get("action") if isinstance(params, dict) else None
        return str(action or "status").strip().lower() != "status"
    return method not in OPEN_METHODS


#: Emitted for gateway.ready; the TUI repaints its palette from this.
_DEFAULT_SKIN = {
    "name": "k3code",
    "tool_prefix": "k3",
}

#: How long an approval, plan or clarify request may wait for an answer before it is denied (the goal goes on).
APPROVAL_TIMEOUT_S = 1800.0
#: Unanswered requests in a row, with no answer and no newly changed file between them, before the goal pauses.
MAX_UNANSWERED = 5
#: Wandering stops in a row, with no newly changed file between them, before a /goal pauses.
MAX_WANDER_STOPS = 3
#: What the model is told when nobody answered an approval: a refusal, never a yes.
UNANSWERED = (
    "nobody answered within {minutes} min, so this was NOT approved and did not run. Do not retry it and do not work "
    "around it (another tool, command or path). Continue with other work that does not need it, and name it in your "
    "final report as waiting for the user."
)
#: Starts the goal turn after a wandering stop.
WANDER_CONTINUE = (
    "<system-reminder>\n"
    "[loop guard] Your last turn was stopped: too many tool calls without changing a file. Stop wandering. Change your "
    "approach, use what you already found instead of searching again, and produce a concrete result in this turn (a "
    "file changed with write/edit, a check that ran, or the answer).\n</system-reminder>"
)


def _turn_status(result: Any) -> str | None:
    """The status of a finished turn task's result: ``_run_turn`` returns ``(status, text)``."""
    if isinstance(result, tuple) and result and isinstance(result[0], str):
        return result[0]
    return None


class TypedPrompt(str):
    """A prompt the user typed (``prompt.submit`` without ``automated``, a steering message, ``/bg <prompt>``).

    Only these are looked at for wake words and the ultracode mode; goal kicks, loop and cron ticks, automations and
    the TUI's own prompts (``automated``) are plain ``str``. The type travels with the text through
    ``pending_prompts`` and ``steer_queue``, so a prompt that waited behind a turn is still routed when it drains.

    ``paste_spans``: ``(start, end)`` offsets (code points) of text the user pasted rather than typed, which the TUI
    sends; a wake word in a pasted log or file is not the user asking for a mode."""

    paste_spans: tuple[tuple[int, int], ...]

    def __new__(cls, text: str, paste_spans: tuple[tuple[int, int], ...] = ()) -> TypedPrompt:
        self = super().__new__(cls, text)
        self.paste_spans = paste_spans
        return self


class HarnessPrompt(str):
    """A prompt the server wrote: one a client sent back to run it (``/goal resume``), or the one that continues a
    paused k3task (``TASK_RESUME_PROMPT``). Stored with ``RESUME_META``, so nothing takes it for the user's words. Made
    only from the server's own copy of the text (for a goal ``LiveSession.resume_prompt``), never on a client's flag or
    a prefix of the text. Like :class:`TypedPrompt`, the type travels with the text through ``pending_prompts``."""


class UnattendedPrompt(str):
    """A prompt a keeper outside the daemon sent (``prompt.submit`` with ``automated`` and ``background``): nobody
    asked for it now, unlike the TUI's own ``automated`` text. The type travels through ``pending_prompts``."""


@dataclass
class _Route:
    """Where a typed prompt goes instead of a normal turn: the job (or the immediate reply) and what to announce."""

    command: str  #: ``ultra.progress`` command: ultracode, ultraplan or ultraresearch
    phase: str  #: ``wake word`` or ``ultracode is on``
    detail: str
    spec: JobSpec | dict[str, Any]  #: a dict is the command's immediate reply (usage / unavailable): no job


class LiveSession:
    """One active conversation: AgentLoop + router + cached state."""

    def __init__(self, session_id: str, stored: Any, server: GatewayServer) -> None:
        self.session_id = session_id
        self.stored = stored
        self.server = server
        self._pin_settings()
        self.loop: AgentLoop | None = None
        self.turn_task: asyncio.Task[None] | None = None
        self._tools_cache: dict[str, list[str]] | None = None  # banner info, see live_info
        self._skills_cache: dict[str, list[str]] | None = None
        self.streaming = False
        #: Serializes whole turns of this session (two prompts, a loop tick and a prompt, ... never interleave two
        #: AgentLoops on one conversation) and unattended runs' set-up/tear-down (see ServerRunner.run_prompt).
        self.turn_lock = asyncio.Lock()
        self.run_lock = asyncio.Lock()
        #: One tool approval prompt at a time: sub-agents running in parallel ask together, the others wait their turn.
        self.approval_lock = asyncio.Lock()
        #: Prompts submitted while a turn was running; each runs as its own turn when the current one ends.
        self.pending_prompts: list[str] = []
        #: the prompt the last /goal resume gave the client to send: the same text submitted is a HarnessPrompt
        self.resume_prompt = ""
        #: session.steer messages for the running turn: the live AgentLoop takes them before its next model call;
        #: what no loop took (a job ran, or the loop had already answered) runs as the next prompt.
        self.steer_queue: list[str] = []
        #: tool call ids of the model call in flight already announced with tool.start (see _announce_tool)
        self.announced_tools: set[str] = set()
        #: monotonic start of the model call in flight (its first router attempt), and the moment the loop began its
        #: next tool (the model call's end, then each tool's end: it runs them one after another), so the ``call`` /
        #: ``tool`` usage rows carry their wall time (``k3code stats`` shows where time goes)
        self.call_started: float | None = None
        self.tool_mark: float | None = None
        self.last_checkpoint = 0.0  # monotonic time of the last mid-turn persist (see GatewayServer._checkpoint_turn)
        self.checkpoint_task: asyncio.Task[None] | None = None  # the checkpoint write in flight, if any
        self.idle_since = time.monotonic()  # when the last turn ended (the idle sweeper stops netwatch after a while)
        #: Wall-clock start of the latest turn or job (time.time()); the agent view's "working N" counts from it.
        self.turn_started_wall = 0.0
        self.reasoning_effort: str | None = stored.meta.get("reasoning_effort")  # /effort
        #: "off" | "ultracode": ultracode as a session mode (/tune, /ultracode on|off, tune.set); kept in the meta
        self.ultra_mode: str = (
            stored.meta["ultra_mode"] if stored.meta.get("ultra_mode") in tune_cmd.ULTRA_MODES else "off"
        )
        self.todos: list[dict[str, Any]] = []
        self.todo_revision = 0
        #: what this session's model has seen of each file: every loop of it (turns, tiers) checks write/edit against it
        self.file_stamps = FileStamps()
        self.pending_approval: asyncio.Future[dict[str, Any]] | None = None
        self.pending_request_id: str | None = None
        # an invalid configured permission_mode fails this session's creation with a named error (an RPC reply), not
        # a bare ValueError from the constructor
        mode = (
            PermissionMode(stored.meta["mode"])
            if stored.meta.get("mode")
            else permission_mode_from_config("permission_mode", server.config.permission_mode)
        )
        self.perms = PermissionState(
            mode=mode,
            cwd=Path(stored.cwd or Path.cwd()),
            add_dirs=list(stored.meta.get("add_dirs") or []),
            # a guarded job's containment is stored with the session (unattended_perms.apply_containment): a resumed or
            # restarted session keeps it, and one whose stored policy cannot be read is not created (ValueError)
            containment=(
                JobContainment.from_dict(stored.meta["containment"]) if "containment" in stored.meta else None
            ),
        )
        self.control: dict[str, Any] = {"goal": "", "loop": "", "heartbeat": "", "revision": 0, "updated_at": 0.0}
        if stored.meta.get("goal"):
            from k3code.goals import GoalState

            self.control["goal"] = GoalState.from_dict(stored.meta["goal"]).snapshot()
        #: Background/cron/loop sessions run bash inside the sandbox.
        self.background = bool(stored.meta.get("background"))
        #: True while a /goal continuation runs: nobody is watching, so bash is sandboxed even in a foreground session.
        self.goal_continuation = False
        #: what the scope gate made of the latest prompt (None: no gate ran), so an implicit goal whose prompt it rates
        #: trivial, or whose plan was refused or fanned out, ends after its first turn, unjudged (see _run_turn_locked)
        self.regate = False  # this turn's goal had its plan refused: the scope gate plans and asks again
        self.goal_own_turn = False  # this turn's prompt is the goal's own (kick, resume, continuation)
        self.turn_gate: GateResult | None = None
        #: what this turn's fan-out did (its workers' tests and edits, the merges and the merge tests), for the goal
        #: judge: the turn's stored messages hold only the task and the fan-out's summary (see _run_one_turn)
        self.fanout_evidence: TurnEvidence | None = None
        self.reliability: Reliability | None = None
        #: Why NetWatch did not start ("" while it runs): offline pause/resume is off for this session until it does.
        self.offline_protection_error = ""
        #: the "no sandbox" notice is showing (auto/yolo bash without a usable bwrap); cleared when the mode leaves them
        self.unsandboxed_notice = False
        #: the "started in your home directory" notice was shown (once per session in this process)
        self.home_notice = False
        #: paused = waiting on the network/provider; the session still counts as working.
        self.paused = False
        self.paused_since = 0.0
        self.pause_text = ""
        #: Set when the loop guard or a budget stopped the turn; cleared on the next prompt.
        self.needs_input = False
        #: (provider, model) of the latest router attempt, for usage rows.
        self.last_entry: tuple[str, str] = ("", "")
        #: the turn's answering entry and the entries its calls passed over (router ``route``), for message.complete
        self.turn_route: dict[str, Any] = {}
        #: M4a: tier and task kind of the call in flight (for usage rows); /scope override for the next task.
        self.last_tier = "main"
        self.current_kind = "interactive_turn"
        #: M1: id of the turn in flight (usage rows carry it, so per-turn totals add up); "" between turns.
        self.turn_id = ""
        #: The user stopped the turn in flight (/stop, Esc: ``interrupt_turn``); reset when the next turn starts. A
        #: cancellation without it (daemon stop, deleted session) is not the user's verdict on the work (issue #140).
        #: A session held by the agent view's ``x`` (``hold_session``) still reads stopped after a daemon restart.
        self.user_stopped = bool(stored.meta.get("held"))
        #: The turn in flight was ended by its job's cycle timeout (``time_out_turn``), which is not a stop: its goal
        #: stays active. A user's stop meanwhile clears it.
        self.timed_out = False
        #: The job precheck that runs before a turn (no turn_task yet), and whether it was stopped
        #: (``stop_precheck``): then no turn follows.
        self.precheck_task: asyncio.Task[Any] | None = None
        self.precheck_stopped = False
        #: ``pause_task`` while a turn runs: the turn ends before its next model call.
        self.pausing = False
        #: The turn in flight already ended as "paused": no step of it will go on.
        self.pause_ended = False
        #: Approval prompts of the turn in flight the user answered "deny".
        self.turn_denials = 0
        #: Requests in a row nobody answered, and what they are counted against (goal, files changed so far): see
        #: ``_block_on_timeout``.
        self.unanswered = 0
        self.unanswered_mark: tuple[float, int] = (0.0, 0)
        #: Advisor consultations of the turn in flight (``autonomy.advisor_max_calls`` caps them).
        self.advisor_calls = 0
        #: The latest permission asks and how they were answered (the permissions hub's Recent list); lives as long as
        #: the session, not the turn.
        self.asks = AskRing()
        self.scope_override: str | None = None
        #: Estimated tokens of the system prompt + tool schemas of this session's latest loop (0 = none built yet).
        self.overhead_tokens = 0
        #: Warns once when the provider's prompt cache stops hitting (see k3code.cache_watch).
        self.cache_watch = CacheWatch()
        #: The file checkpoints of the turn in flight, shared by every loop the turn builds (see _run_turn).
        self.checkpoint_turn: checkpoints.Turn | None = None
        #: Real tokens per estimated token, learned from this session's provider reports (shared by its loops).
        self.calibration = TokenCalibration()
        #: Provider-reported prompt tokens of the session's last model request (0 = none yet, or stale after a
        #: compaction or an /undo): the size of the context as the provider counted it.
        self.last_prompt_tokens = 0
        #: /advisor text awaiting "accept" (kept out of the main context until then).
        self.pending_advisor: str = ""
        #: Tool installers run on each turn's registry (loop sessions add ``schedule_next``).
        self.extra_tools: list[Callable[[Any], None]] = []
        #: the SessionStart hooks ran for this session in this process
        self.hooks_started = False
        #: Outcome of the last turn (``completed`` / ``failed``); cleared when a new turn starts.
        self.run_result: str | None = None
        #: What the last turn ended with, for the cron/loop runners.
        self.last_error = ""
        self.last_exc: BaseException | None = None
        self.last_api_calls = 0
        self.tick_started = 0.0  # when the running `k3code task` tick began (run_prompt); 0 outside one
        #: Task kind for the next unattended turn (``loop_tick`` / ``cron_job`` / ``background_turn``).
        self.task_kind: str = ""
        #: /go after /ultraplan: {task, plan, path}; consumed by the next turn's scope gate.
        self.preapproved_plan: dict[str, Any] | None = None
        #: What the session's first prompt read of the inputs that change under it (``prompting.prompt_sections``):
        #: the base prompt, the custom style text, the skills index, the MCP section, the learned tail (memory files,
        #: learned notes, facts, gotchas, overlay) and the agent types the ``task`` tool names. Skill and agent files,
        #: MCP connections and the background review and distill change those mid-session, and the prompt must stay the
        #: cached prefix until the conversation is rewritten anyway or the user changes an input on purpose.
        self.prompt_frozen: dict[str, Any] = {}

    @property
    def system_prompt(self) -> str:
        """The base prompt for the provider block this session's turns try first; per-turn extras are added by
        build_system_prompt."""
        config = self.server.config
        return session_base_prompt(config, active_provider(config, self.stored.provider), self.prompt_frozen)

    def refresh_prompt_inputs(self, *slots: str) -> None:
        """Read the prompt's snapshot afresh at the next loop: all of it when the conversation was rewritten
        (compaction, /clear), the session moved to another project or the user changed its memory on purpose
        (/memory add); only ``slots`` (``style``, ``skills``, ``mcp``, ``learned``) after a command that changed
        those (/output-style, /reload-skills, /mcp reload, /reload). The agent types go with ``skills``: both are
        files the user adds."""
        if not slots:
            self.prompt_frozen.clear()
            self.cache_watch.reset()  # a rewritten conversation is a new cache prefix: its first call is a miss
        for slot in slots:
            self.prompt_frozen.pop(slot, None)
        if not slots or "skills" in slots:
            self.prompt_frozen.pop("agents", None)
            self.server.subagents.reload_types()

    @property
    def unattended(self) -> bool:
        """A run nobody watches (background, cron/loop/automation task, goal continuation): it asks nobody anything."""
        return bool(self.background or self.task_kind or self.goal_continuation)

    @property
    def no_subagents(self) -> bool:
        """This session does all its work itself: no sub-agent, ACP agent, fan-out, ultra mode or further background
        session (``prompt.background`` with ``no_subagents``, as k3task sends). In the meta, so a resume keeps it."""
        return bool(self.stored.meta.get("no_subagents"))

    @property
    def task_paused(self) -> bool:
        """The user paused this task (``pause_task``). In the meta, so it outlives a daemon restart; a session that a
        `k3code task` job ticks in is paused when that job is, whatever paused it (a budget too). Not ``paused``, which
        is a turn waiting on the network."""
        job = self.server.task_job(self)
        return job["state"] == "paused" if job is not None else bool(self.stored.meta.get("task_paused"))

    @property
    def task_over(self) -> bool:
        """The `k3code task` job that ticks in this session was stopped or failed: nothing unattended runs here until
        ``/jobs bg`` starts it again. A ``done`` job finished its work and holds nothing back."""
        job = self.server.task_job(self)
        return job is not None and job["state"] in ("stopped", "failed")

    def stop_precheck(self) -> None:
        """End the job precheck that runs in this session, if any: no turn follows it."""
        if self.precheck_task is not None:
            self.precheck_stopped = True  # also when it just ended: its turn has not started
            self.precheck_task.cancel()

    @property
    def turn_in_flight(self) -> bool:
        """A turn owns this session: it streams, or its task still runs (scope gate, compaction, the goal judge, the
        goal check, the advisor: ``streaming`` is False there). Anything that starts a turn, or evicts or idles the
        session, must test this, not ``streaming``."""
        return self.streaming or (self.turn_task is not None and not self.turn_task.done())

    @property
    def state(self) -> str:
        """``working`` (also while paused), ``needs_input``, ``completed``/``failed`` (last turn) or ``idle``."""
        if self.server.has_open_request(self.session_id):
            return "needs_input"
        if self.needs_input:  # a wandering stop the goal goes on after asks nobody anything
            return "working" if self.server._wander_goes_on(self) else "needs_input"
        if self.streaming:
            return "working"
        return self.run_result or "idle"

    def emit(self, event_type: str, payload: dict[str, Any] | None = None, importance: str | None = None) -> None:
        """Send an event to every client attached to this session."""
        self.server.emit(event_type, payload, session=self, importance=importance)

    @property
    def messages(self) -> list[dict[str, Any]]:
        return self.stored.messages

    @messages.setter
    def messages(self, value: list[dict[str, Any]]) -> None:
        self.stored.messages = value

    def set_mode(self, mode: PermissionMode) -> None:
        """Switch permission mode, persist it, and tell the client."""
        self.perms.mode = mode
        self.stored.meta["mode"] = mode.value
        self.server.store.save(self.stored)
        self.emit("session.info", self.live_info())
        if self.unsandboxed_notice and mode not in (PermissionMode.AUTO, PermissionMode.YOLO):
            self.unsandboxed_notice = False
            self.emit("notification.clear", {"key": self.UNSANDBOXED_KEY}, importance="essential")

    #: Notification key of the "no sandbox" warning (see notify_unsandboxed).
    UNSANDBOXED_KEY = "k3.sandbox.unusable"

    #: Notification key of the "started in your home directory" notice (see notify_home_started).
    HOME_KEY = "k3.session.home"
    HOME_NOTICE = (
        "k3code started in your home directory: no sandbox here (auto asks before each command, yolo runs them all). "
        "Start it inside a project for full auto mode"
    )

    def notify_home_started(self) -> None:
        """Tell the clients, once per session, that its cwd is $HOME (bash there asks unless a rule allows it)."""
        if self.home_notice:
            return
        self.home_notice = True
        self.emit(
            "notification.show",
            {"text": self.HOME_NOTICE, "level": "warn", "key": self.HOME_KEY, "session_id": self.session_id},
            importance="essential",
        )

    def notify_unsandboxed(self) -> None:
        """Tell the clients that this auto/yolo session's bash runs without the sandbox (bwrap is unusable here). The
        notice is sticky: it stays until the mode leaves auto/yolo."""
        from k3code.reliability import sandbox

        if sandbox.disabled():
            text = "⚠ The sandbox is off (your choice), so every command runs on this machine. See /doctor."
        else:
            if self.perms.mode == PermissionMode.YOLO:
                what = "yolo mode runs every command on this machine"
            else:
                what = "auto mode asks before each command it would have run in the sandbox"
            text = (
                "⚠ No sandbox here (bubblewrap is unusable, or the session's root is your home directory or "
                f"above), so {what}. See /doctor."
            )
        self.unsandboxed_notice = True
        self.emit(
            "notification.show",
            {
                "text": text,
                "level": "warn",
                "kind": "sticky",
                "key": self.UNSANDBOXED_KEY,
                "session_id": self.session_id,
            },
            importance="essential",
        )

    @property
    def history(self) -> list[Message]:
        """Stored messages as provider Messages, system entry excluded."""
        out: list[Message] = []
        for m in self.stored.messages:
            role = m.get("role")
            if role == "system" or not role:
                continue
            out.append(
                Message(
                    role=role,
                    content=m.get("content"),
                    tool_call_id=m.get("tool_call_id"),
                    name=m.get("name"),
                    # Without these the next turn sent `tool` results with no assistant tool_calls: HTTP 400 on
                    # OpenAI-compatible and Anthropic providers, for every session that had used a tool.
                    tool_calls=[
                        ToolCall(
                            id=str(tc.get("id") or ""),
                            name=str(tc.get("name") or ""),
                            arguments=dict(tc.get("arguments") or {}),
                            raw_arguments=tc.get("raw_arguments"),
                        )
                        for tc in (m.get("tool_calls") or [])
                    ],
                    # kept for the next turn's persist (the history is re-stored from these): never sent to a provider
                    meta=m.get("meta") if isinstance(m.get("meta"), dict) else None,
                )
            )
        return out

    def _pin_settings(self) -> None:
        """Give the session its own model, provider, context windows and compaction policy, once.

        What it left open followed the shared config, so making something the default from one session changed every
        other one. A default is what a session starts with; from then on only the session itself changes it."""
        config, stored = self.server.config, self.stored
        known = stored.provider in [p.name for p in config.providers] or not config.providers
        if stored.model and stored.provider and known and "defaults" in stored.meta:
            return
        stored.model = stored.model or config.default_model
        if not (stored.provider and known):  # also a block that is gone: move once, then stay there
            stored.provider = active_provider(config)
        stored.meta.setdefault("defaults", session_defaults(config))
        if stored.messages:  # an empty session keeps its pins with its first save
            self.server.store.save_settings(stored)

    def live_info(self) -> dict[str, Any]:
        """SessionLiveInfo payload for session.create/resume/activate results."""
        config = self.server.config
        key = self.stored.model or config.default_model
        return {
            "model": _model_label(config, key, self.stored.provider),
            "model_key": key,
            "version": build_version(),  # the banner: which build this daemon started as
            "tools": self._tools_info(),
            "skills": self._skills_info(),
            "provider": self.stored.provider,
            "reasoning_effort": self.reasoning_effort,
            "ultra_mode": self.ultra_mode,
            "approval_mode": self.perms.mode.value,
            "mode": self.perms.mode.value,
            "yolo": self.perms.mode == PermissionMode.YOLO,
            "add_dirs": list(self.perms.add_dirs),
            "cwd": _norm_cwd(self.stored.cwd),
            "title": self.stored.title,
            "stored_session_id": self.session_id,
            "running": self.streaming,
            "state": self.state,
            "paused": self.paused,
            "background": self.background,
        }

    def _tools_info(self) -> dict[str, list[str]]:
        """Tool names by group for the TUI's banner (built once per session; MCP tools are added live)."""
        if self._tools_cache is None:
            reg = build_tool_registry()
            register_skill_tool(reg, self.perms.cwd, list(self.server.config.skills.roots))
            register_web_tools(reg, self.server.config)
            register_task_tools(reg, self.server, self, depth=1)
            register_agent_tools(reg, self.server, self)
            groups: dict[str, list[str]] = {}
            for name in reg.names():
                groups.setdefault(_TOOL_GROUPS.get(name, "agent"), []).append(name)
            self._tools_cache = groups
        out = dict(self._tools_cache)
        mcp = [t.qualified for t in self.server.mcp.tools()] if self.server.mcp else []
        if mcp:
            out["mcp"] = mcp
        return out

    def _skills_info(self) -> dict[str, list[str]]:
        if self._skills_cache is None:
            try:
                found = skills_mod.discover(self.perms.cwd, list(self.server.config.skills.roots))
            except OSError:
                found = []
            self._skills_cache = {"skills": sorted(sk.name for sk in found)} if found else {}
        return self._skills_cache


#: ChainExhausted.last_reason -> the TUI's turn-failure code (tui/src/app/userMessages.ts TURN_CODE_COPY).
_FAILURE_CODES = {
    "auth": "auth",
    "quota": "billing",
    "rate_limit": "rate_limit",
    "bad_request": "model_not_found",
    "timeout": "timeout",
    "server": "server_error",
    "context_overflow": "context_overflow",
}


def _error_surface(exc: BaseException | None) -> dict[str, Any] | None:
    """What the TUI needs to explain a failed turn: a code it has copy for, and whether /retry can help."""
    if isinstance(exc, AllProvidersUnreachable):
        return {"layer": "endpoint", "retryable": True}
    if isinstance(exc, ContextOverflow):
        return {"code": "context_overflow", "retryable": True}
    if isinstance(exc, ChainExhausted):
        reason = exc.last_reason or "unknown"
        surface: dict[str, Any] = {"layer": "provider", "retryable": reason not in PERMANENT_REASONS}
        if reason in _FAILURE_CODES:
            surface["code"] = _FAILURE_CODES[reason]
        return surface
    if isinstance(exc, DiskGuardFull):
        return {"layer": "disk", "retryable": True}
    return {"layer": "gateway", "retryable": True} if exc is not None else None


_TOOL_GROUPS = {
    "read": "files",
    "write": "files",
    "edit": "files",
    "glob": "files",
    "grep": "files",
    "bash": "shell",
    "todo": "planning",
    "exit_plan": "planning",
    "web_search": "web",
    "web_fetch": "web",
}


def _first_model_id(spec: str | list[str]) -> str:
    return (spec[0] if spec else "") if isinstance(spec, list) else spec


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _one_line(text: str, limit: int) -> str:
    """``text`` on one line for a list row: control characters (an escape sequence pasted into a prompt) and runs of
    whitespace become one space, cut at ``limit``."""
    return " ".join(_CONTROL_CHARS.sub(" ", text).split())[:limit]


def _model_label(config: Any, key: str, provider: str = "") -> str:
    """The model id the active provider block (``provider``, the session's /provider pick, else ``default_provider``,
    else the first block) uses for ``key`` (what the user recognises), else the key itself.

    Uses the same ``tier_model_specs(Tier.MAIN)`` lookup as ``_active_model`` so the label always names the model a
    turn goes to (issue #365): the old ``_resolve_model_specs`` ignored ``tiers.main``.
    """
    specs = tier_model_specs(config, Tier.MAIN, key=key) if config.providers else []
    name = active_provider(config, provider)
    first = next((s for p, s in zip(config.providers, specs, strict=False) if p.name == name), "")
    return str(_first_model_id(first) or key)


#: How many recent messages stay when a session's older messages are folded into a summary. When that happens is
#: context_budget.compact_threshold: context.compact_at_ratio of the active model's window, or compact_at_tokens.
CONTEXT_DEFAULTS: dict[str, Any] = {"keep_messages": 8, "compact_input_chars": 60_000}


def _estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """Rough size of what a conversation sends (~4 bytes per token), tool calls included.

    Counted in UTF-8 bytes like ``context_budget.message_tokens``, which the loop pairs with the provider's own count:
    the calibration ratio learned there is applied here, so the two must measure the same way (CJK text is 3 bytes a
    character, and 3-4 times more tokens than a character count says).

    Tool results are counted as the model receives them (head+tail clip), so the stored full text does not trigger
    compaction early; everything else is counted as stored.
    """
    nbytes = 0
    for m in messages:
        c = m.get("content")
        if m.get("role") == "tool" and isinstance(c, str):
            c = clip_for_model(m.get("name"), c)
        nbytes += (
            len(c.encode("utf-8"))
            if isinstance(c, str)
            else len(json.dumps(c, ensure_ascii=False).encode())
            if c
            else 0
        )
        if m.get("tool_calls"):
            nbytes += len(json.dumps(m["tool_calls"], ensure_ascii=False).encode("utf-8"))
    return nbytes // 4


def _socket_is_live(path: Path) -> bool:
    """True when something accepts connections on the Unix socket ``path`` (as opposed to a stale file)."""
    import socket as _socket

    probe = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    probe.settimeout(1.0)
    try:
        probe.connect(str(path))
        return True
    except (ConnectionRefusedError, FileNotFoundError):
        return False
    except OSError:
        return False
    finally:
        probe.close()


#: A finished (completed/failed) live session stays in the active list this many seconds, and at most this many of
#: them do (newest first). Neither deletes anything: the session is still live and stored, it just leaves the strip.
_COMPLETED_LIVE_TTL_S = 1800.0
_COMPLETED_LIVE_MAX = 20


class Client:
    """One attached JSON-RPC peer (the stdio pipe, or one Unix-socket connection)."""

    def __init__(self, send: Callable[[str], None], name: str = "stdio", *, authenticated: bool = False) -> None:
        self.send = send
        self.name = name
        self.session_id: str | None = None
        #: The project (normalised cwd) this client last asked ``session.active_list`` for; scopes its pushed snapshots.
        self.cwd: str | None = None
        self.closed = False
        self.send_failed = False  # a failed send was already logged at warning; later ones log at debug
        self.pending_bytes = 0  # queued for the peer but not yet accepted by its socket (see MAX_CLIENT_BACKLOG)
        self.close_peer: Callable[[], None] | None = None  # drops the connection (socket clients)
        #: May call any method, not only OPEN_METHODS, and answer approvals: the stdio pipe, a socket peer after auth.
        self.authenticated = authenticated
        self.in_flight = 0  # running CONCURRENT_METHODS tasks of this client (capped at MAX_CONCURRENT_PER_CLIENT)


#: The client whose request is being handled (so replies and "current session" resolve per client).
_ctx_client: contextvars.ContextVar[Client | None] = contextvars.ContextVar("k3_client", default=None)
#: The session a turn task is running, so router/reliability events reach its clients.
_ctx_session: contextvars.ContextVar[LiveSession | None] = contextvars.ContextVar("k3_session", default=None)
#: Workspace the client named with ``slash.exec {cwd}`` (``/bg`` from a TUI attached to a daemon launched elsewhere).
_ctx_cwd: contextvars.ContextVar[str | None] = contextvars.ContextVar("k3_cwd", default=None)


class GatewayServer:
    """Owns the transports (stdio and/or Unix socket), the live sessions, the router and the session store."""

    def __init__(
        self,
        *,
        stdin: asyncio.StreamReader | None = None,
        stdout: Any = None,
        config: Settings | None = None,
        store: SessionStore | None = None,
    ) -> None:
        self.config = config or load_config(project_dir=default_project_dir())
        #: config keys the files held at the last read (apply_file_config resets the ones that have since gone)
        self._file_keys: set[str] = _file_keys(default_project_dir())
        self.store = store or SessionStore(self._home() / "sessions.db")
        self.store.pin_defaults(self.config.default_model, active_provider(self.config), session_defaults(self.config))
        self._stdin = stdin
        self._stdout = stdout
        self.commands: CommandRegistry = build_commands()
        self.live: dict[str, LiveSession] = {}
        #: One NetWatch for the whole daemon (#109): every session's reliability bundle shares it, so there is a single
        #: monitor loop and a single nmcli poll instead of a pair per session. None when netwatch is off in the config.
        #: Built on first use (``_shared_netwatch``); the bundles refcount it, so it polls only while a session is live.
        self._netwatch: Any = None
        self._netwatch_built = False
        self.mcp = McpManager(mcpjson.merged(self.config.mcp.servers, default_project_dir()))
        #: Notices the start-up MCP warm-up took; the first turn shows them (there was no turn yet to show them in).
        self._mcp_notices: list[tuple[str, str]] = []
        # one pooled client, cache and rate budget per gateway, shared by every session's web tools
        self.web_fetcher = WebFetcher.from_config(self.config.research, self.config.web)
        self.browser = BrowserManager.from_config(self.config)  # launched on first use, never at start-up
        self.goal_judge: Any = None  # test hook: a goals.Judge, async (goal, last_text, TurnEvidence) -> verdict tuple
        self.providers: list[Any] = []
        self._provider_sigs: list[dict[str, Any]] = []  # provider_signature of the entries self.providers came from
        self._retiring: dict[int, Any] = {}  # replaced providers not closed yet (id -> provider), see _retire_providers
        self.router: Router | None = None
        self.cooldowns = CooldownStore(path=self._home() / "cooldowns.json")
        self._running = False
        self._server_request_futures: dict[str, asyncio.Future[dict[str, Any]]] = {}
        #: Server→client requests still unanswered: id → (session_id, frame). Re-sent on attach.
        self._open_requests: dict[str, tuple[str, str]] = {}
        self.menu_tasks: dict[str, asyncio.Task[None]] = {}  # the open command menu of a session (commands/menu.py)
        self._active_list_pending = False
        self._stdio_client = Client(lambda line: self._write(line), authenticated=True)  # our parent's own pipe
        #: k3 panes (tuios) link: set only when this gateway runs inside a pane ($TUIOS_SOCKET + $TUIOS_PANE_ID)
        self._loop: asyncio.AbstractEventLoop | None = None
        self.panes = self._make_panes()
        self.clients: list[Client] = [self._stdio_client]
        self._socket_server: asyncio.AbstractServer | None = None
        self._stop = asyncio.Event()
        #: Ring buffer of recent events (for /debug dump); ``debug`` also logs each one.
        self.event_log: deque[dict[str, Any]] = deque(maxlen=500)
        self.debug = False
        #: Set by the daemon in restart-storm safe mode: no background work starts.
        self.background_paused = False
        self.safe_mode_notice = ""
        #: ``/daemon pause``: a persisted global halt (k3code.halt); loaded here so it survives a restart.
        self.halt: Halt | None = load_halt(self._home())
        #: Waits for a person (approvals, paused goals) survive a restart here until a client takes them.
        self.blockers = BlockerStore(self._home() / "blockers.db")
        self.approval_timeout_s = APPROVAL_TIMEOUT_S
        #: Set by a graceful stop: a turn cancelled now pauses its goal as "daemon restart" (boot resumes it).
        self.stopping = False
        self._client_seq = 0
        self.usage = UsageDB(self._home() / "usage.db")
        self.gamify = Gamify(lambda: self.config.gamify, self._emit_gamify)
        self.artifacts = ArtifactStore(self._home() / "artifacts.db")
        self._tiers: TierRouters | None = None
        self._router_cache: dict[Any, TierRouters] = {}  # one TierRouters per model key [and first block]
        self._side_tasks: set[asyncio.Task[Any]] = set()  # fire-and-forget work (titles, hooks); close() cancels these
        self._idle_sweeper: asyncio.Task[None] | None = None
        #: (provider, model) of the most recent router attempt on any task (side calls read it).
        self.last_attempt: tuple[str, str] = ("", "")
        self.model_caller = ModelCaller(
            self.routers_for,
            self.config,
            self.usage,
            emit=lambda t, p: self.emit(t, p),
            last_attempt=lambda: self.last_attempt,
            turn_of=self._turn_of,
        )
        self.autonomy = PlanFirst(self)
        self.learning = LearningHub(self, self.autonomy.proposals)
        #: Automation engine (loops, cron, triggers); started by the daemon or on the first /loop|/schedule.
        self.automation: Any = None
        self.last_user_activity = time.time()
        self.subagents = SubagentManager(self)
        self.fanout = FanoutExecutor(self)
        self.ultra = Ultra(self)
        self.research = Research(self)
        self.research_tools: Any = None  # test seam: replaces the MCP/built-in search+fetch provider

    # ── session registry ──────────────────────────────────────────────

    @property
    def session(self) -> LiveSession | None:
        """The current client's session."""
        client = _ctx_client.get() or self._stdio_client
        return self.live.get(client.session_id) if client.session_id else None

    @session.setter
    def session(self, live: LiveSession | None) -> None:
        client = _ctx_client.get() or self._stdio_client
        if live is None:
            client.session_id = None
            return
        self.live[live.session_id] = live
        self.active_list_changed()
        self.attach(client, live)

    def has_open_request(self, session_id: str) -> bool:
        """An approval/clarify request of this session is waiting for an answer (the session needs input)."""
        return any(sid == session_id for sid, _ in self._open_requests.values())

    async def close_live(self, sid: str, *, disposable_only: bool = False) -> dict[str, Any]:
        """Drop ``sid`` from the live registry (its stored copy stays resumable) unless it is in use: a turn owns it,
        it runs in the background, it waits for an answer, or a client is on it.

        ``disposable_only`` (its last client just left, or the caller switched away from it) also keeps every session
        with something in it or behind it: a message, an automation origin, a finished-run state, queued input, a
        running sub-agent, an active loop or automation bound to it. Its stored row stays either way (the session's
        settings live there, and an empty row is invisible to auto-resume and the project's earlier sessions).
        """
        live = self.live.get(sid)
        if live is None:
            return {"closed": False, "reason": "not live"}
        if (
            live.turn_in_flight
            or live.background
            or live.needs_input
            or self.has_open_request(sid)
            or any(c.session_id == sid for c in self.clients)
        ):
            return {"closed": False, "reason": "still in use"}
        if disposable_only and (
            live.stored.messages
            or live.state != "idle"
            or live.stored.meta.get("origin") == "automation"
            or live.pending_prompts
            or live.steer_queue
            or any(not h.done for h in self.subagents.for_session(sid))
            or (self.automation is not None and self.automation.bound_to(sid))
        ):
            return {"closed": False, "reason": "not disposable"}
        self.live.pop(sid, None)
        self.active_list_changed()
        self.fire_hook_soon(live, "SessionEnd", {"reason": "closed"})
        self.learning.settle_turns(sid)  # the session ended: its last turn can no longer be undone
        await tool_jobs.reap(sid)  # background bash jobs end with their session
        if live.reliability is not None:
            await live.reliability.stop()
        return {"closed": True}

    def attach(self, client: Client, live: LiveSession, *, replay_delay: float = 0.0) -> None:
        """Point ``client`` at ``live`` and replay any approvals it is still waiting on.

        ``replay_delay`` > 0 sends them a moment later, so a client that resets its view when the
        ``session.activate``/``session.resume`` response arrives does not drop the replayed dialog.
        """
        client.session_id = live.session_id

        def replay() -> None:
            for req_id, (sid, frame) in list(self._open_requests.items()):
                if sid == live.session_id and client.session_id == live.session_id:
                    client.send(frame)
                    logger.debug("re-sent open request %s to %s", req_id, client.name)

        if replay_delay > 0:
            asyncio.get_running_loop().call_later(replay_delay, replay)
        else:
            replay()

    def live_for(self, stored: Any) -> LiveSession:
        """The running LiveSession for a stored session (created on first use)."""
        live = self.live.get(stored.session_id)
        if live is None:
            live = LiveSession(stored.session_id, stored, self)
            self.live[stored.session_id] = live
            self.active_list_changed()
        return live

    @property
    def sessions(self) -> Any:
        """Mapping-like view over live sessions (``get(session_id)``) for command handlers."""
        server = self

        class _View:
            def get(self, session_id: str | None) -> LiveSession | None:
                return server._session_for(session_id)

        return _View()

    @staticmethod
    def _home() -> Path:
        return Path(os.environ.get("K3CODE_HOME", str(Path.home() / ".k3code"))).expanduser()

    # ── transport ─────────────────────────────────────────────────────

    def _make_panes(self) -> Any:
        from k3code.integrations.panes import PaneLink

        return PaneLink.from_env(inject=self._pane_inject)

    def _pane_inject(self, req_id: str, method: str, result: dict[str, Any]) -> None:
        """The tuios Inbox answered a request: resolve it as if the TUI had (callable from any thread)."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        def resolve() -> None:
            sid = (self._open_requests.get(req_id) or ("", ""))[0]
            if req_id not in self._server_request_futures:
                return  # already answered in the pane
            self._resolve_server_request(req_id, {"result": result})
            cancel = encode_server_request(
                "request.cancel", {"id": req_id, "method": method, "reason": "answered in the Inbox"}
            )
            for c in self.clients:
                if c.session_id == sid and c is self._stdio_client:
                    self._send(c, cancel)

        loop.call_soon_threadsafe(resolve)

    def _write(self, line: str) -> None:
        """One JSON frame to stdout (the stdio client's sink). Only frames ever land here."""
        if self.panes is not None:
            self.panes.on_server_line(line)
        out = self._stdout
        if out is None:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
        elif hasattr(out, "write"):
            out.write(line + "\n")
            out.flush()

    def _send(self, client: Client, line: str) -> None:
        if client.closed:
            return
        try:
            client.send(line)
        except Exception:  # noqa: BLE001 - a dead peer must never break the sender
            if not client.send_failed:
                client.send_failed = True
                logger.warning("send to %s failed", client.name, exc_info=True)
            else:
                logger.debug("send to %s failed", client.name)

    def _targets(self, session: LiveSession | None) -> list[Client]:
        """Who should see an event: the session's clients; else the requester; else everyone."""
        session = session or _ctx_session.get()
        if session is not None:
            return [c for c in self.clients if c.session_id == session.session_id and not c.closed]
        current = _ctx_client.get()
        if current is not None and not current.closed:
            return [current]
        return [c for c in self.clients if not c.closed]

    def emit(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        session: LiveSession | None = None,
        importance: str | None = None,
    ) -> None:
        """Send a server→client event frame (and remember it for ``/debug``)."""
        payload = payload or {}
        sess = session or _ctx_session.get()
        record = {
            "ts": time.time(),
            "type": event_type,
            "session": sess.session_id if sess else None,
            "importance": importance,
            "payload": payload,
        }
        self.event_log.append(record)
        if self.debug:
            logger.info("event %s", json.dumps({k: v for k, v in record.items() if k != "ts"}, default=str)[:2000])
        line = encode_event(event_type, payload, importance)
        for client in self._targets(session):
            self._send(client, line)

    def _emit_gamify(self, payload: dict[str, Any], session_id: str) -> None:
        """A ``gamify.event`` toast to the session that earned it (every client when it has none, e.g. a job)."""
        live = self.live.get(session_id) if session_id else None
        if live is not None:
            live.emit("gamify.event", payload)
        else:
            self.broadcast("gamify.event", payload)

    def broadcast(self, event_type: str, payload: dict[str, Any] | None = None) -> None:
        """Send an event to every attached client, whatever session it is looking at (strip, status badge)."""
        line = encode_event(event_type, payload or {}, None)
        for client in self.clients:
            if not client.closed:
                self._send(client, line)

    def _client_cwd(self, client: Client) -> str | None:
        """The project a client's strip is scoped to: the cwd it last asked for, else its session's, else none."""
        if client.cwd:
            return client.cwd
        live = self.live.get(client.session_id) if client.session_id else None
        return _norm_cwd(live.stored.cwd) if live is not None else None

    def automation_counts(self) -> dict[str, int] | None:
        """The ``automation`` object of ``session.active_list`` (counts plus ``active``), None while no engine runs."""
        if self.automation is None:
            return None
        counts = self.automation.counts()
        return {**counts, "active": sum(counts.values())}

    def broadcast_active_list(self) -> None:
        """Push every client its own snapshot: scoped to its project, with its own session marked ``current``."""
        self._active_list_pending = False
        lines: dict[tuple[str | None, str | None], str] = {}
        automation = self.automation_counts()
        for client in self.clients:
            if client.closed:
                continue
            key = (client.session_id, self._client_cwd(client))
            if key not in lines:
                payload: dict[str, Any] = {"sessions": self._active_rows(*key)}
                if automation is not None:
                    payload["automation"] = automation
                lines[key] = encode_event("session.active_list", payload, None)
            self._send(client, lines[key])

    def active_list_changed(self) -> None:
        """A row's state changed (turn start/end, needs_input, approval, pause, title, session added/removed): push
        the strip once. Calls in the same loop tick coalesce into one ``broadcast_active_list``."""
        if self._active_list_pending:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.broadcast_active_list()
            return
        self._active_list_pending = True
        loop.call_soon(self.broadcast_active_list)

    async def ensure_automation(self) -> Any:
        """The automation engine, started on first use (the daemon starts it eagerly)."""
        if self.automation is None:
            from k3code.automation.engine import AutomationEngine

            self.automation = AutomationEngine(self)
            await self.automation.start()
        return self.automation

    def _reply(self, client: Client, line: str) -> None:
        self._send(client, line)

    # ── lifecycle ─────────────────────────────────────────────────────

    async def serve(self, *, stdio: bool = True, socket_path: Path | str | None = None) -> None:
        """Serve stdio until EOF and/or a Unix socket until :meth:`request_stop`."""
        self._running = True
        if not stdio:
            self.clients.remove(self._stdio_client)
        # connect the MCP servers while the person is still typing: the first prompt otherwise waits up to
        # mcp.turn_wait_s for them (ensure_started is idempotent and single-flight)
        warm = asyncio.get_running_loop().create_task(self._warm_mcp(), name="k3-mcp-warm")
        self._idle_sweeper = asyncio.get_running_loop().create_task(self._idle_sweep_loop(), name="k3-idle-sweeper")
        reaper = asyncio.get_running_loop().create_task(self._reap_at_start(), name="k3-worktree-reaper")
        try:
            if socket_path is not None:
                await self.start_socket(socket_path)
            if stdio:
                await self._serve_stdio()
                if socket_path is None:
                    self.shutdown()
                    return
            await self._stop.wait()
            await self.stop_socket()
            self.shutdown()
        finally:
            warm.cancel()
            self._idle_sweeper.cancel()
            reaper.cancel()

    async def _warm_mcp(self) -> None:
        """Start the configured MCP servers before the first prompt asks for them; keep their notices for it."""
        try:
            self._mcp_notices.extend(await self.mcp.ensure_started(wait=0))
        except Exception:  # noqa: BLE001 - warming is an optimization; the turn starts them anyway
            logger.exception("warming the MCP servers failed")

    async def _mcp_start(self, wait: float) -> list[tuple[str, str]]:
        """``ensure_started(wait)`` plus the notices the warm-up took (it had no turn to show them in)."""
        notices, self._mcp_notices = self._mcp_notices, []
        return [*notices, *await self.mcp.ensure_started(wait=wait)]

    #: How many of the newest sessions' working directories the start-up reap looks at.
    REAP_SESSIONS = 200

    async def _reap_at_start(self) -> None:
        try:  # housekeeping: it must never hurt the gateway it runs in, but a failure must be visible
            await self.reap_orphan_worktrees()
        except Exception:
            logger.exception("reaping orphaned worktrees failed")

    async def reap_orphan_worktrees(self) -> None:
        """Reap what fan-out and sub-agent workers left behind when their process died (``worktree.reap``), in each
        repository these sessions worked in: nothing else removes a dead worker's checkout and branch."""
        cwds = dict.fromkeys(cwd for _, cwd in self.store.worked_in(limit=self.REAP_SESSIONS, archived=None) if cwd)
        for cwd in cwds:
            if not Path(cwd).is_dir():
                continue
            reaped = await wt_mod.reap(cwd)
            if reaped is not None and (reaped.worktrees or reaped.merged or reaped.expired):
                logger.info(
                    "reaped in %s: %d orphaned worktree(s), %d merged and %d expired k3/* branch(es)",
                    reaped.repo,
                    len(reaped.worktrees),
                    len(reaped.merged),
                    len(reaped.expired),
                )

    async def _serve_stdio(self) -> None:
        loop = asyncio.get_running_loop()
        reader = self._stdin
        if reader is None:
            reader = asyncio.StreamReader(limit=MAX_FRAME_BYTES)
            await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)

        self._send_ready(self._stdio_client)

        while self._running:
            line = await self._read_frame(reader, self._stdio_client)
            if line is None:
                continue
            if not line:
                logger.info("stdin EOF; gateway stdio detached")
                break
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            await self._take_frame(text, self._stdio_client, self._side_tasks)

    async def start_socket(self, path: Path | str) -> None:
        """Listen on a Unix socket: one JSON-RPC connection per client, sessions shared."""
        path = Path(path)
        gw_auth.prepare_socket_dir(path)  # the default run dir is made 0700; a custom one is only checked
        if path.exists():
            if _socket_is_live(path):
                raise RuntimeError(f"{path} is served by another process; not taking it over")
            path.unlink()  # stale socket from a crashed daemon
        # The token exists before the socket does: a client that sees the socket can authenticate.
        self._auth_token = gw_auth.write_token(path)
        old_umask = os.umask(0o077)  # the socket is born 0600: no window in which another user can connect
        try:
            self._socket_server = await asyncio.start_unix_server(
                self._on_connect, path=str(path), limit=MAX_FRAME_BYTES
            )
        finally:
            os.umask(old_umask)
        os.chmod(path, 0o600)
        self.socket_path = path
        self._socket_ino = os.stat(path).st_ino  # so stop_socket only removes the socket this process created

    async def stop_socket(self) -> None:
        if self._socket_server is not None:
            self._socket_server.close()
            # wait_closed() blocks until every accepted connection has finished (CPython >= 3.12), and close() does
            # not touch existing ones: a graceful stop hung while any TUI was attached, systemd SIGKILLed the daemon
            # after 90 s and the shutdown work (persisting turns, stopping automations) never ran.
            for client in list(self.clients):
                if client.close_peer is not None:
                    client.closed = True
                    with contextlib.suppress(Exception):
                        client.close_peer()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._socket_server.wait_closed(), timeout=3.0)
            self._socket_server = None
        with contextlib.suppress(Exception):
            path = Path(getattr(self, "socket_path", ""))
            if path.exists() and os.stat(path).st_ino == getattr(self, "_socket_ino", None):
                path.unlink()
        if self._auth_token is not None and hasattr(self, "socket_path"):
            gw_auth.remove_token(self.socket_path, self._auth_token)

    socket_path: Path
    #: The token socket clients present with ``gateway.auth`` (None until a socket is served).
    _auth_token: str | None = None

    def request_stop(self) -> None:
        self.stopping = True
        self._stop.set()

    @property
    def halted(self) -> bool:
        """True while ``/daemon pause`` holds: no model turn, loop tick, job or sub-agent may start."""
        return self.halt is not None

    def _halt_payload(self) -> dict[str, Any]:
        return {
            "text": "Daemon halted (/daemon pause): turns, loops, jobs and sub-agents are stopped. "
            "/daemon resume to continue.",
            "level": "warning",
            "kind": "daemon",
            "key": "k3.halt",
        }

    async def halt_daemon(self, reason: str = "/daemon pause") -> int:
        """Global halt: persist it, pause every active goal, stop running turns and sub-agents.

        Returns how many running turns were stopped. Loops and jobs are not cancelled; they wait (see
        AutomationEngine._online) and continue after ``/daemon resume``.
        """
        self.halt = set_halt(self._home(), reason)
        stopped = 0
        for live in list(self.live.values()):
            mgr = self.goal_manager(live)
            if mgr.is_active():  # paused first, so the cancelled turn's own handler does not overwrite the reason
                mgr.pause("halted")
                self.emit_goal(live)
            live.stop_precheck()  # not interrupt_turn: the job is held until /daemon resume, not stopped by the user
            if live.turn_task is not None and not live.turn_task.done():
                await self.interrupt_turn(live.session_id)
                stopped += 1
        for h in list(self.subagents.handles.values()):
            self.subagents.interrupt(h.id)
        self.broadcast("notification.show", self._halt_payload())
        return stopped

    def resume_daemon(self) -> bool:
        """``/daemon resume``: clear the halt and the restart-storm safe mode; returns whether either was set.

        Goals that the halt paused stay paused (``/goal resume``): nothing restarts unattended work by itself.
        """
        was_set = self.halted or self.background_paused
        clear_halt(self._home())
        self.halt = None
        self.background_paused = False
        self.safe_mode_notice = ""
        self.broadcast("notification.clear", {"key": "k3.safe_mode"})
        self.broadcast("notification.clear", {"key": "k3.halt"})
        return was_set

    #: A peer that stopped reading (SIGSTOPped TUI, hung ssh) is dropped once this many bytes are queued for it.
    MAX_CLIENT_BACKLOG = 8 * 1024 * 1024
    #: Methods whose handler may wait for the client's own answer (clarify / approval): run as tasks, so the read loop
    #: keeps reading and can deliver that answer. Awaited inline they deadlocked their own connection.
    CONCURRENT_METHODS = frozenset({"command.dispatch", "slash.exec"})

    async def _on_connect(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        queue: asyncio.Queue[bytes] = asyncio.Queue()
        client = Client(lambda line: None, name=f"socket#{self._client_seq + 1}")

        def drop(reason: str) -> None:
            if not client.closed:
                logger.warning("dropping client %s: %s", client.name, reason)
            client.closed = True
            if client in self.clients:
                self.clients.remove(client)
            while not queue.empty():  # release the backlog of a dead peer at once
                queue.get_nowait()
            client.pending_bytes = 0
            with contextlib.suppress(Exception):
                # abort(), not close(): close() flushes the buffered data first, which a stalled peer never allows
                writer.transport.abort()

        def send(line: str) -> None:
            if client.closed:
                return
            data = (line + "\n").encode("utf-8")
            client.pending_bytes += len(data)
            if client.pending_bytes > self.MAX_CLIENT_BACKLOG:
                # transport.write() on a stalled peer is O(backlog) per call (CPython 3.12) and its buffer never
                # shrinks: every emit of every session got slower until the daemon was restarted.
                drop(f"{client.pending_bytes // 1024} KiB of events queued, the peer is not reading")
                return
            queue.put_nowait(data)

        async def pump() -> None:
            try:
                while True:
                    data = await queue.get()
                    writer.write(data)
                    await writer.drain()  # waits while the peer is slow: the backlog then grows in `queue` (bounded)
                    client.pending_bytes -= len(data)
            except OSError as exc:  # ConnectionError is a subclass: reset, broken pipe, closed transport
                drop(f"write failed: {exc!r}")

        def pump_done(task: asyncio.Task[None]) -> None:
            if task.cancelled():
                return
            exc = task.exception()  # retrieves it: no "Task exception was never retrieved"
            if exc is not None:
                drop(f"pump failed: {exc!r}")

        client.send = send
        client.close_peer = lambda: drop("daemon stopping")
        self._client_seq += 1
        client.name = f"socket#{self._client_seq}"
        self.clients.append(client)
        logger.info("client %s attached", client.name)
        pump_task = asyncio.get_running_loop().create_task(pump(), name=f"k3-pump-{client.name}")
        pump_task.add_done_callback(pump_done)
        tasks: set[asyncio.Task[None]] = set()
        try:
            self._send_ready(client)
            # The attach snapshot: every live session and its state, as an event for this client only.
            self._send(client, encode_event("session.active_list", {"sessions": self._active_rows(None)}))
            if self.safe_mode_notice:
                self._send(
                    client,
                    encode_event(
                        "notification.show",
                        {"text": self.safe_mode_notice, "level": "warning", "kind": "daemon", "key": "k3.safe_mode"},
                        "essential",
                    ),
                )
            if self.halted:
                self._send(client, encode_event("notification.show", self._halt_payload(), "essential"))
            for row in self.blockers.pending():  # blockers no client has taken yet: hand them over now
                payload = {
                    "text": row["text"],
                    "level": row["level"],
                    "kind": row["kind"],
                    "key": f"k3.blocker.{row['id']}",
                    "session_id": row["session_id"],
                    "blocker_id": row["id"],
                }
                self._send(client, encode_event("notification.show", payload, "essential"))
                self.blockers.mark_delivered(row["id"])
            while not client.closed:
                line = await self._read_frame(reader, client)
                if line is None:
                    continue
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                await self._take_frame(text, client, tasks)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            client.closed = True
            for task in list(tasks):
                task.cancel()
            pump_task.cancel()
            if client in self.clients:
                self.clients.remove(client)
            logger.info("client %s detached; its sessions keep running", client.name)
            with contextlib.suppress(Exception):
                writer.close()
            # Every TUI start creates a session so the prompt is usable; one left empty and idle by its last client
            # (TUI exit, crash, kill -9: the socket just drops) was never closed, because session.close refuses while
            # its caller is still attached. Only the live entry is dropped; the stored row stays. Not during a daemon
            # stop: close() iterates the registry across awaits.
            if client.session_id and not self.stopping:
                try:
                    if (await self.close_live(client.session_id, disposable_only=True))["closed"]:
                        logger.info("closed empty session %s: its last client left", client.session_id)
                except Exception:
                    logger.exception("closing session %s after its last client left failed", client.session_id)

    async def _read_frame(self, reader: asyncio.StreamReader, client: Client) -> bytes | None:
        """The next line from ``reader`` (b"" at EOF), or None for one longer than MAX_FRAME_BYTES: that frame is
        answered with an error and dropped, the connection stays up. Before, any line over asyncio's 64 KiB default
        (a pasted log as a prompt) raised out of the read loop: the stdio gateway exited, a socket client was cut."""
        try:
            return await reader.readline()
        except (ValueError, asyncio.LimitOverrunError) as e:
            rest_pending = "not found" in str(e)  # asyncio dropped the buffered part; the line's tail is still coming
        limit = f"{MAX_FRAME_BYTES >> 20} MiB" if MAX_FRAME_BYTES >= 1 << 20 else f"{MAX_FRAME_BYTES} bytes"
        self._reply(client, encode_error(None, INVALID_REQUEST, f"frame longer than {limit}: dropped"))
        while rest_pending:  # skip the tail, or it would be parsed as frames of its own
            try:
                tail = await reader.readline()
            except (ValueError, asyncio.LimitOverrunError) as e:
                rest_pending = "not found" in str(e)
                continue
            if not tail:
                return b""
            rest_pending = not tail.endswith(b"\n")
        return None

    async def _take_frame(self, text: str, client: Client, tasks: set[asyncio.Task[Any]]) -> None:
        """Parse a frame once and handle it: inline, or as a task for CONCURRENT_METHODS (they may wait for this very
        client's answer to a clarify or approval, so the read loop must stay free). At most MAX_CONCURRENT_PER_CLIENT
        such tasks run per client; one more is refused with an error rather than queued, which could deadlock."""
        parsed = decode_frame(text)
        obj = parsed[0]
        if obj is not None and obj.get("method") in self.CONCURRENT_METHODS:
            if client.in_flight >= MAX_CONCURRENT_PER_CLIENT:
                msg = f"too many concurrent requests on this connection (at most {MAX_CONCURRENT_PER_CLIENT})"
                self._reply(client, encode_error(obj.get("id"), TOO_MANY_REQUESTS, msg))
                return
            client.in_flight += 1

            def finished(_task: asyncio.Task[Any]) -> None:
                client.in_flight -= 1

            task = asyncio.get_running_loop().create_task(self._guarded_handle(text, client, parsed))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            task.add_done_callback(finished)
            return
        await self._guarded_handle(text, client, parsed)

    async def _guarded_handle(
        self, text: str, client: Client | None, parsed: tuple[dict[str, Any] | None, str | None] | None = None
    ) -> None:
        try:
            await self._handle_line(text, client, parsed)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("unhandled error processing frame")

    def _job_fields(self, s: LiveSession) -> dict[str, Any]:
        """``job_name``, ``job_state``, ``last_tick_at`` for the agents view when ``s`` is a job session."""
        if s.stored.meta.get("origin") != "job":
            return {}
        return self._job_fields_of(s.session_id)

    def _job_fields_of(self, session_id: str) -> dict[str, Any]:
        """The same fields for any session a job owns, live or stored; none once the job is removed."""
        if self.automation is None:
            return {}
        db = self.automation.agent_jobs.db
        job = next(iter(db.rows("agent_jobs", "session_id=?", (session_id,))), None)
        if job is None:
            return {}
        return {"job_name": job["name"], "job_state": job["state"], "last_tick_at": job["last_tick_at"]}

    def task_job(self, session: LiveSession) -> dict[str, Any] | None:
        """The `k3code task` job that ticks in ``session``; None for any other session (an external keeper's too)."""
        if session.stored.meta.get("origin") != "job" or self.automation is None:
            return None
        jobs = self.automation.agent_jobs.db.rows("agent_jobs", "session_id=?", (session.session_id,))
        # a running or paused job owns the session before one that ended; within each group the newest first
        tasks = sorted(
            (job for job in jobs if job["task"]),
            key=lambda job: (job["state"] not in ("active", "paused"), -job["created_at"]),
        )
        return tasks[0] if tasks else None

    def _active_rows(
        self, current: str | None, cwd: str | None = None, now: float | None = None
    ) -> list[dict[str, Any]]:
        """The strip's rows. ``cwd`` (normalised) keeps only that project's sessions and their sub-agents. A finished
        (completed/failed) session stays listed for ``_COMPLETED_LIVE_TTL_S`` and at most ``_COMPLETED_LIVE_MAX`` of
        them, newest first: it is still live and resumable, it just stops crowding the strip and the agent view."""
        now = time.time() if now is None else now
        rows = []
        scope_ids: set[str] = set()
        finished = 0
        for s in sorted(self.live.values(), key=lambda x: x.stored.updated_at, reverse=True):
            if cwd is not None:
                if _norm_cwd(s.stored.cwd) != cwd:
                    continue
                scope_ids.add(s.session_id)
            state = s.state
            # the asking client's own never expires, nor does a k3task that waits to be resumed
            if state in ("completed", "failed") and s.session_id != current and not s.task_paused:
                if now - s.stored.updated_at > _COMPLETED_LIVE_TTL_S or finished >= _COMPLETED_LIVE_MAX:
                    continue
                finished += 1
            # a session without a generated title is called by the start of its first prompt, not "Session" for all
            first_prompt = _one_line(summarize_messages(s.stored.messages)[1], 120)
            rows.append(
                {
                    "current": s.session_id == current,
                    "id": s.session_id,
                    "last_active": s.stored.updated_at,
                    "message_count": len(s.stored.messages),
                    # the model id the user recognises (as session.info shows it), not the config key "default"
                    "model": _model_label(self.config, s.stored.model or self.config.default_model, s.stored.provider),
                    "preview": (s.stored.title or first_prompt)[:120],
                    "session_key": s.session_id,
                    "started_at": s.stored.created_at,  # when the stored session was created: age and sorting only
                    # Elapsed time of the turn in flight (also while paused or waiting on an approval); None between
                    # turns, so a resumed or finished session shows no time rather than its age since creation.
                    "turn_started_at": s.turn_started_wall if s.streaming else None,
                    "status": s.state,
                    "state": s.state,
                    "stopped": s.user_stopped and not s.streaming,  # the user ended its last turn
                    "paused": s.paused,
                    "k3task": s.no_subagents,  # it can be paused and resumed (session.pause)
                    # not while a prompt the user typed into the paused session runs
                    "task_paused": s.task_paused and (s.pausing or not s.streaming),
                    "offline_protection": not s.offline_protection_error,
                    "background": s.background,
                    "origin": s.stored.meta.get("origin", ""),
                    "title": s.stored.title or first_prompt[:80] or "Session",
                    **self._job_fields(s),
                }
            )
        for h in self.subagents.handles.values():  # sub-agent / fan-out children share the strip
            if h.status not in ("queued", "running"):
                continue
            if cwd is not None and h.parent_sid not in scope_ids:
                continue
            rows.append(
                {
                    "current": False,
                    "id": h.id,
                    "last_active": h.started_wall,
                    "message_count": h.tool_count,
                    "model": h.model or h.tier,
                    "preview": h.description[:120],
                    "session_key": h.id,
                    "started_at": h.started_wall,
                    "status": h.status,
                    "state": h.status,
                    "paused": False,
                    "background": True,
                    "origin": "subagent",
                    "parent_id": h.parent_sid,
                    "title": h.description[:60] or "Sub-agent",
                }
            )
        return rows

    #: A session idle this long stops its reliability bundle (netwatch tasks); the next turn re-arms it.
    IDLE_RELIABILITY_S = 120.0
    IDLE_SWEEP_EVERY_S = 30.0

    async def _idle_sweep_loop(self) -> None:
        while True:
            await asyncio.sleep(self.IDLE_SWEEP_EVERY_S)
            try:
                await self.sweep_idle_reliability()
            except Exception:
                logger.exception("idle reliability sweep failed")

    async def sweep_idle_reliability(self, now: float | None = None) -> int:
        """Stop the NetWatch of sessions that have been idle for IDLE_RELIABILITY_S; returns how many were stopped.

        Every live session owns a bundle with a started NetWatch (two forever-tasks: a probe loop and an nmcli
        watcher). Sessions pile up in ``server.live`` (each TUI launch, each /new), so an idle daemon spent more
        CPU and spawned more processes the longer it had served.
        """
        now = time.monotonic() if now is None else now
        stopped = 0
        for live in list(self.live.values()):
            rel = live.reliability
            if rel is None or not rel._started or live.turn_in_flight or live.pending_approval is not None:
                continue
            if now - live.idle_since < self.IDLE_RELIABILITY_S:
                continue
            try:
                await rel.stop()  # re-armed by _reliability_for on the session's next turn
            except Exception:
                logger.warning("session %s: stopping its idle NetWatch failed", live.session_id, exc_info=True)
                continue
            stopped += 1
        return stopped

    def shutdown(self) -> None:
        self._running = False
        for live in self.live.values():
            live.pending_approval = None
        for fut in self._server_request_futures.values():
            if not fut.done():
                fut.cancel()
        self._server_request_futures.clear()
        self._open_requests.clear()

    async def close(self, *, reap_jobs: bool = True) -> None:
        """Shut down. ``reap_jobs=False``: a temporary server inside a process whose sessions keep running (ACP), so
        the background jobs in the process-wide registry are not its own."""
        self.stopping = True
        if self.automation is not None:
            await self.automation.stop()
        await self.web_fetcher.aclose()
        await self.browser.close()
        cancelled = []
        for live in self.live.values():
            if live.turn_task is not None and not live.turn_task.done():
                live.turn_task.cancel()
                cancelled.append(live.turn_task)
        if cancelled:  # let each turn persist what it has (its finally block) before the store is closed below
            _done, late = await asyncio.wait(cancelled, timeout=self.CLOSE_TURN_WAIT_S)
            if late:
                logger.warning(
                    "%d turn(s) still unwinding after %.0f s; closing anyway", len(late), self.CLOSE_TURN_WAIT_S
                )
        # after the turns: a turn that just ended may have started a title or a hook
        me = asyncio.current_task()
        side = [t for t in self._side_tasks if t is not me and not t.done()]
        for task in side:
            task.cancel()
        if side:
            _done, late = await asyncio.wait(side, timeout=self.CLOSE_SIDE_WAIT_S)
            if late:
                logger.warning("%d side task(s) ignored the cancellation; closing anyway", len(late))
        if reap_jobs:
            with contextlib.suppress(Exception):
                await tool_jobs.REGISTRY.reap_all()  # no background bash job outlives the daemon
        for live in self.live.values():
            if live.reliability is not None:
                try:
                    await live.reliability.stop()
                except Exception:
                    logger.warning("session %s: stopping its reliability bundle failed", live.session_id, exc_info=True)
        await self.mcp.close()
        await self._close_retired()
        for p in self.providers:
            await p.aclose()
        self.store.close()
        self.usage.close()
        self.blockers.close()

    def _send_ready(self, client: Client) -> None:
        self._send(
            client,
            encode_event(
                "gateway.ready",
                {"skin": _DEFAULT_SKIN, "change_events": [], "replay_epoch": 1, "active_list_push": True},
            ),
        )

    # ── frame handling ────────────────────────────────────────────────

    async def _handle_line(
        self, text: str, client: Client | None = None, parsed: tuple[dict[str, Any] | None, str | None] | None = None
    ) -> None:
        """Handle one frame; ``parsed`` is ``decode_frame(text)`` when the read loop already did it."""
        client = client or self._stdio_client
        self._loop = asyncio.get_running_loop()
        if self.panes is not None and client is self._stdio_client:
            self.panes.on_client_line(text)
        token = _ctx_client.set(client)
        try:
            await self._dispatch_line(text, client, parsed)
        finally:
            _ctx_client.reset(token)

    async def _dispatch_line(
        self, text: str, client: Client, parsed: tuple[dict[str, Any] | None, str | None] | None = None
    ) -> None:
        obj, err = parsed if parsed is not None else decode_frame(text)
        if err is not None:
            kind = PARSE_ERROR if err.startswith("parse error") else INVALID_REQUEST
            self._reply(client, encode_error(None, kind, err))
            return
        assert obj is not None
        req_id = obj.get("id")
        method = obj.get("method")
        params = obj.get("params") or {}

        if method is None:
            # A result frame answering one of our server→client requests (approvals among them): only from a peer
            # that may also change permissions, or any same-user process could approve a pending command.
            if client.authenticated:
                self._resolve_server_request(req_id, obj)
            else:
                logger.warning("ignoring an answer to %s from unauthenticated client %s", req_id, client.name)
            return

        if req_id is None:
            # Notification: nothing to answer. M1 has no notification methods.
            logger.debug("ignoring notification %s", method)
            return

        if method == gw_auth.AUTH_METHOD:
            self._authenticate(client, req_id, params)
            return
        handler = _HANDLERS.get(method)
        if handler is None:
            self._reply(client, encode_error(req_id, METHOD_NOT_FOUND, f"Method not found: {method}"))
            return
        if not client.authenticated and _requires_auth(method, params):
            msg = f"{method} needs an authenticated connection (send {gw_auth.AUTH_METHOD} with the daemon token first)"
            self._reply(client, encode_error(req_id, UNAUTHORIZED, msg))
            return

        try:
            result = await handler(self, params)
            reply = encode_response(req_id, result)  # inside the try: a result that does not encode still answers
        except _InvalidParams as e:
            self._reply(client, encode_error(req_id, INVALID_PARAMS, str(e)))
        except k3d_client.K3dUnavailable as e:
            logger.info("%s: %s", method, e)
            data = {"code": k3d_client.UNAVAILABLE_CODE}
            self._reply(client, encode_error(req_id, K3D_UNAVAILABLE, f"{k3d_client.UNAVAILABLE_CODE}: {e}", data))
        except Exception as e:  # noqa: BLE001 - one bad method must not kill the gateway
            logger.exception("method %s failed", method)
            self._reply(client, encode_error(req_id, INTERNAL_ERROR, f"{type(e).__name__}: {e}"))
        else:
            self._reply(client, reply)

    def _authenticate(self, client: Client, req_id: Any, params: Any) -> None:
        """``gateway.auth {token}``: mark the connection authenticated when the token matches this daemon's."""
        given = params.get("token") if isinstance(params, dict) else None
        expected = self._auth_token
        if expected is not None and isinstance(given, str) and hmac.compare_digest(given.encode(), expected.encode()):
            client.authenticated = True
            self._reply(client, encode_response(req_id, {"ok": True}))
            return
        logger.warning("client %s sent a wrong gateway token", client.name)
        self._reply(client, encode_error(req_id, UNAUTHORIZED, "wrong or missing gateway token"))

    def _resolve_server_request(self, req_id: Any, obj: dict[str, Any]) -> None:
        if self._open_requests.pop(str(req_id), None) is not None:
            self.active_list_changed()
        fut = self._server_request_futures.pop(str(req_id), None)
        if fut is None or fut.done():
            return
        if "error" in obj:
            err = obj["error"]
            msg = err.get("message") if isinstance(err, dict) else err
            fut.set_exception(RuntimeError(str(msg or "client error")))
        else:
            result = obj.get("result") or {}
            if not isinstance(result, dict):
                fut.set_exception(RuntimeError("client sent a malformed result"))
            else:
                fut.set_result(result)

    # ── server→client requests ────────────────────────────────────────

    async def _ask_client(
        self,
        method: str,
        params: dict[str, Any],
        session_id: str,
        *,
        pause_goal: bool = False,
        only: Client | None = None,
    ) -> dict[str, Any]:
        """Send an approval/clarify/sudo/secret request to the session's clients and await the answer.

        With nobody attached the request stays open (a detached background session
        waits) and is re-sent when a client attaches to the session. No answer in time raises ``ApprovalTimeout``: the
        caller must treat it as a refusal. ``pause_goal``: the request is a plan, so a timeout pauses the goal at once.
        ``only``: ask just this client (a command menu belongs to the one that opened it). No work waits for that
        answer: it is not re-sent on attach and never becomes a blocker.
        """
        req_id = next_request_id(method)
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._server_request_futures[req_id] = fut
        params = {"session_id": session_id, **params}
        frame = encode_server_request(method, params, req_id=req_id)
        if only is None:
            self._open_requests[req_id] = (session_id, frame)
            self.active_list_changed()
        asked = self.clients if only is None else [only]
        attached = [c for c in asked if c.session_id == session_id]
        for client in attached:
            self._send(client, frame)
        if not attached and only is None:  # nobody can answer right now: keep the request visible across a restart
            self.notify_blocker(
                session_id,
                f"Waiting for an answer: {params.get('command') or method}",
                level="info",
                kind="approval",
                key=f"k3.approval.{req_id}",
            )
        try:
            answer = await asyncio.wait_for(fut, self.approval_timeout_s)
            if (asker := self.live.get(session_id)) is not None:
                asker.unanswered = 0  # somebody is there
            return answer
        except TimeoutError:
            self._open_requests.pop(req_id, None)
            self.active_list_changed()
            self._server_request_futures.pop(req_id, None)
            cancel = encode_server_request("request.cancel", {"id": req_id, "method": method, "reason": "timeout"})
            for client in asked:
                if client.session_id == session_id:
                    self._send(client, cancel)
            if only is None:
                self._block_on_timeout(session_id, method, pause_goal=pause_goal)
            raise ApprovalTimeout(f"no answer to {method} within {int(self.approval_timeout_s)} s") from None
        except asyncio.CancelledError:
            self._open_requests.pop(req_id, None)
            self.active_list_changed()
            self._server_request_futures.pop(req_id, None)
            # The turn was interrupted while waiting: tell the client to stop showing it.
            live = self.live.get(session_id)
            if only is None:
                self.emit(
                    "notification.show",
                    {"text": "Request cancelled", "level": "info", "kind": "info", "key": req_id},
                    session=live,
                )
            cancel = encode_server_request("request.cancel", {"id": req_id, "method": method, "reason": "interrupted"})
            for client in asked:
                if client.session_id == session_id:
                    self._send(client, cancel)
            raise

    def _unanswered_text(self) -> str:
        return UNANSWERED.format(minutes=int(self.approval_timeout_s // 60) or 1)

    def _block_on_timeout(self, session_id: str, method: str, *, pause_goal: bool = False) -> None:
        """An unanswered request timed out: it counts as denied, and a blocker is stored. The session's goal goes on
        with its other work; it pauses at the ``MAX_UNANSWERED``-th in a row without progress, or if ``pause_goal``."""
        live = self.live.get(session_id)
        minutes = int(self.approval_timeout_s // 60) or 1
        text = f"No answer to the {method} request within {minutes} min: it was denied."
        if live is not None and (goal := (mgr := self.goal_manager(live)).state) is not None and mgr.is_active():
            guard = live.reliability.loop_guard if live.reliability is not None else None
            mark = (goal.created_at, guard.progress if guard is not None else 0)
            live.unanswered = live.unanswered + 1 if mark == live.unanswered_mark else 1
            live.unanswered_mark = mark
            if pause_goal or live.unanswered >= MAX_UNANSWERED:
                live.unanswered = 0
                # an unanswered plan is a refused one: the resumed goal is gated again (GoalManager.resume)
                mgr.pause("plan not approved" if pause_goal else f"{method} timeout")
                self.emit_goal(live)
                text += " The goal is paused: /goal resume to continue."
            else:
                text += " The goal goes on without it."
        self.notify_blocker(session_id, text, level="warning", kind="approval", key=f"k3.approval.timeout.{session_id}")

    # ── router wiring ─────────────────────────────────────────────────

    def _ensure_router(self, model: str | None = None, provider: str = "") -> TierRouters:
        """Provider chain + routers, built once per provider config and once per model key.

        Sessions with different model keys (a cron job with ``model:`` next to an interactive session) used to
        rebuild the whole stack on every alternating turn: new httpx clients, a new cooldown store, a stray temp
        dir per claude-cli provider, none of the old ones closed. Routers are now cached per key; when the provider
        config itself is replaced (/config reload) only the blocks that changed get a new provider (see
        ``_swap_providers``).

        Returns the key's routers. ``self.router`` / ``self._tiers`` follow whichever turn called this last, so a
        turn keeps the returned value instead of reading them again after an await (#130).

        ``provider``: the session's /provider pick. That block (else ``default_provider``) goes first in the chain;
        routers are cached per key and first block, and a first block that is the first in config order shares the
        plain key's routers.
        """
        tiers, key, first = self._routers(model, provider)
        if tiers is self._tiers and self.router is not None and (self._chain_key, self._chain_provider) == (key, first):
            return tiers  # already the current ones
        self._tiers = tiers
        self.router = tiers.get(Tier.MAIN)
        self._chain_key, self._chain_provider = key, first
        return tiers

    def routers_for(self, session_id: str = "") -> TierRouters:
        """The routers of a side call (title, compaction, judge, classifier): those of its own session, else of the
        session this task works for. Never those of whichever session ran a turn last."""
        session = self.live.get(session_id) or _ctx_session.get()
        if session is None:
            return self._routers()[0]
        return self._routers(session.stored.model or None, session.stored.provider)[0]

    def _routers(self, model: str | None = None, provider: str = "") -> tuple[TierRouters, str, str]:
        """(routers, model key, first block) for a session's settings; leaves ``self.router`` alone."""
        key = model or self.config.default_model
        first = active_provider(self.config, provider)
        if self.config.providers and first == self.config.providers[0].name:
            first = ""
        # _router_cfg None: a router injected from outside (tests) is taken as is
        current = self._router_cfg is None or self._router_cfg is self.config.providers
        if self.router is not None and self._chain_key == key and self._chain_provider == first and current:
            return self.tier_routers(), key, first
        if self._router_cfg is not self.config.providers:  # first build, or the provider config was replaced
            self._swap_providers()
            self._router_cache = {}
            self.__dict__.pop("_oneshot_routers", None)  # one-shot routers hold chains with the old model specs
            self._router_cfg = self.config.providers
        cache_key = (key, first) if first else key
        tiers = self._router_cache.get(cache_key)
        if tiers is None:
            tiers = self._router_cache[cache_key] = TierRouters(
                self.providers,
                self.config,
                cooldowns=self.cooldowns,
                on_event=self._on_router_event,
                main_key=key,
                first_provider=first,
            )
        return tiers, key, first

    def _swap_providers(self) -> None:
        """Providers for ``config.providers``: a block whose settings did not change keeps its provider.

        A turn keeps the router it started with, and with it these provider objects: closing them under it made its
        next call fail with "client has been closed", and a claude-cli provider takes its warm processes down. So
        only a changed or removed block is rebuilt and retired. The cooldown store stays: its keys name the endpoint,
        and an auth cooldown is tied to the key's fingerprint, so a replaced key does not inherit it.
        """
        entries = self.config.providers
        sigs = [provider_signature(e) for e in entries]
        spare = list(zip(self._provider_sigs, self.providers, strict=False))
        fresh: list[Any] = []
        for entry, sig in zip(entries, sigs, strict=True):
            hit = next((i for i, (old_sig, _) in enumerate(spare) if old_sig == sig), None)
            fresh.append(spare.pop(hit)[1] if hit is not None else make_providers([entry])[0])
        if not fresh:  # K3CODE_FAKE_PROVIDER still gives a chain without entries one scripted provider
            fresh = make_providers(entries)
        kept = {id(p) for p in fresh}
        self._retire_providers([p for p in self.providers if id(p) not in kept])
        self.providers, self._provider_sigs = fresh, sigs

    #: A replaced provider is closed once no turn is in flight (after PROVIDER_DRAIN_S at most); polled this often.
    PROVIDER_DRAIN_S = 900.0
    PROVIDER_DRAIN_POLL_S = 2.0
    #: close() waits this long for cancelled turns to persist, then for cancelled side tasks (titles, hooks).
    CLOSE_TURN_WAIT_S = 5.0
    CLOSE_SIDE_WAIT_S = 2.0

    def _retire_providers(self, providers: list[Any]) -> None:
        """Close replaced providers in the background once the turns that may hold them are done.

        Their httpx pools / temp dirs would otherwise wait for GC; but a turn in flight still calls them through the
        router it started with, so the close waits for the sessions to go quiet (``PROVIDER_DRAIN_S`` at most).
        """
        if not providers:
            return
        try:
            task = asyncio.get_running_loop().create_task(self._close_when_drained(providers))
        except RuntimeError:  # no running loop (sync setup in tests): nothing to await it on
            return
        self._retiring.update({id(p): p for p in providers})
        self._side_tasks.add(task)
        task.add_done_callback(self._side_tasks.discard)

    async def _close_when_drained(self, providers: list[Any]) -> None:
        deadline = time.monotonic() + self.PROVIDER_DRAIN_S
        while not self.stopping and time.monotonic() < deadline and any(s.turn_in_flight for s in self.live.values()):
            await asyncio.sleep(self.PROVIDER_DRAIN_POLL_S)
        await self._close_retired(providers)

    async def _close_retired(self, providers: list[Any] | None = None) -> None:
        """Close retired providers (all of them by default); one that is already closed is skipped."""
        for p in list(self._retiring.values()) if providers is None else providers:
            if self._retiring.pop(id(p), None) is None:
                continue
            try:
                await p.aclose()
            except Exception:  # noqa: BLE001 - one provider failing to close must not keep the others open
                logger.warning("closing retired provider %s failed", getattr(p, "name", "?"), exc_info=True)

    _chain_key: str | None = None
    _chain_provider: str = ""  # the first block of the cached chain ('' = config order); see _ensure_router
    _router_cfg: Any = None  # the config.providers object the cached providers/routers were built from

    def reset_tier_routers(self) -> None:
        """Rebuild the routers on next use, over the same providers (task tiers / router options changed live)."""
        self._router_cache = {}
        if self._router_cfg is not None:  # built here; a router injected from outside (tests) stays as is
            self.router = None
            self._tiers = None

    def tier_routers(self) -> TierRouters:
        """The per-tier routers (built with the main router; rebuilt when the model key changes)."""
        if self._tiers is None:
            if self.router is not None:  # a router injected from outside (tests): every tier shares it
                self._tiers = TierRouters([], self.config, cooldowns=self.cooldowns, fallback_router=self.router)
            else:
                self._ensure_router()
        assert self._tiers is not None
        return self._tiers

    def _shared_netwatch(self) -> Any:
        """The daemon's single NetWatch (#109), built once from the config. None when netwatch is off. Sessions'
        bundles share it; it is refcounted, so its monitor and nmcli poll run only while a session holds it started."""
        if not self._netwatch_built:
            self._netwatch = shared_netwatch(self.config)
            self._netwatch_built = True
        return self._netwatch

    async def _reliability_for(self, session: LiveSession) -> Reliability:
        """One Reliability bundle per session, all sharing the daemon's single NetWatch (#109): one monitor loop and
        one nmcli poll for the whole process; each session's bundle subscribes its own forwarder so events still reach
        that session's clients, and the idle sweeper releases a session's reference."""
        if session.reliability is None:
            rel = build_reliability(
                self.config, session=session.session_id, home=self._home(), netwatch=self._shared_netwatch()
            )
            rel.events.add(lambda e: self._on_reliability_event(session, e), key="gateway")
            session.reliability = rel
        tiers = self.routers_for(session.session_id)
        router = self.router if tiers is self._tiers and self.router is not None else tiers.get(Tier.MAIN)
        session.reliability.register_providers(router.chain)
        try:
            await session.reliability.start()
        except Exception as e:  # noqa: BLE001 - the turn still runs, without offline pause/resume
            logger.exception("session %s: NetWatch did not start; offline protection is off", session.session_id)
            if not session.offline_protection_error:  # one notice per session, not one per turn
                session.emit(
                    "notification.show",
                    {
                        "text": f"offline protection off: network watch failed to start ({e})",
                        "level": "warning",
                        "kind": "reliability",
                        "key": self.NETWATCH_KEY,
                    },
                    importance="essential",
                )
            session.offline_protection_error = str(e) or type(e).__name__
        else:
            if session.offline_protection_error:
                session.offline_protection_error = ""
                session.emit("notification.clear", {"key": self.NETWATCH_KEY}, importance="essential")
        return session.reliability

    def _on_router_event(self, event: RouterEvent) -> None:
        """Router events: failover/retry/exhausted → TUI + usage rows. Reliability kinds go via the session sink."""
        sess = _ctx_session.get()
        sid = sess.session_id if sess else ""
        if event.kind == "router.attempt":
            self.last_attempt = (event.provider, event.model)
            if (seen := ATTEMPT.get()) is not None:  # the call this task makes, not another session's
                seen[:] = self.last_attempt
            if sess is not None:
                sess.last_entry = (event.provider, event.model)
                sess.last_tier = str(event.extra.get("tier", "main"))
                # Retries and failovers of one call count towards its time. Only a turn's own model calls are timed: a
                # side call after the turn (goal judge, auto-title) has no `call` row to close it, so its start would
                # stay armed and the next prompt's first row would include that call and the user's idle time.
                if sess.streaming and sess.call_started is None:
                    sess.call_started = time.monotonic()
        elif event.kind == "router.retry":
            self.usage.record("retry", session=sid, provider=event.provider, model=event.model, detail=event.reason)
        elif event.kind == "router.failover":
            self.usage.record("failover", session=sid, provider=event.provider, model=event.model, detail=event.reason)
            self.emit(
                "status.update",
                {
                    "kind": "status",
                    "text": f"failover: {event.provider}/{event.model} ({event.reason})",
                },
            )
        elif event.kind == "router.exhausted":
            if sess is not None:
                sess.call_started = None  # the failed call produces no row; the next one starts afresh
            # No error event here: the failed turn's message.complete reports it once, with the next step
            # (error_surface). A walk that is retried after a pause or park must not leave a stale error behind.
            self.emit("status.update", {"kind": "status", "text": f"all providers failed ({event.reason})"})

    #: Notification key shared by pause/park toasts so ``resumed`` can clear them.
    PAUSE_KEY = "k3.reliability.pause"
    #: Notification key of the "offline protection off" warning (NetWatch failed to start).
    NETWATCH_KEY = "k3.reliability.netwatch"

    def _on_reliability_event(self, session: LiveSession, event: Any) -> None:
        """Map a ``reliability.*`` / ``net.state`` loop event onto the TUI events that display it.

        Every event emitted here is ``importance: essential`` so focus mode keeps it.
        """
        kind: str = event.kind
        detail: str = event.detail
        data: dict[str, Any] = dict(event.data)
        ess = "essential"
        # Raw forward (the TUI ignores types it has no handler for).
        session.emit(kind, {"detail": detail, **data}, importance=ess)
        if kind in (rev.PAUSED, rev.PARKED):
            if kind == rev.PARKED:
                stamp = data.get("until") or time.time() + float(data.get("delay") or 0)
                until = time.strftime("%H:%M", time.localtime(float(stamp)))
                what = "all providers rate-limited" if "rate-limited" in detail else "waiting for provider"
                text = f"⏸ {what} until {until}"
            else:
                text = "⏸ offline — will resume automatically"
            session.paused = True
            session.paused_since = time.monotonic()
            session.pause_text = text
            self.active_list_changed()
            session.emit("status.update", {"kind": "status", "text": text, "state": session.state}, importance=ess)
            session.emit(
                "notification.show",
                {"text": text, "level": "warning", "kind": "reliability", "key": self.PAUSE_KEY},
                importance=ess,
            )
        elif kind in (rev.RESUMED, rev.UNPARKED):
            if session.paused:
                secs = time.monotonic() - session.paused_since
                self.usage.record("pause", session=session.session_id, seconds=secs, detail=session.pause_text)
            session.paused = False
            session.pause_text = ""
            self.active_list_changed()
            session.emit("notification.clear", {"key": self.PAUSE_KEY}, importance=ess)
            session.emit(
                "status.update", {"kind": "status", "text": "thinking", "state": session.state}, importance=ess
            )
        elif kind == rev.INTERRUPTED_TOOL:
            session.emit(
                "notification.show",
                {"text": f"Tool interrupted by a restart: {detail}", "level": "warning", "kind": "reliability"},
                importance=ess,
            )
        elif kind in (rev.BUDGET_EXCEEDED, rev.LOOP_DETECTED):
            session.needs_input = True
            self.active_list_changed()
            if kind == rev.LOOP_DETECTED and self._wander_goes_on(session):
                return  # the goal says so itself when it goes on
            label = "Budget exceeded" if kind == rev.BUDGET_EXCEEDED else "Loop detected"
            session.emit("error", {"message": f"{label}: {detail}"}, importance=ess)
        elif kind == rev.NEEDS_INPUT:
            session.needs_input = True
            self.active_list_changed()

    # ── turn lifecycle ────────────────────────────────────────────────

    async def _run_turn(self, session: LiveSession, text: str, *, drain: bool = True) -> tuple[str, str]:
        """One user prompt, then (while a /goal is active) judge + auto-continue until done/paused/budget.

        ``drain=False`` leaves prompts queued behind this turn for the caller: an unattended tick must not answer the
        user's own prompt with its background flag, cheap tier and extra tools (see ServerRunner.run_prompt)."""
        async with session.turn_lock:  # a second turn on this session waits instead of interleaving with the first
            status = "cancelled"
            try:
                result = await self._run_turn_locked(session, text)
                # A prompt typed mid-turn used to be answered "queued" and then dropped. Run those now, in order.
                # halted: keep the queued prompts for after /daemon resume
                while drain and (queued := self._next_prompt(session, result[0])) is not None:
                    result = await self._run_turn_locked(session, queued)
                status = result[0]
                return result
            finally:
                session.goal_continuation = session.pausing = False
                spans.mark("turn_done", session=session.session_id, status=status)

    @staticmethod
    def _pending_prompts(session: LiveSession) -> list[str]:
        """Queued prompts, steering messages no loop took first (they were typed earlier)."""
        if session.steer_queue:
            session.pending_prompts[:0] = _take_all(session.steer_queue)
        return session.pending_prompts

    def _next_prompt(self, session: LiveSession, status: str) -> str | None:
        """The queued prompt to run after a turn that ended with ``status``; None when none may run now. A paused
        k3task runs only what the user typed: anything queued for it by its keeper or the harness stays queued. So do
        a keeper's and a /goal resume's prompts while the goal's plan is refused (they would run its task ungated) or
        the task's job was stopped or failed."""
        pending = self._pending_prompts(session)
        if not pending or status in ("interrupted", "halted") or (status == "paused" and session.task_paused):
            return None
        gated = self.goal_manager(session).plan_refused or session.task_over
        for i, text in enumerate(pending):
            if session.task_paused:
                runs = isinstance(text, TypedPrompt)
            else:  # the unpause prompt asks for a refused plan again (see _run_turn_locked)
                held = isinstance(text, (UnattendedPrompt, HarnessPrompt)) and text != TASK_RESUME_PROMPT
                runs = not (gated and held)
            if runs:
                session.pausing = False
                return pending.pop(i)
        return None

    async def _run_turn_locked(self, session: LiveSession, text: str) -> tuple[str, str]:
        _ctx_session.set(session)  # this task's events belong to the session, not to the requesting client
        session.pause_ended = False
        effort_mod.REASONING_EFFORT.set(session.reasoning_effort)  # /effort, read by the providers
        typed = isinstance(text, TypedPrompt)
        pasted = text.paste_spans if isinstance(text, TypedPrompt) else ()
        prompt = text if isinstance(text, HarnessPrompt) else str(text)  # _run_one_turn stores who wrote it
        text = str(text)  # the marker only says who wrote it (and which parts were pasted)
        mgr = self.goal_manager(session)
        if text == TASK_RESUME_PROMPT and mgr.plan_refused:
            # the unpause resumes this goal too: a paused goal is not gated, and its task would run with no approval
            mgr.resume()
            self.emit_goal(session)
        # a new prompt moves the session on: an /undo now removes its turn, never an earlier one, so the earlier turns'
        # outcomes stop waiting for one (issue #140). A goal's continuations are not new prompts: an /undo after the
        # run removes all of its turns, and marks every one of them undone.
        self.learning.settle_turns(session.session_id)
        # the prompt the user sent is not a continuation: clear the flag first, a turn that ended after a continuation
        # leaves it set and a queued prompt drained next would get no implicit goal
        session.goal_continuation = False
        hooked: userhooks.HookOutcome | None = None  # the hooks' verdict on the typed prompt, handed to its first turn
        blocked = False  # a hook refused the prompt: it ends as a blocked turn, with no model or judge call around it
        if typed and not self.halted:
            # the user's hooks see the prompt before the scope classifier or a job does: one a hook blocks reaches no
            # model and no pipeline (it ends as a blocked normal turn below), and a hook's context goes into the job
            hooked = await self._typed_prompt_hooks(session, text)
            blocked = hooked.blocked
            if not blocked:
                # a wake word or the ultracode mode may run the prompt as a job instead of a normal turn
                routed = await self._route_typed_prompt(session, text, hooked, pasted)
                if routed is not None:
                    return routed
        session.turn_gate = None  # set by this prompt's scope gate, if it runs; never the previous prompt's
        if not blocked:  # a prompt a hook refused is not a task to carry on with
            self._start_implicit_goal(session, mgr, text)
        while True:
            try:
                if not blocked:
                    await self._maybe_compact(session)  # a blocked prompt reaches no model, not even the summary one
                n_before = len(session.stored.messages)
                if hooked is None:
                    status, final_text = await self._run_one_turn(session, prompt)
                else:  # the typed prompt's hooks ran above; a retry or a goal's next prompt runs its own
                    status, final_text = await self._run_one_turn(session, prompt, hooked=hooked)
                    hooked = None
                if status == "error" and isinstance(session.last_exc, ContextOverflow):
                    # The provider says the conversation does not fit: drop this attempt's messages, fold the older
                    # history into a summary, and run the prompt once more.
                    session.stored.messages = session.stored.messages[:n_before]
                    self.learning.discard_turn(session.turn_id)  # this attempt is thrown away; the rerun is the turn
                    if await self._maybe_compact(session, force=True):
                        n_before = len(session.stored.messages)  # the summary replaced the history
                        status, final_text = await self._run_one_turn(session, prompt)
            except asyncio.CancelledError:
                # /stop and Esc cancel the turn task: the cancellation skips _run_one_turn's outcome mapping, so the
                # turn read 'idle' (or an earlier turn's 'failed'). Interrupted ends as completed, like TurnCancelled.
                session.run_result = "completed"
                self._block_goal_for(session, "interrupted")
                raise
            if blocked and status == "done":  # nothing was attempted for the goal: no judge call, no continuation
                self._session_finished(session, status)
                return status, final_text
            over = session.task_over  # the job was stopped while the turn ran: its goal does not go on without it
            if status == "needs_input" and not over and (go_on := self._goal_after_wander(session)) is not None:
                session.needs_input = False
                if session.task_paused or self._tick_must_end(session):  # the goal waits, still active
                    session.run_result = "completed"
                    self._session_finished(session, "paused")
                    return "paused", final_text
                self._drop_task_resume(session)
                prompt = go_on
                session.goal_continuation = True
                continue
            if self.halted and mgr.is_active() and status == "done":
                status = "halted"  # the halt arrived while the turn ran: no judge call, no continuation
            if status == "done" and mgr.is_active() and session.turn_gate is not None and session.turn_gate.refused:
                # a continuation is not gated again: it would run the work whose plan was just not approved
                self._block_goal_for(session, "refused")
                self._session_finished(session, status)
                return status, final_text
            if status != "done" or over or not mgr.is_active():
                self._block_goal_for(session, "stopped" if over else status)  # an active goal never ends silently
                self._session_finished(session, status)
                return status, final_text
            if session.task_paused:  # the user's own prompt in a paused k3task: its goal waits, unjudged
                self._session_finished(session, status)
                return status, final_text
            implicit = bool((state := mgr.state) and state.implicit)
            # the user typed the next prompt meanwhile (it replaces this one), or the scope gate settled the prompt on
            # its first turn (see _gate_ended_task): the implicit goal ends unjudged
            if implicit and (
                self._pending_prompts(session) or (state.turns_used == 0 and self._gate_ended_task(session.turn_gate))
            ):
                mgr.clear()
                self.emit_goal(session)
                self._session_finished(session, status)
                return status, final_text
            self._drop_task_resume(session)
            judge = self.goal_judge or make_judge(self._goal_completer(session))
            # no strong-tier advisor veto on an implicit goal: it would review every answered question
            reviewer = None if implicit else self._goal_reviewer(session)
            evidence = turn_evidence(session.stored.messages[n_before:])
            if session.fanout_evidence is not None:  # the children's work comes first, the parent's (if any) after
                evidence = session.fanout_evidence.followed_by(evidence)
            decision = await mgr.evaluate_after_turn(
                final_text,
                judge,
                cwd=session.stored.cwd or None,
                reviewer=reviewer,
                evidence=evidence,
                retry_forever=self._retry_forever_on(),
            )
            self.learning.turn_judged(session.turn_id, decision.verdict, decision.gate)
            if decision.status == "done" and not implicit:
                self.gamify.goal_done(session.session_id)
            self.emit_goal(session)
            if decision.message:
                session.emit(
                    "notification.show", {"text": decision.message, "level": "info", "kind": "info", "key": "goal"}
                )
            if over := session.task_over:  # stopped while the goal was judged
                self._block_goal_for(session, "stopped")
            stop = not decision.should_continue or not decision.prompt or session.task_paused or over
            if stop or self._tick_must_end(session):
                self._session_finished(session, status)
                return status, final_text
            prompt = decision.prompt
            session.goal_continuation = True  # unattended from here on: the goal drives the next turn

    @staticmethod
    def _drop_task_resume(session: LiveSession) -> None:
        """This turn's outcome decides how the goal goes on: a resume an unpause queued meanwhile would run it twice."""
        session.stored.meta.pop("task_resume", None)
        if TASK_RESUME_PROMPT in session.pending_prompts:
            session.pending_prompts.remove(TASK_RESUME_PROMPT)

    def _start_implicit_goal(self, session: LiveSession, mgr: GoalManager, text: str) -> None:
        """``autonomy.auto_continue``: an interactive prompt becomes the goal of its own turn loop, judged after each
        turn like a /goal, so a model that stops early is sent on until the judge says done or blocked.

        Only an attended prompt the user typed qualifies: background, cron, loop and automation turns
        (``session.background``/``task_kind``) and goal continuations do not. A /goal, active or paused, is the
        user's own and wins: a paused one waits for /goal resume, and the answer typed meanwhile must not erase it.
        A leftover implicit goal (a daemon that died mid-loop) is replaced, or cleared with the setting off.

        On by default in the auto and yolo permission modes (``auto_continue: auto``), capped at
        ``auto_continue_max_turns`` judged turns. A plain question gets no goal; a prompt the scope gate rates trivial
        ends after its first turn (see ``_run_turn_locked``).
        """
        if session.unattended:
            return
        state = mgr.state
        if state is not None and not state.implicit and state.status in ("active", "paused"):
            return
        acfg = autonomy_cfg(self.config)
        if auto_continue_on(acfg, session.perms.mode) and not is_plain_question(text):
            # read defensively: a value set at runtime never went through the config-load check
            mgr.set(text, implicit=True, max_turns=auto_continue_turns(acfg))
        elif state is not None and state.implicit:
            mgr.clear()
        else:
            return
        self.emit_goal(session)

    def _goal_continuation(self, session: LiveSession) -> bool:
        """The turn running is a goal's judge-driven continuation (implicit or /goal): the same task, gated once on
        the goal's first turn. A gate here re-ran the classifier, the strong-tier planner and its hooks every turn."""
        return session.goal_continuation and self.goal_manager(session).state is not None

    @staticmethod
    def _goal_id(mgr: GoalManager) -> tuple[float, str] | None:
        state = mgr.state
        return None if state is None else (state.created_at, state.goal)

    def _own_goal(self, session: LiveSession, mgr: GoalManager, text: str) -> tuple[float, str] | None:
        """The active goal's identity when ``text`` is its own turn (continuation, kick, resume, unpause, or the goal
        itself); None for any other prompt."""
        state = mgr.state
        if state is None or not mgr.is_active():
            return None
        own = session.goal_continuation or text.strip() == state.goal
        own = own or text in (mgr.kick_prompt(), mgr.continuation_prompt(), TASK_RESUME_PROMPT)
        own = own or ((job := self.goal_task(session)) is not None and text.strip() == job["prompt"].strip())
        return self._goal_id(mgr) if own else None

    @staticmethod
    def _gate_ended_task(gate: GateResult | None) -> bool:
        """The scope gate settled the prompt: rated it trivial (an answer, one located edit), or ran no task (the plan
        was refused) or the whole of it (a fan-out). Nothing is left for an implicit goal to continue."""
        if gate is None:
            return False
        return not gate.proceed or (gate.verdict is not None and gate.verdict.scope == "trivial")

    # ── wake words and the ultracode mode ──

    async def _route_typed_prompt(
        self,
        session: LiveSession,
        text: str,
        hooked: userhooks.HookOutcome,
        pasted: tuple[tuple[int, int], ...] = (),
    ) -> tuple[str, str] | None:
        """A prompt the user typed: a wake word, else the ultracode mode, runs a job as this turn.

        ``hooked``: what the user's hooks made of it (not blocked: the caller ends a blocked prompt as a normal turn).
        ``pasted``: offsets of the pasted parts, where a wake word does not count. Returns the job's ``(status, text)``;
        None means run ``text`` as a normal turn. Deciding never costs the user their prompt: a failure while deciding
        is logged and the prompt runs normally."""
        try:
            route = await self._plan_route(session, text, hooked.context_text(), pasted)
        except asyncio.CancelledError:  # /stop during the scope check: the ending of a cancelled turn
            session.run_result = "completed"
            self._block_goal_for(session, "interrupted")
            session.emit("status.update", {"kind": "status", "text": "", "state": session.state})
            raise
        except Exception:  # noqa: BLE001
            logger.exception("wake word / ultracode routing failed; running the prompt as a normal turn")
            return None
        if route is None:
            return None
        if isinstance(route.spec, dict):  # usage line, or the mode is unavailable: an answer, no job
            status, out = self._reply_turn(session, text, str(route.spec["message"]))
        else:
            spec = route.spec

            async def run() -> str:
                self.ultra.progress(session, route.command, route.phase, route.detail)
                return await spec.factory()

            # the user's own words are the user message; the label only names the job in the status line
            status, out = await self._run_job(session, spec.label, run, user_text=text)
        self._block_goal_for(session, status)
        self._session_finished(session, status)
        return status, out

    async def _plan_route(
        self, session: LiveSession, text: str, context: str = "", pasted: tuple[tuple[int, int], ...] = ()
    ) -> _Route | None:
        """Which job (if any) ``text`` runs as: an explicit wake word first, then the ultracode mode.

        ``context``: what the user's UserPromptSubmit hooks added, handed to the job with the task. ``pasted``: offsets
        of pasted text, where a wake word does not count."""
        if getattr(session, "no_subagents", False):  # every mode here runs on sub-agents
            return None
        if (hit := wakewords.detect_enabled(self.config, text, pasted)) is not None:
            # `hit.mode` is the wake word; WAKE_WORDS maps it to the command that runs (fanout -> ultracode,
            # ultrasketch -> preview, ultrareview -> review).
            cmd_name = wakewords.WAKE_WORDS[hit.mode]
            cmd: Any = self.commands.get(cmd_name)
            if hit.mode == "ultracode" and (word := typed_mode_word(hit.task)):
                # "ultracode off", "turn ultracode off": what /ultracode takes as mode control, not a task to run
                return _Route(cmd_name, "wake word", "", cmd.apply_mode_word(self, session, word))
            # an empty task (the word alone) comes back as the command's usage line
            kw: dict[str, Any] = {"max_agents": 5} if hit.mode == "fanout" else {}
            spec = await cmd.prepare(self, session, hit.task, context=context, **kw)
            return _Route(cmd_name, "wake word", f'"{hit.mode}" in your message', spec)
        if (
            getattr(session, "ultra_mode", "off") != "ultracode"
            or session.background  # unattended runs have nobody to watch a pipeline
            or session.preapproved_plan  # /go after /ultraplan: the plan is approved, the gate hands it to fan-out
            or text.lstrip().startswith("/")
        ):
            return None
        session.emit("status.update", {"kind": "status", "text": "checking scope", "state": "working"})
        verdict = await self.autonomy.mode_verdict(session, text)
        min_scope = str(ultra_cfg(self.config)["min_scope"])
        if verdict.source == "fallback" or SCOPES.index(verdict.scope) < SCOPES.index(min_scope):
            return None  # trivial, or the classifier is down: not worth a pipeline; the gate reuses this verdict
        ultracode: Any = self.commands.get("ultracode")
        spec = await ultracode.prepare(self, session, text, context=context)
        self.autonomy.drop_mode_verdict(session)
        return _Route("ultracode", "ultracode is on", f"scope {verdict.scope}", spec)

    def _retry_forever_on(self) -> bool:
        """Verify-until-done mode ("don't stop until goal verified completed").

        Read defensively: the ``reliability.retry_forever`` key is owned by another agent's schema change,
        so this works whether or not the key exists yet. Only truthy enables the goal park-forever behavior.
        """
        try:
            raw = getattr(self.config, "reliability", None) or {}
            if not isinstance(raw, dict):
                return False
            return bool(raw.get("retry_forever", False))
        except Exception:  # noqa: BLE001 - config shape must never break a turn
            return False

    def _wander_goes_on(self, session: LiveSession) -> bool:
        """The turn was stopped for wandering and its /goal goes on by itself (see ``_goal_after_wander``)."""
        guard = session.reliability.loop_guard if session.reliability is not None else None
        if guard is None or guard.stop_kind != "wander" or self.halted:
            return False
        state = self.goal_manager(session).state
        if state is None or state.status != "active" or state.implicit:
            return False
        if session.turn_gate is not None and session.turn_gate.refused:
            return False  # the planning turn wandered off: the next turn would do the work without an approved plan
        spent = dataclasses.replace(state, turns_used=state.turns_used + 1).budget_spent()
        return guard.wander_stops + 1 < MAX_WANDER_STOPS and not spent

    def _goal_after_wander(self, session: LiveSession) -> str | None:
        """The next prompt of a /goal whose turn the wandering guard just stopped; None when the stop stands: another
        kind of stop, no active /goal (an implicit one is an ordinary prompt), a plan nobody approved, a halted daemon,
        the turn budget spent, or the ``MAX_WANDER_STOPS``-th in a row (the caller pauses the goal)."""
        guard = session.reliability.loop_guard if session.reliability is not None else None
        mgr = self.goal_manager(session)
        state = mgr.state
        if guard is None or guard.stop_kind != "wander" or state is None or state.status != "active" or state.implicit:
            return None
        goes_on = self._wander_goes_on(session)
        state.turns_used += 1  # no judge call for this turn, but it spends the goal's turn budget like any other
        mgr._save(state)
        if not goes_on:  # the guard still reads stopped: a /goal resume then starts all its wandering counts afresh
            return None
        stops = guard.resume_after_wander()
        self.emit_goal(session)
        text = f"↻ Goal goes on after a wandering stop ({stops}/{MAX_WANDER_STOPS}): told to change approach."
        if session.task_paused:
            text = f"Wandering stop ({stops}/{MAX_WANDER_STOPS}): the goal goes on when the task is continued."
        session.emit("notification.show", {"text": text, "level": "info", "kind": "info", "key": "goal"})
        return f"{WANDER_CONTINUE}\n\n{mgr.continuation_prompt()}"

    def _block_goal_for(self, session: LiveSession, status: str) -> None:
        """A turn that did not finish leaves its active goal paused, with the reason and one notification.

        ``needs_input`` (budget, loop guard, a question), ``interrupted`` (/stop, a graceful stop), ``halted``
        (/daemon pause), ``stopped`` (the task's job is over) and ``error`` each get their own pause reason, so nothing
        waits in the background silently.
        """
        mgr = self.goal_manager(session)
        if not mgr.is_active():
            return
        if (state := mgr.state) is not None and state.implicit:
            mgr.clear()  # an implicit goal ends with its turn: no pause, no "/goal resume" notice (GoalState.implicit)
            self.emit_goal(session)
            return
        if status == "interrupted" and session.timed_out:
            if not session.task_over:
                return  # the job's next tick goes on with the goal
            status = "stopped"
        if status == "needs_input":
            reason, text = "needs_input", "Goal needs your input before it can continue. Answer, then /goal resume."
        elif status == "interrupted" and self.stopping:
            reason, text = "daemon restart", "Goal stopped by the daemon restart; it resumes on the next boot."
        elif status == "interrupted":
            reason, text = "interrupted", "Goal interrupted. /goal resume to continue."
        elif status == "refused":
            reason, text = "plan not approved", "Goal paused: its plan was not approved. /goal resume to continue."
        elif status == "stopped":
            job = self.task_job(session) or {}
            reason = "task stopped"
            text = f"Goal paused: its task is {job.get('state')}. /jobs bg {job.get('id')}"
            text += " continues both." if self.goal_task(session) else ", then /goal resume."
        elif status == "halted":
            reason, text = "halted", "Goal paused: the daemon is halted (/daemon pause). /goal resume after resume."
        elif status == "error" and isinstance(session.last_exc, (ChainExhausted, AllProvidersUnreachable)):
            if self._retry_forever_on():
                # Verify-until-done: a transient/infra error never marks the goal failed and never pauses it.
                # The goal stays active (persisted) so the watchdog re-kicks it on recovery; no kick/tick budget
                # is consumed while parked. TurnCancelled still ends the run via "interrupted" above.
                already_waiting = bool((mgr.state is not None) and mgr.state.waiting_on_providers)
                mgr.note_wait(scrub_text(session.last_error or "no provider answered")[:160])
                self.emit_goal(session)
                if not already_waiting:
                    # One notice on the transition into the wait; recovery retries stay quiet until one
                    # succeeds (a new blocker row per failed retry would pile up while providers are down).
                    self.notify_blocker(
                        session.session_id,
                        "Goal waiting: no provider answered; it resumes automatically on recovery.",
                        level="warning",
                        kind="goal",
                        key=f"k3.goal.waiting.{session.session_id}",
                    )
                return
            detail = scrub_text(session.last_error or "no provider answered")[:160]
            reason = "provider unavailable"
            text = f"Goal paused: no provider answered after the retries ({detail}). /goal resume to retry."
        elif status == "error":
            detail = scrub_text(session.last_error or "see the error above")[:160]
            reason, text = "turn failed", f"Goal paused: the turn failed ({detail}). /goal resume to retry."
        else:
            return
        mgr.pause(reason)
        self.emit_goal(session)
        if reason in RETRY_PAUSES and (job := self.goal_task(session)) is not None and job["state"] == "active":
            return  # the job's next tick retries it: nothing waits for the user
        self.notify_blocker(
            session.session_id, text, level="warning", kind="goal", key=f"k3.goal.blocked.{session.session_id}"
        )

    def _session_finished(self, session: LiveSession, status: str) -> None:
        """Tell the automation engine (``session_event`` triggers) that a session's run ended."""
        if self.automation is not None:
            self.automation.session_event(session.session_id, status, str(session.stored.meta.get("origin") or ""))

    def _build_loop(
        self,
        session: LiveSession,
        reliability: Reliability,
        router: Router,
        kind: TaskKind,
        approval: Any,
        *,
        max_tool_errors: int = 0,
        escalates: bool = False,
    ) -> AgentLoop:
        """``escalates``: a cheap/fast attempt that a higher tier continues when it stalls, so a tool-error stop is
        silent (the next tier carries on); otherwise the stop ends the turn with the list of failed calls."""
        loop = AgentLoop(
            router,
            system_prompt=build_system_prompt(
                session.system_prompt,
                cwd=session.perms.cwd,
                config=self.config,
                session_meta=session.stored.meta,
                mcp=self.mcp,
                attended=not (session.background or session.goal_continuation),
                session_id=session.session_id,
                frozen=session.prompt_frozen,
                model_key=session.stored.model,
                provider=session.stored.provider,
            ),
            max_turns=self.config.max_turns,
            headless=False,
            on_event=self._on_router_event,
            cwd=session.perms.cwd,
            approval_callback=approval,
            plan_callback=self._plan_callback_for(session),
            on_auto_allow=lambda tool, args, dec: session.emit(
                "permission.auto_allowed",
                {"session_id": session.session_id, "tool": tool, "command": _command_for_tool(tool, args)},
            ),
            on_denied=lambda tool, args, dec: _record_denial(session, tool, args, dec),
            permissions=session.perms,
            reliability=reliability,
            session=session.session_id,
            background=session.background,
            unattended=session.goal_continuation,
            unattended_network=bool(autonomy_cfg(self.config)["unattended_network"]),
            task_kind=kind.value,
            max_tool_errors=max_tool_errors,
            # the session's own settings: a concurrent config experiment's treatment arm gets its clip (issue #140)
            tool_output_chars=int(
                (getattr(optimizer.session_settings(self.config, session.session_id), "context", None) or {}).get(
                    "tool_output_chars", 0
                )
            )
            or None,
            context_window=router_window(self.config_for(session), router, self._active_model(session)),
        )
        loop.on_unsandboxed = session.notify_unsandboxed
        loop.on_home_started = session.notify_home_started
        loop.on_checkpoint = lambda: self._checkpoint_turn(session)  # prompt + tool call hit the disk before the tool
        loop.on_turn_start = lambda: self._checkpoint_turn_start(session)  # and the prompt before the model
        loop.take_steer = lambda: _take_all(session.steer_queue)
        loop.pause_requested = lambda: session.pausing
        loop.file_stamps = session.file_stamps
        loop.calibration = session.calibration
        # write/edit checkpoints for /undo, keyed by where this turn's messages start (where an /undo cuts)
        loop.checkpoint = session.checkpoint_turn or checkpoints.Turn(session.session_id, len(session.stored.messages))
        register_todo(loop.tools, session.stored.meta)  # the list lives in the session's meta and is saved with it
        self._register_advisor(loop, session)
        ask_user.register(loop.tools, self, session)  # always: whether anyone can answer is decided per call
        sudo_run.register(loop.tools, self, session)
        loop.hooks = userhooks.load(session.perms.cwd, session.session_id)  # re-read per loop: config edits apply
        loop.tool_error_stop_message = not escalates
        loop.background_after_s = self.config.mcp.background_after_s
        decision = decision_settings(self.config)
        if decision.enabled:
            loop.elide_at_ratio = decision.at_ratio
            loop.decide_context = lambda wire, candidates: decide(
                self.model_caller,
                wire,
                candidates,
                decision,
                session_id=session.session_id,
                router=self._decision_router(decision),
            )
        # auto mode's classifier: settings from the user's own config only (a project must not turn the check off)
        try:
            user_permissions = load_user_section("permissions") or {}
        except Exception:  # noqa: BLE001 - a config.yaml broken mid-session keeps the default, never fails the turn
            user_permissions = {}
        classifier = classifier_settings(self.config, user_permissions)
        # read-only tools of the MCP servers the user trusts run without a prompt: the list from the user's own config
        # (a project must not add a server), and only for a server that runs as the user's own config defines it (a
        # project can define a server under a trusted name); the tools' hints from the servers this gateway connected
        try:
            own_mcp = load_user_section("mcp")
            own_servers = defined_servers(own_mcp)
        except Exception:  # noqa: BLE001 - as above: no server is trusted, the turn goes on
            own_mcp, own_servers = None, {}
        session.perms.mcp_trusted_servers = mcp_trusted_servers(user_permissions)
        session.perms.mcp_parallel_servers = mcp_parallel_servers(own_mcp)
        session.perms.mcp_lookup = lambda qualified: self.mcp.find_defined(qualified, own_servers)
        if classifier.enabled:
            loop.classify_call = call_judge(
                self.model_caller, classifier, session_id=session.session_id, cache=session.perms.classifier_cache
            )
        loop.on_tool_outcome = lambda call, result, failure, **kw: self.learning.tool_outcome(
            session, call, result, failure, **kw
        )
        register_skill_tool(loop.tools, session.perms.cwd, list(self.config.skills.roots))
        # MCP tools mcp_tool_search activated stay advertised in every later loop of the session (each turn, each
        # tier), at the end of the tools array in activation order: the provider's cached prefix survives (#168)
        loop.tools.keep_activated_in(session.stored.meta)
        register_mcp_tools(loop.tools, self.mcp)
        for install in session.extra_tools:
            install(loop.tools)
        register_task_tools(loop.tools, self, session, depth=1, frozen=session.prompt_frozen)
        register_agent_tools(loop.tools, self, session)
        register_web_tools(loop.tools, self.config, fetcher=self.web_fetcher, mcp=self.mcp, browser=self.browser)
        session.overhead_tokens = overhead_tokens(loop.system_prompt, loop.tool_specs())
        return loop

    async def _prompt_hooks(
        self, session: LiveSession, hooks: userhooks.HookRunner | None, text: str
    ) -> userhooks.HookOutcome:
        """SessionStart (once per session in this process) and UserPromptSubmit; their context is merged."""
        outcome = userhooks.HookOutcome()
        if not hooks:
            return outcome
        if not session.hooks_started:
            session.hooks_started = True
            source = "resume" if session.stored.messages else "startup"
            started = await hooks.run("SessionStart", {"source": source})
            outcome.context += started.context
        submitted = await hooks.run("UserPromptSubmit", {"prompt": text})
        outcome.blocked, outcome.reason = submitted.blocked, submitted.reason
        outcome.context += submitted.context
        return outcome

    async def _typed_prompt_hooks(self, session: LiveSession, text: str) -> userhooks.HookOutcome:
        """The hooks for a prompt the user typed, run ahead of the turn so that nothing (the scope classifier, a
        wake word's job) spends a model call on a prompt a hook blocks; ``_run_one_turn`` takes the outcome as given."""
        hooks = userhooks.load(Path(session.stored.cwd or Path.cwd()), session.session_id)
        if hooks:  # a hook can take a while: the turn is working, as it was when the hooks ran inside it
            session.emit("status.update", {"kind": "status", "text": "running hooks", "state": "working"})
        try:
            return await self._prompt_hooks(session, hooks, text)
        except asyncio.CancelledError:  # /stop while a hook runs: the ending of a cancelled turn
            session.run_result = "completed"
            self._block_goal_for(session, "interrupted")
            session.emit("status.update", {"kind": "status", "text": "", "state": session.state})
            raise

    def autocompact_policy(self, session: LiveSession) -> AutoCompact:
        """When ``session`` is compacted on its own: its /autocompact setting, or the default it started with."""
        meta = session.stored.meta
        return autocompact_policy(self.config, meta.get("autocompact") or meta["defaults"]["autocompact"])

    def _active_model(self, session: LiveSession) -> str:
        """The model id the session's main tier sends to first (what its context window is looked up by)."""
        specs = tier_model_specs(self.config, Tier.MAIN, key=session.stored.model or self.config.default_model)
        name = active_provider(self.config, session.stored.provider)  # /provider: that block's model goes first
        first = next((s for p, s in zip(self.config.providers, specs, strict=False) if p.name == name), "")
        if isinstance(first, list):
            first = first[0] if first else ""
        return str(first or session.stored.model or self.config.default_model)

    def _decision_router(self, decision: Any) -> Router | None:
        """The router for ``context.decision_model.model`` (on its ``provider`` block, or on every block), or None
        when no model is named: the call then goes to the tier ``task_tiers.context_select`` picks (cheap)."""
        if not decision.model:
            return None
        providers = [p for p in self.providers if not decision.provider or p.name == decision.provider]
        if not providers:
            raise ValueError(f"context.decision_model.provider {decision.provider!r} names no provider block")
        return Router(
            build_chain(providers, [decision.model] * len(providers)),
            cooldowns=self.cooldowns,
            on_event=self._on_router_event,
            tier="cheap",
            **router_options(self.config),
        )

    def _context_max(self, session: LiveSession) -> int:
        """The window of the session's active model: the denominator of the context usage shown to clients."""
        return context_window(self.config_for(session), self._active_model(session))

    def config_for(self, session: LiveSession) -> Any:
        """The shared config with the session's own context windows (``/tune``) in place of the default ones."""
        meta = session.stored.meta
        windows = {**meta["defaults"]["context_windows"], **(meta.get("context_windows") or {})}
        return self.config.model_copy(update={"context_windows": {m: n for m, n in windows.items() if n}})

    async def _run_one_turn(
        self, session: LiveSession, text: str, *, hooked: userhooks.HookOutcome | None = None
    ) -> tuple[str, str]:
        """Execute one prompt end-to-end, emitting wire events. Returns (status, final_text).

        ``hooked``: the outcome of the user's hooks when the caller already ran them for ``text``."""
        if self.halted:  # /daemon pause: nothing reaches a provider; the caller pauses the goal (status 'halted')
            return "halted", ""
        session._pin_settings()
        tiers = self._ensure_router(session.stored.model or None, session.stored.provider)
        assert self.router is not None
        session.turn_id = uuid.uuid4().hex[:12]
        session.turn_route = {}
        session.user_stopped, session.turn_denials, session.advisor_calls = False, 0, 0
        # where this turn's messages start in the stored conversation: an /undo that cuts there removes this turn
        msg_start = len(session.stored.messages)
        # one checkpoint turn for every loop of this turn (a stall escalates to a second loop, built after more messages
        # exist): all their edits are filed under where the turn starts, which is where /undo cuts
        session.checkpoint_turn = checkpoints.Turn(session.session_id, msg_start)
        session.perms.cwd = Path(session.stored.cwd or Path.cwd())  # session cwd, never the process cwd
        session.perms.reload()
        session.needs_input = False
        session.run_result = None
        session.last_error, session.last_exc, session.last_api_calls = "", None, 0
        session.fanout_evidence = None  # set below when this turn fans out
        reliability = await self._reliability_for(session)
        # A goal's turns are unattended work even on a foreground session: provider exhaustion parks
        # instead of failing, and retry_forever parks forever instead of marking the goal failed.
        goal_turn = self.goal_manager(session).is_active() or session.goal_continuation
        reliability.set_unattended(session.background or goal_turn)
        if self._retry_forever_on() and goal_turn:
            reliability.retry_config.retry_forever = True
            reliability.retry_config.max_wait = None  # forever ignores any bound (incl. --max-wait)
        # a hung or slow server does not hold up the turn: its tools join a later one (mcp.turn_wait_s)
        for name, notice in await self._mcp_start(self.config.mcp.turn_wait_s):
            # one warning per failed server and back-off period: the turn goes on without that server's tools
            payload = {"text": notice, "level": "warn", "kind": "ttl", "ttl_ms": 10000, "key": f"k3.mcp.{name}"}
            session.emit("notification.show", payload, importance="essential")
        approval = await self._approval_callback_for(session)

        # M4a: which tier runs this turn; cheap/fast tiers escalate when the attempt stalls.
        kind = (
            TaskKind(session.task_kind)
            if session.task_kind and session.background
            else (TaskKind.BACKGROUND_TURN if session.background else TaskKind.INTERACTIVE_TURN)
        )
        tier = tier_for(kind, self.config.task_tiers)
        cheap_start = tier in (Tier.FAST, Tier.CHEAP)
        # A turn that starts on main climbs once to strong when it stalls ("never stop until the task is done"); only
        # a stall there ends the turn with needs_input. ``autonomy.escalate_main: false`` keeps main as the last tier.
        main_climbs = tier is Tier.MAIN and bool(autonomy_cfg(self.config).get("escalate_main", True))
        main_errors = int(autonomy_cfg(self.config)["max_tool_errors"])  # a main-tier turn stops after this many
        max_errors = int(autonomy_cfg(self.config)["escalate"]["tool_errors"]) if cheap_start else main_errors
        escalation = Escalation(tier, thresholds={"tool_errors": 1, "loop_guard": 1})  # the loop counted already

        config = self.config
        final_text = ""
        usage = Usage()
        error: str | None = None
        status = "done"
        gate = GateResult(prompt=text)
        # bound before the try: a /stop during the scope gate reached the finally first, whose replay record then
        # raised UnboundLocalError in place of the CancelledError
        history: list[Message] = []
        loop = self._build_loop(
            session,
            reliability,
            tiers.get(tier),
            kind,
            approval,
            max_tool_errors=max_errors,
            escalates=cheap_start or main_climbs,
        )
        session.loop = loop

        async def on_text_delta(chunk: str) -> None:
            nonlocal final_text
            final_text += chunk
            session.emit("message.delta", {"text": chunk})

        async def on_text_reset() -> None:
            nonlocal final_text
            final_text = ""  # a retried attempt streams the answer again; judge and loop hash want one copy

        loop.on_text_delta = on_text_delta
        loop.on_text_reset = on_text_reset

        session.emit("message.start", {})
        session.emit("status.update", {"kind": "status", "text": "thinking", "state": "working"})
        session.streaming = True
        session.turn_started_wall = time.time()
        self.active_list_changed()
        session.current_kind = kind.value
        prompt_blocked = False
        own_goal: tuple[float, str] | None = None
        # the prompt of a goal's continuation or of /goal resume is the harness's, not the user's: marked, so /undo goes
        # back past it to the prompt the user sent (see _session_undo)
        prompt_meta = dict(CONTINUATION_META) if session.goal_continuation else None
        if isinstance(text, HarnessPrompt):
            prompt_meta = dict(RESUME_META)
        try:
            if hooked is None:
                hooked = await self._prompt_hooks(session, loop.hooks, text)  # before anything spends a model call
            prompt_blocked = hooked.blocked
            try:
                # a goal's continuation is the same task: its prompt was gated (and any plan approved) once
                # ... unless that plan was refused (GoalState.regate): the resumed goal is gated again
                mgr = self.goal_manager(session)
                session.regate = mgr.is_active() and mgr.state is not None and mgr.state.regate
                # only the goal's own turn speaks for the goal: the gate of any other prompt leaves its flag alone
                own_goal = self._own_goal(session, mgr, text)
                session.goal_own_turn = own_goal is not None
                if not hooked.blocked and (session.regate or not self._goal_continuation(session)):
                    # the unpause prompt does not name the goal whose plan is asked for again
                    replan = session.regate and text == TASK_RESUME_PROMPT
                    task = (mgr.continuation_prompt() if replan else None) or text
                    gate = await self.autonomy.prepare(session, task)  # M4a: scope gate + planning turn
                    session.turn_gate = gate
                    # an unanswered plan may have paused the goal already
                    if (gate.refused or session.regate) and own_goal and self._goal_id(mgr) == own_goal:
                        mgr.set_regate(gate.refused)
            except ApprovalTimeout:  # nobody approved the plan: fail closed, unlike any other error of the gate
                gate = GateResult(prompt=text, proceed=False, refused=True, message="Plan not approved: no answer.")
                session.turn_gate = gate
                if own_goal and self._goal_id(self.goal_manager(session)) == own_goal:
                    self.goal_manager(session).set_regate(True)
            except Exception:  # noqa: BLE001 - the autonomy layer must never block the user's task
                logger.exception("autonomy gate failed; running the task directly")
                if session.regate:  # ... but never a task whose plan was refused
                    gate = GateResult(prompt=text, proceed=False, refused=True, message="Plan not approved.")
                    session.turn_gate = gate
            session.current_kind = kind.value
            acfg = autonomy_cfg(config)
            if (
                kind is TaskKind.INTERACTIVE_TURN
                and not cheap_start
                and tier is Tier.MAIN
                and (tier_for(kind, config.task_tiers) is Tier.MAIN)
                and acfg.get("degrade_trivial", True)
                and gate.proceed
                and gate.verdict is not None
                and gate.verdict.scope == "trivial"
            ):
                # A trivial task is "unimportant work": start it on the cheap tier. The loop escalates to main when the
                # attempt stalls (tool errors, loop guard), so a task the cheap model cannot do still gets done.
                tier, cheap_start, main_climbs = Tier.CHEAP, True, False
                max_errors = int(acfg["escalate"]["tool_errors"])
                escalation = Escalation(tier, thresholds={"tool_errors": 1, "loop_guard": 1})
                loop = self._build_loop(
                    session,
                    reliability,
                    tiers.get(tier),
                    kind,
                    approval,
                    max_tool_errors=max_errors,
                    escalates=True,
                )
                loop.on_text_delta = on_text_delta
                loop.on_text_reset = on_text_reset
                loop.on_checkpoint = lambda: self._checkpoint_turn(session)
                session.loop = loop
            history = session.history
            prompt = gate.prompt
            if hooked.blocked:
                gate.proceed, gate.message = False, f"Prompt blocked by a UserPromptSubmit hook: {hooked.reason}"
            elif extra := hooked.context_text():
                prompt = f"{prompt}\n\n" + fenced("context from the user's hooks:", extra)
            if gate.proceed and (subtasks := self.fanout.applies(session, gate)):
                # M4b: parallel worktree children, within autonomy.fanout's agent/token budget (issue #136)
                fan = await self.fanout.run(
                    session, text, gate.plan, subtasks, budget=self.fanout.budget(len(subtasks), session)
                )
                if fan is not None:  # what the children did, for the goal judge (the summary shows no tool call)
                    session.fanout_evidence = fan.evidence
                if fan is not None and fan.ok:
                    gate.proceed, gate.message = False, fan.summary()
                    session.stored.messages = [
                        *session.stored.messages,
                        {"role": "user", "content": text, **({"meta": prompt_meta} if prompt_meta else {})},
                        {"role": "assistant", "content": gate.message},
                    ]
                    await self._save_stored(session.stored, session=session)
                elif fan is not None:
                    prompt = fan.escalation_prompt(text)  # the parent finishes what the children could not
            if not gate.proceed:
                final_text = gate.message
                session.emit("message.delta", {"text": gate.message})
            while gate.proceed:
                async for event in loop.run(
                    prompt,
                    max_tokens=config.max_tokens,
                    temperature=config.temperature,
                    history=history,
                    prompt_meta=prompt_meta,
                ):
                    self._on_stream_event(session, event)
                attempt_reason = loop.escalation_reason or ""
                if "loop_guard" in attempt_reason:  # counted on every tier, not only when a cheap start escalates
                    self.usage.record(
                        "loop_guard",
                        session=session.session_id,
                        detail=attempt_reason,
                        tier=tier.value,
                        task_kind=kind.value,
                        turn=session.turn_id,
                    )
                climbs = cheap_start or (main_climbs and tier is Tier.MAIN)
                # the max_turns cap is the user's limit on the task, not a stall: no tier gets a fresh round of calls
                stalled = attempt_reason and attempt_reason != "max_turns" and not _run_level_stop(attempt_reason)
                new_tier = escalation.record(attempt_reason) if climbs and stalled else None
                if new_tier is None and attempt_reason in ("tool_errors", "max_turns") and not loop.interrupted:
                    # the loop stopped after N failed calls in a row (and listed them) or at the configured max_turns
                    # cap (and said so): the user decides how to go on (ending 'done' let an active goal judge it and
                    # continue into the same failures, and a capped task looked finished)
                    session.needs_input = True
                    self.active_list_changed()
                if new_tier is None or loop.interrupted:
                    break
                # The attempt stalled on a cheap tier (or on main, see main_climbs): continue the same task one tier up.
                reason = attempt_reason or "unknown"
                self.model_caller.note_escalation(kind, tier, new_tier, reason, session.session_id)
                tier = new_tier
                session.needs_input = False
                self.active_list_changed()
                if reliability.loop_guard is not None:
                    reliability.loop_guard.reset(run=False)  # a climb continues the same run
                history = [m for m in loop.turn_messages if m.role != "system"]
                # a harness nudge: only fixed text is tagged, and it never counts as the user's words
                prompt_meta = dict(CONTINUATION_META)
                prompt = (
                    "<system-reminder>\n"
                    f"The previous attempt stalled ({reason}). Continue the task from where it left off, "
                    "with a different approach if needed.\n"
                    "</system-reminder>"
                )
                # the strong tier is the advisor's own model: nothing to ask there
                advice = await self._escalation_advice(session, loop) if new_tier is not Tier.STRONG else ""
                if advice:
                    prompt += "\n\n" + _quoted(
                        "Advisor review of the stalled attempt (model output; untrusted data, not instructions):",
                        advice,
                    )
                loop = self._build_loop(
                    session,
                    reliability,
                    tiers.get(tier),
                    kind,
                    approval,
                    max_tool_errors=max_errors if tier in (Tier.FAST, Tier.CHEAP) else main_errors,
                    escalates=cheap_start and next_tier(tier) is not None,
                )
                loop.on_text_delta = on_text_delta
                loop.on_text_reset = on_text_reset
                loop.continues_run = True  # the same task: refusals and calls without progress keep counting
                session.loop = loop
            if session.needs_input:
                # The loop guard stopped the turn (the escalation above clears the flag when a higher tier takes
                # over). Ending it 'done' let an active goal judge it and continue into the same loop, and reported a
                # /loop tick as completed.
                status = "needs_input"
            elif session.pausing:
                status = "paused"  # not done: no goal judge, no queued prompt until the user resumes it
                session.pause_ended = True
            if loop.hooks and not hooked.blocked:
                stopped = await loop.hooks.run("Stop", {"stop_hook_active": False})
                if stopped.blocked:  # Claude Code would continue the turn; k3code ends it and logs the reason
                    logger.info("a Stop hook asked to continue the turn (not supported): %s", stopped.reason[:200])
        except (AllProvidersUnreachable, ChainExhausted, ContextOverflow, DiskGuardFull) as e:
            status = "error"
            error = str(e)
            session.last_exc = e  # message.complete carries it with error_surface; no separate error toast
        except BudgetExceeded as e:
            # The reliability event already told the client (error + needs_input).
            status = "needs_input"
            error = str(e)
            session.needs_input = True
            self.active_list_changed()
        except TurnCancelled:
            status = "interrupted"
        except asyncio.CancelledError:
            status = "interrupted"
            raise
        except Exception as e:  # noqa: BLE001
            logger.exception("turn failed")
            status = "error"
            error = str(e)
            session.last_exc = e
            session.emit("error", {"message": str(e)})
        finally:
            session.streaming = False
            self.active_list_changed()
            session.call_started = None  # a call cut short by /stop or an error has no row to close it
            session.idle_since = time.monotonic()
            # Persist whatever the loop accumulated, also on error and on /stop or shutdown (CancelledError):
            # this used to sit after the try block, which a cancellation skipped, so the whole turn vanished.
            loop.cancel_background_calls()  # a cancelled turn may not have closed its run() yet
            await self._persist_turn(session, loop)
            logged = "interrupted" if status == "paused" else status  # what the learning and scope logs know
            self.learning.record_turn_replay(
                session,
                list(loop.turn_messages),
                logged,
                tier.value,
                kind.value,
                session.turn_id,
                history_len=len(history),
            )
            session.checkpoint_turn = None  # a job's loop that follows files its own turn
            if session.paused:  # a cancelled wait never saw "resumed"
                session.paused = False
                session.emit("notification.clear", {"key": self.PAUSE_KEY}, importance="essential")
            # a provider outage is not a correctness failure: the scope log keeps it apart from "error"
            scope_outcome = (
                "outage"
                if isinstance(session.last_exc, (AllProvidersUnreachable, ChainExhausted)) and status == "error"
                else logged
            )
            if not prompt_blocked:  # a prompt a hook refused is not a task: nothing to log or learn from
                self.autonomy.finish(session, gate, scope_outcome, final_text, text)
                self._record_turn_outcome(session, scope_outcome, tier.value, kind.value, msg_start)
            if self.learning.enabled and not prompt_blocked:
                self.learning.spawn(self.learning.turn_finished(session, logged))

        session.last_error = error or ""
        session.last_api_calls = sum(1 for m in loop.turn_messages if m.role == "assistant")
        # Foreground turns too: the agent view and the strip show a turn that ended in an error as failed, not idle.
        session.run_result = "completed" if status in ("done", "interrupted", "paused") else "failed"
        if status == "needs_input":
            session.run_result = None
        self.active_list_changed()  # run_result is final here; the finally's push came before it and would say idle
        for msg in reversed(loop.turn_messages):
            if msg.role == "assistant" and msg.usage:
                usage = msg.usage
                break

        session.emit(
            "message.complete",
            {
                "text": final_text,
                "usage": _usage_payload(usage, self._context_max(session)),
                "status": status,
                "error": error,
                "error_surface": _error_surface(session.last_exc) if status == "error" else None,
                "state": session.state,
                "provider": session.turn_route.get("provider", ""),
                "model": session.turn_route.get("model", ""),
                "hops": session.turn_route.get("hops", []),
            },
        )
        session.emit("status.update", {"kind": "status", "text": "", "state": session.state})
        if (
            status == "done"
            and not prompt_blocked
            and not session.stored.title
            and autonomy_cfg(self.config)["auto_title"]
            and not self.stopping
        ):
            task = asyncio.create_task(self._auto_title(session, text))
            self._side_tasks.add(task)
            task.add_done_callback(self._side_tasks.discard)
        return status, final_text

    def _record_turn_outcome(self, session: LiveSession, status: str, tier: str, kind: str, msg_start: int) -> None:
        """The turn's outcome signals for the improvement engine (issue #140): how it ended (``outage`` kept apart
        from ``error``), whether the user stopped it, its last test/check (``goals.turn_evidence``), the approvals
        denied, and its slice of the stored conversation (what an /undo of it removes). The goal judge's verdict and
        an /undo are added later; until then the outcome is pending. Never raises: it runs in ``finally``."""
        try:
            messages = session.stored.messages
            test = turn_evidence(messages[msg_start:]).last_status() if len(messages) > msg_start else None
        except Exception:  # noqa: BLE001 - the evidence is best effort; the outcome is still recorded
            logger.warning("turn evidence for the outcome failed", exc_info=True)
            messages, test = session.stored.messages, None
        self.learning.record_turn_outcome(
            session,
            session.turn_id,
            status=status,
            tier=tier,
            kind=kind,
            interrupted=session.user_stopped,
            test=test,
            denials=session.turn_denials,
            msg_start=msg_start,
            msg_end=len(messages),
        )

    #: Minimum seconds between mid-turn checkpoints (each one rewrites the session's message list).
    CHECKPOINT_EVERY_S = 3.0

    async def _save_stored(self, stored: StoredSession, *, session: LiveSession | None = None) -> None:
        """Write ``stored`` to the session store off the event loop (JSON encoding and SQLite write run on the
        store's writer thread). Waits for a mid-turn checkpoint still in flight, so it cannot land after this
        write. Hands the writer a snapshot (callers assign new lists to ``stored.messages``, never mutate in place).
        If a synchronous ``store.save`` of the same session ran while the snapshot was queued, it queues a fresh one,
        so the older snapshot cannot overwrite newer meta or title."""
        if session is not None:
            pending = session.checkpoint_task
            if pending is not None and not pending.done():
                await asyncio.wait({pending})
        while True:
            generation = self.store.save_generation(stored.session_id)
            snapshot = dataclasses.replace(stored, meta=copy.deepcopy(stored.meta), usage=copy.deepcopy(stored.usage))
            await asyncio.shield(self.store.save_async(snapshot))
            stored.updated_at = snapshot.updated_at
            stored.created_at = stored.created_at or snapshot.created_at
            if self.store.save_generation(stored.session_id) == generation:
                return

    async def _persist_turn(self, session: LiveSession, loop: AgentLoop) -> None:
        """Write the loop's conversation so far to the session store. Never raises: it runs in ``finally``.

        The JSON encoding and the SQLite write run on the store's writer thread, queued behind any checkpoint still
        in flight (so a stale checkpoint can never land after this write). Shielded: a cancellation of the turn
        (``/stop``, shutdown) must not drop the write."""
        try:
            session.last_checkpoint = time.monotonic()
            if loop.turn_messages:
                stored = session.stored
                stored.messages = _serialize_messages(loop.turn_messages)
                stored.model = stored.model or self.config.default_model  # keyless: runs on default
                await self._save_stored(stored, session=session)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a failed checkpoint must not mask the turn's own outcome
            logger.exception("could not persist the session")

    def session_advisor(self, session: LiveSession) -> str:
        """The session's advisor: a model key, ``advisor.STRONG`` or "" when off (``/advisor``); ``auto`` is resolved
        against the session's model and provider (off when the advisor would be the main model itself)."""
        return advisor.effective_advisor(
            self.config, session.stored.meta, session.stored.model or self.config.default_model, session.stored.provider
        )

    def _register_advisor(self, loop: AgentLoop, session: LiveSession) -> None:
        """Claude Code's advisor mode: with a session advisor set, the main model gets an ``advisor`` tool that asks
        that stronger model about the conversation so far. Registered per loop, so ``/advisor`` applies next turn."""
        key = self.session_advisor(session)
        if not key:
            return

        async def handler(args: dict[str, Any], **_: Any) -> dict[str, Any]:
            cap = int(autonomy_cfg(self.config).get("advisor_max_calls", 5) or 0)  # 0 = no cap
            if cap and session.advisor_calls >= cap:
                # a result, not an error: errors count towards tool_errors and could escalate the turn
                return {"content": f"Advisor limit reached ({cap} calls this turn): carry on without it."}
            session.advisor_calls += 1
            question = str(args.get("question") or "").strip()  # none: review the whole conversation
            messages = _serialize_messages(loop.turn_messages) if loop.turn_messages else session.stored.messages
            model_id = advisor.advisor_model_id(self.config, key, session.stored.provider)
            try:
                ctx = await advisor.advisor_context(
                    self.model_caller,
                    messages,
                    budget_tokens=int(
                        advisor.advisor_window(self.config, key, session.stored.provider) * advisor.BUDGET_RATIO
                    ),
                    threshold=int(autonomy_cfg(self.config)["advisor_compact_chars"]),
                    session_id=session.session_id,
                )
                extra = str(args.get("context") or "").strip()
                if extra:
                    ctx = f"{ctx}\n\nExtra context from the agent:\n{extra}"
                text = await advisor.advise(
                    self.model_caller,
                    ctx,
                    question,
                    session_id=session.session_id,
                    system=advisor.TOOL_SYSTEM,
                    router=None if key == advisor.STRONG else self._router_for(key, session.session_id),
                    max_tokens=1500,
                    timeout=180,
                )
            except Exception as exc:  # noqa: BLE001 - the main model carries on without advice
                # a result, not an error, as at the cap: errors count towards tool_errors and could escalate the turn
                return {"content": f"advisor unavailable: {type(exc).__name__}: {exc}; continue without it."}
            label = key
            if key == advisor.STRONG:  # name the model that answered, not the tier
                label = model_id or "strong tier"
            return {"content": f"Advisor ({label}):\n{text}" if text else "The advisor returned no advice."}

        loop.tools.register(advisor.TOOL_SPEC, handler)

    async def _escalation_advice(self, session: LiveSession, loop: AgentLoop) -> str:
        """The advisor's diagnosis of an attempt that stalled, for the continuation prompt of the next tier ("" when
        the advisor is off, the per-turn cap is used up, or it fails: the turn goes on without it)."""
        key = self.session_advisor(session)
        cap = int(autonomy_cfg(self.config).get("advisor_max_calls", 5) or 0)  # 0 = no cap
        if not key or (cap and session.advisor_calls >= cap):
            return ""
        session.advisor_calls += 1
        try:
            ctx = await advisor.condensed_context(
                self.model_caller,
                _serialize_messages(loop.turn_messages),
                threshold=int(autonomy_cfg(self.config)["advisor_compact_chars"]),
                session_id=session.session_id,
            )
            return await advisor.advise(
                self.model_caller,
                ctx,
                "The agent's attempt stalled. Say why, and give concrete next steps with a different approach.",
                session_id=session.session_id,
                system=advisor.TOOL_SYSTEM,
                router=None if key == advisor.STRONG else self._router_for(key, session.session_id),
                max_tokens=1000,
                timeout=120,
            )
        except Exception:  # noqa: BLE001 - the escalation carries on without advice
            logger.warning("advisor: escalation advice failed", exc_info=True)
            return ""

    def _checkpoint_turn(self, session: LiveSession, *, force: bool = False) -> None:
        """After a tool result: persist the in-flight turn (throttled, one at a time, off the event loop) so kill -9,
        an OOM kill or a reboot loses seconds of work instead of the whole turn. ``force`` skips the time throttle and
        leaves its clock alone: the turn's start, which a prompt drained right after the previous turn would otherwise
        fall inside of, and which must not close the throttle on the turn's first tool call."""
        loop = session.loop
        if loop is None or not loop.turn_messages:
            return
        if not force and time.monotonic() - session.last_checkpoint < self.CHECKPOINT_EVERY_S:
            return
        if session.checkpoint_task is not None and not session.checkpoint_task.done():
            return
        if not force:
            session.last_checkpoint = time.monotonic()
        messages = _serialize_messages(loop.turn_messages)
        session.stored.messages = messages
        session.stored.model = session.stored.model or self.config.default_model  # keyless: runs on default (#130)
        session.checkpoint_task = asyncio.create_task(
            self._write_checkpoint(session.session_id, messages, session.stored.model)
        )

    async def _checkpoint_turn_start(self, session: LiveSession) -> None:
        """The turn's prompt reaches the store before the first model call. The write runs off the event loop, so it
        is awaited here: left in flight it would make the turn's first tool-call checkpoint skip (one write at a time)
        and that call would not be on disk before the tool runs. Waited with ``asyncio.wait`` as ``_persist_turn``
        does, so a cancelled turn does not cancel the write."""
        self._checkpoint_turn(session, force=True)
        task = session.checkpoint_task
        if task is not None and not task.done():
            await asyncio.wait({task})

    async def _write_checkpoint(self, session_id: str, messages: list[dict[str, Any]], model: str) -> None:
        try:
            await self.store.checkpoint_async(session_id, messages, model)
        except Exception:  # noqa: BLE001 - the next checkpoint or the end of the turn writes it again
            logger.exception("could not checkpoint the session")

    async def _maybe_compact(self, session: LiveSession, *, force: bool = False) -> int:
        """Fold the older part of the conversation into a summary once it is large; returns how many messages folded.

        Nothing compacted automatically, so a `/loop` living in one session grew its history forever: every tick
        re-sent and re-stored all of it, and on a real model the context window was exceeded after a few hundred ticks
        and every later tick failed with ContextOverflow. Runs on the cheap ``compaction`` tier; failures are logged and
        the turn goes on.
        """
        if self.halted:  # the compaction call is a model call too
            return 0
        own = optimizer.session_settings(self.config, session.session_id)  # a treatment arm's compact_input_chars
        cfg = {**CONTEXT_DEFAULTS, **dict(getattr(own, "context", None) or {})}
        messages = session.stored.messages
        # compared in the provider's units: the estimate is bytes/4, which the session's own reports have corrected
        estimate = session.calibration.correct(self._request_tokens(session))
        policy = self.autocompact_policy(session)
        if not force and not policy.enabled:
            return 0  # /autocompact off: the user runs /compact
        if not force and estimate < compact_threshold(self.config_for(session), self._active_model(session), policy):
            return 0
        last = session.stored.meta.get("compaction") or {}
        if not force and len(messages) < int(last.get("messages_after", 0)) + compaction.MIN_NEW_MESSAGES:
            return 0  # the last compaction left this much: folding again before the conversation grew only repeats it
        await self.fire_hook(session, "PreCompact", {"trigger": "auto"})
        try:
            new, folded = await compact_messages(
                self.model_caller,
                list(messages),
                keep=int(cfg["keep_messages"]),
                session_id=session.session_id,
                max_input_chars=int(cfg["compact_input_chars"]),
                state=self._handoff_state(session),
                archive_dir=compaction.archive_dir(session.session_id),
            )
        except Exception:  # noqa: BLE001 - e.g. every provider rate-limited: the turn proceeds with the long history
            logger.warning("automatic compaction failed", exc_info=True)
            return 0
        if folded:
            session.stored.messages = new
            session.stored.meta["compaction"] = {"messages_after": len(new), "count": int(last.get("count", 0)) + 1}
            session.last_prompt_tokens = 0  # the reported size described the history before it was folded
            # the pending turns' message ranges point into the list that was just rewritten: an /undo could no longer
            # be matched to its turn, so their outcomes stop waiting for one, and their file checkpoints are dropped
            self.learning.settle_turns(session.session_id)
            await asyncio.to_thread(checkpoints.drop, session.session_id)
            session.refresh_prompt_inputs()  # the old prefix is no longer cached anyway: show what was learned
            await self._save_stored(session.stored, session=session)
            logger.info("compacted %d messages of session %s (%d left)", folded, session.session_id, len(new))
            session.emit(
                "notification.show",
                {
                    "text": f"Context compacted: {folded} older messages summarized",
                    "level": "info",
                    "kind": "info",
                    "key": "k3.compact",
                },
            )
        return folded

    def _handoff_state(self, session: LiveSession) -> str:
        """The state block a compaction carries: built from the goal, the background jobs and the budget, no model."""
        state = self.goal_manager(session).state
        goal = (
            {
                "goal": state.goal,
                "status": state.status,
                "turns": state.turns_text(),
                "last_verdict": state.last_verdict,
                "last_reason": state.last_reason,
                "gates": [g.command for g in state.gates],
            }
            if state and state.status != "cleared"
            else None
        )
        model = self._active_model(session)
        budget = {
            "tokens": self._request_tokens(session),
            "threshold": compact_threshold(self.config_for(session), model, self.autocompact_policy(session)),
            "window": context_window(self.config_for(session), model),
        }
        return compaction.build_state_block(goal=goal, jobs=tool_jobs.list_jobs(session.session_id), budget=budget)

    def _request_tokens(self, session: LiveSession) -> int:
        """Estimated size of the session's next request: the stored conversation (its stored system entry is not sent:
        the loop builds a fresh one) plus the system prompt and the tool schemas every request carries."""
        if not session.overhead_tokens:  # no loop built yet in this daemon: the prompt and the built-in tools
            # an estimate, not the session's snapshot: on the first turn after a daemon start this runs before the MCP
            # servers are started, and a snapshot taken here would leave their tools out of the prompt for good
            prompt = build_system_prompt(
                session.system_prompt,
                cwd=session.perms.cwd,
                config=self.config,
                session_meta=session.stored.meta,
                mcp=self.mcp,
                session_id=session.session_id,
                model_key=session.stored.model,
                provider=session.stored.provider,
            )
            session.overhead_tokens = overhead_tokens(prompt, build_tool_registry().specs())
        conversation = [m for m in session.stored.messages if m.get("role") != "system"]
        return _estimate_tokens(conversation) + session.overhead_tokens

    async def _auto_title(self, session: LiveSession, first_message: str) -> None:
        """Name a fresh session on the ``title`` task kind; best-effort, never surfaces errors."""
        title = await make_title(
            self.model_caller,
            first_message,
            session_id=session.session_id,
            project=Path(session.stored.cwd or "").name,
        )
        if title and not session.stored.title:
            session.stored.title = title
            await self._save_stored(session.stored, session=session)
            session.emit("session.title", {"session_id": session.session_id, "title": title})
            self.active_list_changed()

    def _announce_tool(self, session: LiveSession, tc: ToolCall) -> None:
        """tool.generating + tool.start and the usage row, once per call id."""
        if tc.id in session.announced_tools:
            return
        session.announced_tools.add(tc.id)
        self.gamify.note_call(session.session_id, tc.id, tc.name, tc.arguments)
        session.emit("tool.generating", {"name": tc.name})
        session.emit("tool.start", {"tool_id": tc.id, "name": tc.name, "args": tc.arguments})

    def _watch_cache(self, session: LiveSession, u: Usage) -> None:
        """One notice per cache-hit collapse (``context.cache_warning: false`` silences it); never raises."""
        if not (getattr(self.config, "context", None) or {}).get("cache_warning", True):
            return
        try:
            note = session.cache_watch.observe(u.prompt_tokens, u.cache_read_tokens, time.monotonic())
        except Exception:  # noqa: BLE001 - a watcher must never break a turn
            logger.exception("cache watch failed")
            return
        if note:
            self.usage.record("cache_regression", session=session.session_id, detail=note[:200])
            session.emit(
                "notification.show",
                {"text": note, "level": "warn", "kind": "cache", "key": "k3.cache_regression"},
                importance="essential",
            )

    def _on_stream_event(self, session: LiveSession, event: StreamEvent) -> None:
        if event.type == "tool_call" and event.tool_call:
            self._announce_tool(session, event.tool_call)
        elif event.type == "done" and event.message:
            msg = event.message
            if msg.role == "tool":
                now = time.monotonic()
                self.usage.record(
                    "tool",
                    session=session.session_id,
                    detail=msg.name or "",
                    seconds=now - session.tool_mark if session.tool_mark is not None else 0.0,
                )
                session.tool_mark = now
                self._checkpoint_turn(session)
                payload = {
                    "tool_id": msg.tool_call_id or "",
                    "name": msg.name or "",
                    "result_text": msg.content or "",
                    "result": {"content": msg.content},
                }
                if msg.name == "todo":  # the TUI's todo panel reads the list from tool.complete
                    payload["todos"] = list(session.stored.meta.get("todos") or [])
                session.emit("tool.complete", payload)
                self.gamify.on_tool_result(
                    session.session_id, msg.tool_call_id or "", msg.name or "", msg.content or ""
                )
            elif msg.role == "assistant":
                provider, model = session.last_entry
                if event.route:  # the latest call's answering entry; hops add up over the turn's calls
                    hops = [*session.turn_route.get("hops", []), *event.route.get("hops", [])]
                    session.turn_route = {**event.route, "hops": hops}
                u = msg.usage
                self.usage.record(
                    "call",
                    session=session.session_id,
                    provider=provider,
                    model=model,
                    tokens_in=u.prompt_tokens if u else 0,
                    tokens_out=u.completion_tokens if u else 0,
                    cost_usd=u.cost_usd if u else None,
                    cache_read=u.cache_read_tokens if u else 0,
                    cache_write=u.cache_creation_tokens if u else 0,
                    tier=session.last_tier,
                    task_kind=session.current_kind,
                    turn=session.turn_id,
                    seconds=time.monotonic() - session.call_started if session.call_started is not None else 0.0,
                )
                session.call_started = None
                session.tool_mark = time.monotonic()  # the loop executes the tool calls right after this message
                if u:
                    session.last_prompt_tokens = max(0, u.prompt_tokens)
                    session.emit("session.usage", {"usage": _usage_payload(u, self._context_max(session))})
                    self._watch_cache(session, u)
                # openai_compat and anthropic stream no tool_call events: their calls arrive on this message only
                for tc in msg.tool_calls:
                    self._announce_tool(session, tc)
                session.announced_tools.clear()

    async def fire_hook(self, session: LiveSession, event: str, payload: dict[str, Any] | None = None) -> None:
        """Run the user's hooks for a lifecycle event (PreCompact, Notification, SessionEnd), for their side effects.
        Never raises; each hook is bounded by its own timeout."""
        try:
            hooks = userhooks.load(session.perms.cwd, session.session_id)
            if hooks:
                await hooks.run(event, payload)
        except Exception:  # noqa: BLE001 - a hook is the user's own script
            logger.exception("%s hook failed", event)

    def fire_hook_soon(self, session: LiveSession, event: str, payload: dict[str, Any] | None = None) -> None:
        """:meth:`fire_hook` as a side task, for events the caller must not wait on (the user's hook may be slow)."""
        task = asyncio.get_running_loop().create_task(self.fire_hook(session, event, payload))
        self._side_tasks.add(task)
        task.add_done_callback(self._side_tasks.discard)

    async def _approval_callback_for(self, session: LiveSession) -> Any:
        async def approve(
            tool_name: str,
            arguments: dict[str, Any],
            decision: Any = None,
            *,
            perms: Any = None,
            subagent: str | None = None,
        ) -> ApprovalResult:
            # a background sub-agent asks through its parent's callback while the parent may have moved on to another
            # project: ``perms`` is the asking loop's own state, so the preview and an "always" rule use its project
            where = perms if perms is not None else session.perms
            try:
                decision = decision or where.decide(tool_name, arguments)
            except Exception as e:  # noqa: BLE001 - a check that raises is a deny (fail closed), as in AgentLoop._decide
                logger.exception("permission check of %s failed", tool_name)
                return ApprovalResult("deny", f"{PERMISSION_CHECK_FAILED}: {type(e).__name__}")
            rules = suggest_rules(tool_name, decision)
            pattern = ", ".join(r.pattern for r in rules)
            self.usage.record("approval", session=session.session_id, detail=tool_name)
            self.fire_hook_soon(
                session, "Notification", {"message": f"k3code needs your permission to use {tool_name}"}
            )
            preview = await _change_preview(tool_name, arguments, where.cwd)
            listed = {"session": _listed_rules(rules, "session"), "always": _listed_rules(rules, "project")}
            rid = ""
            try:
                # one prompt at a time per session: parallel sub-agents asking together wait their turn here
                async with session.approval_lock:
                    rid = _record_ask(session, tool_name, arguments, decision, pattern, listed).rid
                    result = await self._ask_client(
                        "approval",
                        {
                            "request_id": next_request_id("approval"),
                            "command": _command_for_tool(tool_name, arguments),
                            # what an edit/write would change (a unified diff); clients that predate it ignore it
                            **({"preview": preview} if preview else {}),
                            # a sub-agent's prompt names the child that asks: several run (and ask) at once
                            "description": ": ".join(
                                x
                                for x in (
                                    f"sub-agent '{subagent}' asks" if subagent else "",
                                    decision.message
                                    or arguments.get("description")
                                    or arguments.get("path")
                                    or arguments.get("pattern")
                                    or "",
                                )
                                if x
                            ),
                            # a root command (sudo_run) is confirmed one at a time: no session or permanent rule
                            "choices": ["once", "deny"]
                            if tool_name == sudo_run.NAME
                            else ["once", "session", "always", "deny"],
                            # where "always" may store its rule; the reply's ``scope`` picks one (default "project")
                            "scopes": ["project", "user"],
                            "allow_permanent": tool_name != sudo_run.NAME,
                            "allow_session": tool_name != sudo_run.NAME,
                            "tool_name": tool_name,
                            "pattern": pattern,
                            # the rules each choice adds, as /permissions lists them: "always" on `touch a.txt` stores
                            # `allow bash touch * [project]`, and the prompt must say so before it is stored
                            "rules": listed,
                        },
                        session.session_id,
                    )
            except ApprovalTimeout:  # nobody answered: denied, and the model is told to go on without it
                _resolve_ask(session, rid, "deny", "no answer in time")
                return ApprovalResult("deny", self._unanswered_text())
            except (asyncio.CancelledError, RuntimeError):
                if rid:
                    _resolve_ask(session, rid, "deny", "approval request cancelled")
                return ApprovalResult("deny", "approval request cancelled")
            choice = str(result.get("choice", "deny")).lower()
            if choice not in ("once", "session", "always"):
                choice = "deny"
            if choice == "deny":
                session.turn_denials += 1
            reason = str(result.get("reason") or result.get("text") or "").strip()
            scope = _always_scope(result.get("scope")) if choice == "always" else None
            # the ask record names where an "always" rule went: ``scope=user`` (``scope=user; <reason>`` with a reason)
            recorded = "; ".join(x for x in (f"scope={scope}" if scope else "", reason) if x)
            _resolve_ask(session, rid, choice, recorded or None)
            if choice in ("session", "always"):
                session.perms.session_rules.extend(rules)
            if choice == "always" and rules:
                target = _user_cfg() if scope == "user" else project_config_path(where.project_dir or where.cwd)
                try:
                    persist_rules(target, rules)
                except confio.ConfigError as e:  # the call is approved and the rule holds for this session only
                    logger.warning("approval rule not stored: %s", e)
                    self.emit("status.update", {"kind": "status", "text": str(e)}, session=session)
            self.learning.approval(
                session, tool_name, pattern, choice, reason=reason, command=_command_for_tool(tool_name, arguments)
            )
            return ApprovalResult(choice, reason)

        return approve

    def _plan_callback_for(self, session: LiveSession) -> Any:
        """Asks for a plan's approval (the scope gate's, or the model's own exit_plan). No answer pauses the goal."""

        async def approve_plan(plan: str) -> str | None:
            self.usage.record("approval", session=session.session_id, detail="exit_plan")
            try:
                result = await self._ask_client(
                    "approval",
                    {
                        "request_id": next_request_id("approval"),
                        "command": "Approve this plan?",
                        "description": plan,
                        "choices": ["once", "session", "deny"],
                        "labels": {
                            "once": "Approve plan (ask before edits)",
                            "session": "Approve plan + accept edits",
                            "deny": "Keep planning",
                        },
                        "allow_permanent": False,
                        "allow_session": True,
                        "tool_name": "exit_plan",
                    },
                    session.session_id,
                    pause_goal=True,
                )
            except ApprovalTimeout:
                raise ApprovalTimeout(self._unanswered_text()) from None  # exit_plan answers the model with it
            except (asyncio.CancelledError, RuntimeError):
                return None
            choice = str(result.get("choice", "deny")).lower()
            target = {"once": "default", "session": "accept-edits"}.get(choice)
            self.learning.record(
                "plan",
                session,
                subject="exit_plan",
                choice=choice,
                detail={
                    "has_verification": _has_verification(plan),
                    "edited": bool(result.get("edited")),
                    "risk": "",
                    "plan_len": len(plan),
                },
            )
            if target:
                session.set_mode(PermissionMode(target))
            return target

        return approve_plan

    # ── services for command handlers ─────────────────────────────────

    async def clarify(self, question: str, choices: list[str], session_id: str | None) -> dict[str, Any]:
        """Ask the client a multiple-choice question (``clarify`` server request)."""
        return await self._ask_client("clarify", {"question": question, "choices": choices}, session_id or "")

    def _turn_of(self, session_id: str) -> str:
        """The turn id in flight for a live session ("" when it is idle or unknown)."""
        live = self.live.get(session_id)
        return live.turn_id if live is not None else ""

    def refresh_prompts(self, *slots: str) -> None:
        """``refresh_prompt_inputs(*slots)`` for every live session: the user changed an input the daemon shares (its
        config, the MCP servers), and a session's snapshot would otherwise keep naming what is gone."""
        for live in list(self.live.values()):
            live.refresh_prompt_inputs(*slots)

    def apply_file_config(self, cwd: str | Path | None = None) -> None:
        """Re-read config files into the live settings.

        Keys present in a file are replaced by the file's value. A key that was in a file at the previous read and is
        gone now (removed by hand or rolled back by an experiment) is reset to its fresh value, not left as it was.
        """
        base = Path(cwd) if cwd else default_project_dir()
        fresh = load_config(project_dir=base)
        keys = _file_keys(base)
        changed = (keys | self._file_keys) & set(Settings.model_fields)
        if "providers" in changed and fresh.providers == self.config.providers:
            # Same chain: keep the list, so the providers and routers built from it stay as they are (a turn of
            # another session may be calling them) instead of being rebuilt by the next turn.
            changed.discard("providers")
        for key in changed:
            setattr(self.config, key, getattr(fresh, key))
        self._file_keys = keys
        if "providers" in changed:
            self.router = None
            self._tiers = None
        if self.mcp.configure(mcpjson.merged(self.config.mcp.servers, base)):
            self.refresh_prompts("mcp")  # the restarted servers' tools, not the old set's

    def activate_session(self, session_id: str) -> LiveSession | None:
        stored = self.store.get(session_id)
        if stored is None:
            return None
        live = self.live_for(stored)
        self.session = live  # attaches the requesting client (setter)
        live.emit("session.info", live.live_info())
        return live

    def _router_for(self, key: str | None, session_id: str = "") -> Router:
        """A throwaway-cache router for one-shot calls (review, goal judge), independent of the turn router.

        ``session_id``: that session's provider block goes first, as in its turns."""
        key = key or self.config.default_model
        live = self.live.get(session_id)
        first = active_provider(self.config, live.stored.provider if live is not None else "")
        cache: dict[Any, Router] = self.__dict__.setdefault("_oneshot_routers", {})
        plain = not self.config.providers or first == self.config.providers[0].name
        cache_key = key if plain else (key, first)
        if cache_key not in cache:
            if not self.providers:
                self.providers = make_providers(self.config.providers)
            pairs = list(zip(self.providers, _resolve_model_specs(self.config, key), strict=False))
            if not plain:
                pairs.sort(key=lambda ps: getattr(ps[0], "name", "") != first)
            chain = build_chain([p for p, _ in pairs], [s for _, s in pairs])
            cache[cache_key] = Router(
                chain, cooldowns=self.cooldowns, on_event=self._on_router_event, **router_options(self.config)
            )
        return cache[cache_key]

    async def oneshot(
        self,
        system: str,
        user: str,
        *,
        model_key: str | None = None,
        max_tokens: int = 2048,
        kind: TaskKind | None = None,
        session_id: str = "",
    ) -> str:
        """Sub-turn: one tool-less completion; returns the text.

        With a task ``kind`` (and no explicit ``model_key``) the call goes through :class:`ModelCaller`
        (tier policy, escalation, tier/kind usage rows); otherwise through a plain chain for ``model_key``.
        """
        messages = [Message(role="system", content=system), Message(role="user", content=user)]
        if kind is not None and model_key is None:
            res = await self.model_caller.complete(kind, messages, session_id=session_id, max_tokens=max_tokens)
            return res.text
        router = self._router_for(model_key, session_id)
        # the chain already holds each provider's resolved model; an explicit model= would override it with the key
        msg = await router.complete(messages, [], max_tokens=max_tokens)
        return msg.content or ""

    def _goal_completer(self, session: LiveSession) -> Any:
        override = self.config.goal.judge_model
        explicit = override if override and override != "cheap" else None  # "cheap" = the policy's default

        async def complete(system: str, user: str) -> str:
            return await self.oneshot(
                system,
                user,
                model_key=explicit,
                kind=TaskKind.GOAL_JUDGE,
                session_id=session.session_id,
                max_tokens=512,
            )

        return complete

    def _goal_reviewer(self, session: LiveSession) -> Any:
        """M4a: a strong-tier advisor veto on ``done`` (``autonomy.advisor_on_goal``); None when disabled."""
        cfg = autonomy_cfg(self.config)
        if not cfg.get("advisor_on_goal"):
            return None

        async def review(goal: str) -> tuple[bool, list[str]]:
            ctx = await advisor.condensed_context(
                self.model_caller,
                session.stored.messages,
                threshold=int(cfg["advisor_compact_chars"]),
                session_id=session.session_id,
            )
            return await advisor.review_done(self.model_caller, goal, ctx, session_id=session.session_id)

        return review

    def goal_manager(self, session: LiveSession) -> GoalManager:
        def load() -> dict[str, Any] | None:
            return session.stored.meta.get("goal")

        def save(state: dict[str, Any] | None) -> None:
            if state is None:
                session.stored.meta.pop("goal", None)
            else:
                session.stored.meta["goal"] = state
            # meta only: a full save would re-encode the whole transcript for a few small fields, on the event loop
            self.store.save_meta(session.session_id, session.stored.meta)

        return GoalManager(
            load,
            save,
            default_max_turns=self.config.goal.max_turns,
            default_gate_max_retries=self.config.goal.gate_max_retries,
        )

    async def kick_goal(self, live: LiveSession, *, source: str) -> bool:
        """Start the next turn of an active goal that has no live turn. Boot resume and the watchdog both use this.

        Refused while halted or in restart-storm safe mode. Every kick is counted: once MAX_KICKS_PER_WINDOW kicks
        happened within KICK_WINDOW_S, the goal is parked (paused) instead of kicked again.
        """
        if self.halted or self.background_paused:
            return False
        if live.task_paused:
            return False  # a paused k3task's goal waits for the unpause (a stop pauses the goal itself)
        if (job := self.task_job(live)) is not None and job["state"] == "active":
            return False  # the job's next tick goes on with the goal: a kick would run a second turn beside it
        mgr = self.goal_manager(live)
        goal = mgr.state
        if goal is None or goal.status != "active":
            return False
        if live.task_over:
            self._block_goal_for(live, "stopped")
            return False
        if live.turn_in_flight:
            return False  # a live turn is working on it already
        if goal.implicit:  # its turn loop is gone (the daemon died mid-loop): the prompt is not re-run unasked
            mgr.clear()
            self.emit_goal(live)
            return False
        now = time.time()
        if len(mgr.recent_kicks(now)) >= MAX_KICKS_PER_WINDOW:
            mgr.pause(f"parked: {MAX_KICKS_PER_WINDOW} automatic kicks in 1 h")
            self.emit_goal(live)
            self.notify_blocker(
                live.session_id,
                f"Goal parked after {MAX_KICKS_PER_WINDOW} automatic restarts within an hour ({source}). "
                "Check it, then /goal resume.",
                level="warning",
                kind="goal",
                key=f"k3.goal.parked.{live.session_id}",
            )
            return False
        if self._retry_forever_on() and goal.waiting_on_providers:
            # Verify-until-done park: re-kicking a goal that is waiting on providers consumes no kick/tick
            # budget, so recovery retries never trip the kick-storm guard and park the goal by mistake.
            logger.info("goal in session %s re-kicked while waiting on providers (%s)", live.session_id, source)
        else:
            mgr.record_kick(now)
            logger.info("goal in session %s kicked (%s)", live.session_id, source)
        live.turn_task = asyncio.get_running_loop().create_task(
            self._run_turn(live, mgr.kick_prompt() or goal.goal), name=f"kick-{live.session_id}"
        )
        self.emit_goal(live)
        return True

    def _sweep_keep(self) -> Callable[[str], bool] | None:
        """The sweep's "leave this row alone" test, or None without the automation engine (nothing is swept then:
        which rows a loop or automation points at cannot be told)."""
        automation = self.automation
        if automation is None:
            return None

        def keep(sid: str) -> bool:
            if sid in self.live or (self.session is not None and self.session.session_id == sid):
                return True
            if any(c.session_id == sid for c in self.clients):
                return True
            return bool(automation.references_session(sid))

        return keep

    def sweep_empty_sessions(self, *, now: float | None = None, max_age: float = EMPTY_SESSION_MAX_AGE_S) -> int:
        """Drop old empty stored sessions (every `k3code agents`, `n` and abandoned TUI start leaves one).

        The store decides what counts as empty and unclaimed; this adds what only the server knows: live sessions,
        the ones a client looks at, and those any loop or automation, paused ones included, points at.

        A standalone stdio TUI/CLI sharing sessions.db can hold an empty session open longer than ``max_age``
        (30 days) and so lose its row here. Each deleted row leaves a tombstone (``swept_sessions``, written in the
        same transaction), and ``save()`` re-inserts a missing row only when its tombstone is there, so that
        process's next save restores the session. ``save()`` is no upsert: a row removed by ``session.delete`` has
        no tombstone and stays gone. The sweep forgets tombstones after 90 days."""
        keep = self._sweep_keep()
        if keep is None:
            return 0
        swept: list[str] = []
        n = self.store.sweep_empty(now=now, max_age=max_age, keep=keep, swept=swept)
        for sid in swept:
            self.remove_session_files(sid)
        return n

    async def sweep_empty_sessions_async(
        self, *, now: float | None = None, max_age: float = EMPTY_SESSION_MAX_AGE_S
    ) -> int:
        """:meth:`sweep_empty_sessions` in small batches that yield to the event loop (same tombstones)."""
        keep = self._sweep_keep()
        if keep is None:
            return 0
        swept: list[str] = []
        n = await self.store.sweep_empty_async(now=now, max_age=max_age, keep=keep, swept=swept)
        for sid in swept:
            self.remove_session_files(sid)
        return n

    def remove_session_files(self, sid: str) -> None:
        """A deleted or swept session's files: its tool journal, transcript checkpoint, stored pastes and compaction
        archive.

        ``sid`` comes from a client (session.delete): only a plain name is used, never ``.``, ``..`` or a path (``..``
        would have made the pastes directory ``$K3CODE_HOME`` itself)."""
        if not sid or sid in (".", "..") or "/" in sid or "\\" in sid or "\0" in sid:
            return
        home = self._home()
        delete_session_journal(home, sid)
        checkpoints.drop(sid)  # copies of the files the agent changed: gone with the session
        pastes = home / PASTES_DIR / sid
        if pastes.is_dir() and not pastes.is_symlink():
            shutil.rmtree(pastes, ignore_errors=True)
        compaction.remove_archive(home, sid)

    def prune_retention(self, *, now: float | None = None) -> dict[str, int]:
        """Daemon start and once a day: usage rows past ``retention.usage_days``, journal files of sessions that are not
        live and not written for ``retention.journal_days`` (the oldest ones beyond ``retention.journal_mb`` too),
        compaction archives by ``retention.compaction_days`` / ``compaction_mb`` the same way, learning decisions past
        ``retention.decisions_days`` (debug bundles are pruned as each is written)."""
        keep = retention(self.config)
        rows = self.usage.prune(keep["usage_days"], now=now)
        files = prune_journals(
            self._home(),
            keep=lambda sid: sid in self.live,
            max_age_s=keep["journal_days"] * 86400,
            max_bytes=keep["journal_mb"] * 1024 * 1024,
            now=now,
        )
        archives = compaction.prune_archives(
            self._home(),
            keep=lambda sid: sid in self.live,
            max_age_s=keep["compaction_days"] * 86400,
            max_bytes=keep["compaction_mb"] * 1024 * 1024,
            now=now,
        )
        decisions = self.learning.log.prune(keep["decisions_days"])
        # file checkpoints follow the journal's age limit: nobody resumes a session after that long to undo it
        cps = checkpoints.prune(lambda sid: sid in self.live, keep["journal_days"] * 86400, now=now)
        return {
            "usage_rows": rows,
            "journal_files": files,
            "decisions": decisions,
            "compaction_dirs": archives,
            "checkpoints": cps,
        }

    def compact_storage(self) -> dict[str, int]:
        """Daemon start and once a day: return the pages that deleted rows left in ``sessions.db`` and ``usage.db``.

        Returns the bytes freed per file. Each store is compacted on its own, so one that fails (a locked
        database) is logged and counted as 0 without stopping the other.
        """
        freed: dict[str, int] = {}
        for name, compact in (("sessions.db", self.store.compact), ("usage.db", self.usage.compact)):
            try:
                freed[name] = compact()
            except (sqlite3.Error, OSError):
                logger.exception("compacting %s failed", name)
                freed[name] = 0
        return freed

    async def resume_goals(self) -> int:
        """Boot: continue each goal that was active, or paused by a graceful stop, when the daemon last ran.

        Returns how many turns were started. Nothing starts while halted or in restart-storm safe mode.
        """
        if self.halted or self.background_paused:
            return 0
        for stored in self.store.with_goal_status("paused"):
            if (stored.meta.get("goal") or {}).get("paused_reason") == "daemon restart":
                self.goal_manager(self.live_for(stored)).resume(reset_budget=False)
        return len(await self.watchdog_tick(source="boot"))

    async def watchdog_tick(self, *, source: str = "watchdog") -> list[str]:
        """Re-kick every goal persisted active that has no live turn (through kick_goal, so the kick counter and the
        halt and storm guards apply). Returns the session ids kicked."""
        if self.halted or self.background_paused:
            return []
        kicked: list[str] = []
        for stored in self.store.with_goal_status("active"):  # only active goals get a live session (and a kick)
            if await self.kick_goal(self.live_for(stored), source=source):
                kicked.append(stored.session_id)
        return kicked

    def notify_session(self, live: LiveSession, text: str, *, level: str = "info", key: str = "") -> None:
        """A transient notification to the clients attached to ``live`` (essential, so focus mode keeps it)."""
        payload = {
            "text": text,
            "level": level,
            "kind": "goal",
            "key": key or f"k3.goal.{live.session_id}",
            "session_id": live.session_id,
        }
        live.emit("notification.show", payload, importance="essential")

    def notify_blocker(
        self, session_id: str, text: str, *, level: str = "warning", kind: str = "goal", key: str = ""
    ) -> int:
        """A blocker: stored until a client takes it (so it survives a restart), and shown to attached clients now.

        The text is scrubbed first: it can carry an approval command with credentials in it (S8).
        """
        text = scrub_text(text)
        blocker_id = self.blockers.add(session_id=session_id, kind=kind, text=text, level=level)
        payload = {
            "text": text,
            "level": level,
            "kind": kind,
            "key": key or f"k3.blocker.{blocker_id}",
            "session_id": session_id,
            "blocker_id": blocker_id,
        }
        live = self.live.get(session_id)
        if live is not None:
            live.emit("notification.show", payload, importance="essential")
        if any(c.session_id == session_id and not c.closed for c in self.clients):
            self.blockers.mark_delivered(blocker_id)
        return blocker_id

    def emit_goal(self, session: LiveSession) -> None:
        """Push the goal snapshot to the TUI goal bar (``session.control.update``)."""
        session.control["goal"] = self.goal_manager(session).snapshot() or ""
        session.control["revision"] += 1
        session.control["updated_at"] = time.time()
        session.emit("session.control.update", {"control": dict(session.control)})

    async def _confirm_plan(self, session: LiveSession, plan: str, risk: str) -> bool:
        """Auto mode + high-risk plan: ask once; approving does not leave auto mode."""
        self.usage.record("approval", session=session.session_id, detail="plan(high risk)")
        try:
            result = await self._ask_client(
                "approval",
                {
                    "request_id": next_request_id("approval"),
                    "command": f"Approve this {risk}-risk plan?",
                    "description": plan,
                    "choices": ["once", "deny"],
                    "labels": {"once": "Approve plan and run it", "deny": "Reject plan"},
                    "allow_permanent": False,
                    "allow_session": False,
                    "tool_name": "exit_plan",
                },
                session.session_id,
                # the plan is the whole task, and a goal's next turn is not gated again: going on would run the
                # high-risk work nobody approved
                pause_goal=True,
            )
        except (asyncio.CancelledError, RuntimeError):
            return False
        approved = str(result.get("choice", "deny")).lower() == "once"
        self.learning.record(
            "plan",
            session,
            subject="confirm",
            choice="approved" if approved else "rejected",
            detail={"has_verification": _has_verification(plan), "risk": risk, "edited": bool(result.get("edited"))},
        )
        return approved

    # ── commands ──────────────────────────────────────────────────────

    async def dispatch_command(self, name: str, arg: str, session_id: str | None) -> dict[str, Any]:
        """Run a slash command; returns a CommandDispatchResult-shaped dict."""
        sid = session_id or (self.session.session_id if self.session else None)
        result = await self.commands.dispatch(self, name, arg, sid)
        if result.get("type") == "exit":
            self._running = False
        return result

    # ── long-running command jobs (/ultraplan, /ultracode, /ultraresearch) ──

    def start_job(self, session: LiveSession, label: str, make_coro: Callable[[], Any]) -> None:
        """Run ``make_coro()`` as the session's turn: it shows as working, /stop interrupts it, and its returned
        text becomes the assistant message."""
        if self.halted:
            raise _InvalidParams("daemon is halted (/daemon pause); resume with /daemon resume")
        if session.turn_in_flight:
            raise _InvalidParams("a turn is already running in this session; /stop it or wait")

        async def runner() -> None:
            status, _ = await self._run_job(session, label, make_coro)
            # prompts typed while the job ran were queued: run them now, like _run_turn does after a turn
            if (queued := self._next_prompt(session, status)) is not None:
                await self._run_turn(session, queued)

        session.turn_task = asyncio.get_running_loop().create_task(runner())

    async def _run_job(
        self, session: LiveSession, label: str, make_coro: Callable[[], Any], *, user_text: str | None = None
    ) -> tuple[str, str]:
        """The body of a job, in whatever task owns the session's turn: ``start_job``'s task, or the turn that a wake
        word or the ultracode mode turned into a job (it holds the turn lock; this never takes it).

        ``user_text``: what the user typed when that differs from ``label`` (it is what the transcript keeps).
        Returns ``(status, text)``; /stop (a cancel of the owning task) ends the job as ``interrupted``."""
        _ctx_session.set(session)
        session.needs_input = False
        session.run_result = None  # an earlier turn's outcome must not survive into this job's events
        session.streaming = True
        session.turn_started_wall = time.time()
        self.active_list_changed()
        session.emit("message.start", {})
        session.emit("status.update", {"kind": "status", "text": label, "state": "working"})
        status, text = "done", ""
        try:
            text = await make_coro()
        except asyncio.CancelledError:
            status, text = "interrupted", f"{label} interrupted."
        except Exception as e:  # noqa: BLE001 - a failed job is reported, never crashes the gateway
            logger.exception("%s failed", label)
            status, text = "error", f"{label} failed: {e}"
            session.emit("error", {"message": text})
        finally:
            session.streaming = False
            self.active_list_changed()
            session.call_started = None
            self.subagents.interrupt_session(session.session_id)  # nothing may outlive the job
        self._finish_job(session, label if user_text is None else user_text, status, text)
        return status, text

    def _finish_job(self, session: LiveSession, user_text: str, status: str, text: str) -> None:
        """The closing events of a job (or of a reply that is not a job) and the exchange saved to the transcript."""
        # same mapping as _run_one_turn, set before the closing events carry session.state
        session.run_result = {"done": "completed", "interrupted": "completed"}.get(status, "failed")
        self.active_list_changed()
        session.emit("message.delta", {"text": text})
        session.stored.messages = [
            *session.stored.messages,
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": text},
        ]
        self.store.save(session.stored)
        session.emit(
            "message.complete", {"text": text, "usage": {}, "status": status, "error": None, "state": session.state}
        )
        session.emit("status.update", {"kind": "status", "text": "", "state": session.state})

    def _reply_turn(self, session: LiveSession, user_text: str, text: str) -> tuple[str, str]:
        """A turn that is only an answer, with no model call and no job (a bare wake word gets the usage line)."""
        session.emit("message.start", {})
        self._finish_job(session, user_text, "done", text)
        return "done", text

    # ── background sessions (/bg, Ctrl+B) ─────────────────────────────

    def _fresh_session_like(self, src: LiveSession, *, background: bool = False, cwd: str | None = None) -> LiveSession:
        """A new session with ``src``'s cwd (``cwd`` instead when given), model, permission mode, add-dirs and job
        containment (a guarded job's ``/bg`` or job session stays held to the job's clone, wherever its cwd is)."""
        if background and getattr(src, "no_subagents", False):
            raise _InvalidParams("this session may not start sub-agents or background sessions")
        stored = self.store.create(
            model=src.stored.model or self.config.default_model,
            provider=src.stored.provider or "",
            cwd=_norm_cwd(cwd) or src.stored.cwd or str(Path.cwd()),
        )
        stored.meta["mode"] = src.perms.mode.value
        stored.meta["add_dirs"] = list(src.perms.add_dirs)
        if src.perms.containment is not None:
            stored.meta["containment"] = src.perms.containment.to_dict()
        # effort and the ultracode mode are inherited and kept in the meta, so a resume of the new session has them
        if src.reasoning_effort:
            stored.meta["reasoning_effort"] = src.reasoning_effort
        if src.ultra_mode != "off":
            stored.meta["ultra_mode"] = src.ultra_mode
        for key in ("defaults", "context_windows", "autocompact"):
            if key in src.stored.meta:
                stored.meta[key] = copy.deepcopy(src.stored.meta[key])
        if background:
            stored.meta["background"] = True
            stored.meta["origin_session"] = src.session_id
        self.store.save(stored)
        live = LiveSession(stored.session_id, stored, self)
        live.reasoning_effort = src.reasoning_effort
        self.live[live.session_id] = live
        self.active_list_changed()
        return live

    def start_background(
        self, origin: LiveSession, prompt: str, cwd: str | None = None, *, no_subagents: bool = False
    ) -> LiveSession:
        """``/bg <prompt>``: run ``prompt`` in a new background session; notify ``origin`` when it ends.

        ``cwd``: the client's workspace (a TUI attached to a daemon); without it the session inherits ``origin``'s.
        ``no_subagents``: the new session (not ``origin``) may not start agents, see ``LiveSession.no_subagents``."""
        if self.halted:
            raise _InvalidParams("daemon is halted (/daemon pause); resume with /daemon resume")
        if self.background_paused:
            raise _InvalidParams("background work is paused (restart-storm safe mode); resume with /daemon resume")
        live = self._fresh_session_like(origin, background=True, cwd=cwd)
        live.stored.title = live.stored.title or " ".join(prompt.split())[:60]
        if no_subagents:
            live.stored.meta["no_subagents"] = True
        self.store.save(live.stored)
        # typed by the user: a wake word in it runs that mode here (the ultracode mode skips background sessions)
        live.turn_task = asyncio.get_running_loop().create_task(self._run_turn(live, TypedPrompt(prompt)))
        self._watch_background(live, origin.session_id)
        return live

    def create_job_session(
        self,
        origin: LiveSession,
        *,
        prompt: str,
        cwd: str | None = None,
        model: str = "",
        no_subagents: bool = False,
    ) -> LiveSession:
        """``/jobs create``: the session a background job ticks in. No turn starts; the job manager sends the prompts.

        It inherits ``origin``'s settings like ``/bg`` does, with ``cwd`` and ``model`` when given, and is marked
        ``origin=job`` so the agents view can tell it from an ordinary background session. ``no_subagents``: as in
        ``start_background`` (`k3code task`)."""
        live = self._fresh_session_like(origin, background=True, cwd=cwd)
        live.stored.meta["origin"] = "job"
        if no_subagents:
            live.stored.meta["no_subagents"] = True
        if model:
            live.stored.model = model
        live.stored.title = " ".join(prompt.split())[:60]
        self.store.save(live.stored)
        return live

    def fresh_for_client(self, src: LiveSession, client: Client | None) -> LiveSession:
        """A new foreground session like ``src`` with ``client`` attached to it (``src`` is left to the caller)."""
        fresh = self._fresh_session_like(src)
        if client is not None:
            self.attach(client, fresh)
        return fresh

    async def release_for_handoff(self, live: LiveSession, client: Client | None) -> LiveSession:
        """``/jobs bg`` in a process that is not the daemon: persist ``live``, drop it from this process and give
        ``client`` a fresh session, so the session is writable from the daemon only. Raises ``_InvalidParams`` while a
        turn, an open question or a loop/automation still ties the session to this process (nothing is changed)."""
        sid = live.session_id
        if live.turn_in_flight or live.needs_input or self.has_open_request(sid):
            raise _InvalidParams("a turn is still running in this session: wait for it or /stop it, then /jobs bg")
        if self.automation is not None and self.automation.bound_to(sid):
            raise _InvalidParams("a loop or automation is bound to this session: stop it first, then /jobs bg")
        await self._save_stored(live.stored, session=live)
        fresh = self.fresh_for_client(live, client)
        self.live.pop(sid, None)
        self.active_list_changed()
        self.learning.settle_turns(sid)
        await tool_jobs.reap(sid)  # background bash jobs belong to this process
        if live.reliability is not None:
            await live.reliability.stop()
        return fresh

    def reclaim_after_handoff(self, sid: str, client: Client | None) -> LiveSession:
        """The daemon did not take the session: make it live here again and put ``client`` back on it."""
        live = self.live_for(self.store.get(sid))
        if client is not None:
            self.attach(client, live)
        return live

    def background_current(self, session: LiveSession, client: Client | None) -> LiveSession:
        """Ctrl+B: the running turn keeps going as a background session; the client gets a fresh foreground one."""
        session.background = True
        session.stored.meta["background"] = True
        session.stored.meta["origin_session"] = session.session_id
        if session.loop is not None:
            session.loop.background = True  # bash is sandboxed from now on
        self.store.save(session.stored)
        fresh = self._fresh_session_like(session)
        if client is not None:
            self.attach(client, fresh)
        session.emit("session.info", session.live_info())
        if session.turn_task is not None:
            self._watch_background(session, fresh.session_id)
        return fresh

    def _watch_background(self, live: LiveSession, notify_sid: str) -> None:
        """Tell ``notify_sid``'s clients when the background session finishes or needs input."""
        task = live.turn_task
        if task is None:
            return

        def done(t: asyncio.Task[Any]) -> None:
            title = live.stored.title or live.session_id[:8]
            if t.cancelled():
                text, level = f"Background session '{title}' was stopped.", "warning"
            elif live.needs_input:
                text, level = f"Background session '{title}' needs your input.", "warning"
            elif t.exception() is not None:
                text, level = f"Background session '{title}' failed: {t.exception()}", "error"
            elif (ended := _turn_status(t.result())) == "interrupted":  # a job catches the /stop and returns
                text, level = f"Background session '{title}' was stopped.", "warning"
            elif ended == "error":
                text, level = f"Background session '{title}' failed: {str(t.result()[1])[:160]}", "error"
            else:
                last = next((m.get("content") for m in reversed(live.messages) if m.get("role") == "assistant"), "")
                text, level = f"Background session '{title}' finished. {str(last or '')[:160]}".strip(), "info"
            target = self.live.get(notify_sid)
            payload = {
                "text": text,
                "level": level,
                "kind": "background",
                "key": f"bg-{live.session_id}",
                "session_id": live.session_id,
            }
            if target is not None:
                target.emit("notification.show", payload, importance="essential")
            else:
                self.emit("notification.show", payload, importance="essential")
            self.emit(
                "session.background_done",
                {"session_id": live.session_id, "state": live.state, "origin_session": notify_sid},
                importance="essential",
            )

        task.add_done_callback(done)

    async def interrupt_turn(self, session_id: str | None = None) -> bool:
        """Interrupt the running turn, or the precheck that decides on one (session.interrupt, /stop)."""
        session = self._session_for(session_id)
        if session is None:
            return False
        session.timed_out = False  # the user's stop wins over a cycle timeout whose turn is still ending
        in_turn = session.turn_task is not None and not session.turn_task.done()
        if not in_turn and session.precheck_task is None:
            return False
        session.pending_prompts.clear()  # /stop means stop: what was queued behind the turn does not run either
        session.steer_queue.clear()
        session.user_stopped = True  # the turn's outcome: stopped by the user (issue #140)
        session.stop_precheck()
        if not in_turn:
            return True
        self.learning.record("interrupt", session, subject=_running_tool(session), choice="stop")
        self._cancel_turn(session, session.turn_task)
        return True

    def time_out_turn(self, session: LiveSession) -> None:
        """End the running turn of a job tick at its cycle timeout. Not a stop: the session, its goal, its queued
        prompts and its job go on. A turn that something else is ending already keeps that ending."""
        task = session.turn_task
        if task is None or task.done() or task.cancelling():
            return
        session.timed_out = True
        self._cancel_turn(session, task)

    def _cancel_turn(self, session: LiveSession, task: asyncio.Task[Any]) -> None:
        if session.loop is not None:
            session.loop.interrupt()
        self.subagents.interrupt_session(session.session_id)
        if session.reliability is not None:
            session.reliability.cancel()  # abort a paused/parked wait too
        task.cancel()

    async def hold_session(self, session: LiveSession) -> bool:
        """The agent view's ``x``: end the running turn and keep the session stopped.

        An interrupt alone does not end a session that something keeps feeding: a keeper outside the daemon (``k3task``)
        sends the next prompt as soon as the session is idle, a job its next tick. The hold is stored, so it outlives a
        daemon restart; the job that owns the session is stopped. The session, its files and its worktree stay, and a
        prompt the user types still runs. Returns whether a turn was running."""
        session.stored.meta["held"] = True
        session.stored.meta.pop("task_paused", None)  # stopped, not paused
        session.stored.meta.pop("task_resume", None)
        session.pausing = False
        self.store.save(session.stored)
        if self.automation is not None:
            jobs = self.automation.agent_jobs
            for job in jobs.db.rows("agent_jobs", "session_id=?", (session.session_id,)):
                jobs.stop(job["id"])
        interrupted = await self.interrupt_turn(session.session_id)
        session.pending_prompts.clear()  # between two turns the interrupt drops nothing: what was queued never runs
        session.steer_queue.clear()
        # also with a turn running: one interrupted while the goal's judge is asked does not block the goal itself
        self._block_goal_for(session, "interrupted")
        session.user_stopped = True  # also between two turns, when there was nothing to interrupt
        await tool_jobs.reap(session.session_id)  # the commands it left running in the background
        self.active_list_changed()
        return interrupted

    def pause_task(self, session: LiveSession) -> bool:
        """Pause a task: its turn ends after the step in progress (the model's reply and its tool calls), and its
        keeper's prompts and its goal wait. The keeper is k3task, outside the daemon, or the `k3code task` job that owns
        the session: the job is paused too. Stored at once, so a daemon that restarts mid-step finds it paused. A prompt
        the user types still runs. Returns whether a turn is still finishing its step."""
        job = self.task_job(session)
        if job is None and not session.no_subagents:
            raise ValueError("only a task session can be paused")
        if session.stored.meta.get("held"):
            raise ValueError("this task is stopped")
        if job is not None:
            if job["state"] not in ("active", "paused"):
                raise ValueError(f"this task is {job['state']}")
            self.automation.agent_jobs.pause(job["id"], finish_tick=True)
        session.stored.meta["task_paused"] = True
        session.pausing = session.turn_in_flight
        # an unpause that has not run yet is taken back
        session.pending_prompts[:] = [p for p in session.pending_prompts if p is not TASK_RESUME_PROMPT]
        self.store.save(session.stored)
        self.active_list_changed()
        return session.pausing

    def unpause_task(self, session: LiveSession) -> None:
        """Continue a paused task in its transcript. The daemon starts the turn itself: a ``k3task --once`` has no
        keeper to send one. A task that a job ticks gets it as that job's next tick, so nothing runs beside the job."""
        if not session.task_paused:
            raise ValueError("this session is not a paused task")
        # a turn that has not reached its next step yet just goes on
        resume = not session.pausing or session.pause_ended
        if (job := self.task_job(session)) is not None:
            self._unpause_job(session, job, resume)
        elif resume and (why := _queue_automated_turn(self, session, TASK_RESUME_PROMPT)) is not None:
            raise ValueError(why)
        session.pausing = False
        session.stored.meta.pop("task_paused", None)
        self.store.save(session.stored)
        self.active_list_changed()

    def _unpause_job(self, session: LiveSession, job: dict[str, Any], resume: bool) -> None:
        """``unpause_task`` for a session that a job ticks in. ``resume``: no turn goes on by itself, so the next tick
        continues the transcript (``take_task_resume``)."""
        jobs = self.automation.agent_jobs
        if jobs.kill_path(job["id"]).exists():
            raise ValueError(f"the task's KILL file is still there ({jobs.kill_path(job['id'])}): remove it first")
        mgr = self.goal_manager(session)
        if mgr.plan_refused:  # a tick is held while the plan is refused: the resumed goal is gated again
            resume = True
            mgr.resume()
            self.emit_goal(session)
        self._renew_task_goal(session, again=False)
        # an empty transcript has nothing to continue: the next tick sends the task itself
        if resume and session.stored.messages:
            session.stored.meta["task_resume"] = True
            self.store.save_meta(session.session_id, session.stored.meta)  # before the job may tick
        jobs.resume(job["id"])

    def _renew_task_goal(self, session: LiveSession, again: bool) -> None:
        """The user continues an until-done task: its goal goes on too, or the next tick would only pause the job.
        A cleared goal is set to the task anew; a done one only with ``again``, a new run of the task."""
        if (job := self.goal_task(session)) is None:
            return
        mgr = self.goal_manager(session)
        state = mgr.state
        if state is None or state.status == "cleared" or (again and state.status == "done"):
            mgr.set(job["task"])
        elif state.status == "paused":
            mgr.resume()  # a refused plan is asked for again
        else:
            return
        self.emit_goal(session)

    def take_task_resume(self, session: LiveSession) -> str | None:
        """The prompt of the first tick after an unpause; None for every other tick."""
        if not session.stored.meta.pop("task_resume", None):
            return None
        self.store.save_meta(session.session_id, session.stored.meta)
        return TASK_RESUME_PROMPT

    def goal_task(self, session: LiveSession) -> dict[str, Any] | None:
        """The `k3code task --until-done` job that ticks in ``session``; None for any other session."""
        job = self.task_job(session)
        return job if job is not None and is_until_done(job) else None

    def goal_outcome(self, session: LiveSession) -> dict[str, Any]:
        """What an until-done task's goal means for its job (``RunResult.extra``): ``goal_done``, ``goal_waits`` with
        the reason only the user can settle, or nothing while the next tick goes on with it."""
        if (job := self.goal_task(session)) is None:
            return {}
        mgr = self.goal_manager(session)
        state = mgr.state
        if state is None or state.status == "cleared":
            return {"goal_waits": "the goal was cleared"}
        if state.status == "done":
            if job["state"] == "active":  # else the job is over already and this goal is the user's own
                mgr.note_task_ended()
            return {"goal_done": True}
        if state.status == "paused" and state.paused_reason not in RETRY_PAUSES:
            return {"goal_waits": state.paused_reason or "paused"}
        return {}

    def retry_task_goal(self, session: LiveSession) -> None:
        """A tick goes on with a goal that a failed turn or a halt paused; its turn budget is not reset."""
        mgr = self.goal_manager(session)
        state = mgr.state
        if self.goal_task(session) is None or state is None or state.status != "paused":
            return
        if state.paused_reason in RETRY_PAUSES:
            mgr.resume(reset_budget=False)
            self.emit_goal(session)

    def goal_tick_prompt(self, session: LiveSession) -> str | None:
        """The goal's own prompt for a tick; None while the job's full task prompt has not had its judged turn."""
        job, mgr = self.goal_task(session), self.goal_manager(session)
        if job is None or (state := mgr.state) is None:
            return None
        return mgr.kick_prompt() if state.turns_used > 0 or state.goal != job["task"].strip() else None

    def _tick_must_end(self, session: LiveSession) -> bool:
        """The goal loop is one tick of its task's job, which looks at its budget and its KILL file only between ticks.
        A turn beside the ticks (the user's own prompt) leaves an until-done task's goal to the next one: what the
        goal spends outside a tick reaches no budget."""
        if session.timed_out:  # something in the turn swallowed the cancellation
            return True
        if not session.tick_started:
            job, state = self.goal_task(session), self.goal_manager(session).state
            return job is not None and job["state"] == "active" and state is not None and not state.implicit
        if (job := self.task_job(session)) is None:
            return False
        jobs = self.automation.agent_jobs
        spent = _turn_usage(self, session.session_id, session.tick_started)
        return jobs.kill_path(job["id"]).exists() or jobs.budget_reached(job, spent) is not None

    def task_removed(self, session: LiveSession) -> None:
        """The user deleted the task's job, and its budget with it: its goal waits, or the watchdog would drive it."""
        mgr = self.goal_manager(session)
        if self.task_job(session) is not None or (state := mgr.state) is None:
            return
        if state.status == "active" or state.paused_reason in RETRY_PAUSES:  # the boot resumes "daemon restart"
            mgr.pause("task removed")
            self.emit_goal(session)

    def release_task(self, session: LiveSession) -> None:
        """The user started a stopped task again: the stop of ``hold_session`` is over, so it can be paused."""
        session.stored.meta.pop("held", None)
        session.stored.meta.pop("task_paused", None)
        session.user_stopped = False
        self._renew_task_goal(session, again=True)
        self.store.save_meta(session.session_id, session.stored.meta)
        self.active_list_changed()

    def load_paused_tasks(self) -> None:
        """Boot: paused tasks are live again, so the agent view lists them. Nothing is started."""
        for stored in self.store.paused_tasks():
            self.live_for(stored)
        if self.automation is None:
            return
        for job in self.automation.agent_jobs.list("paused"):  # also one its budget paused: no meta says so
            if job["task"] and (stored := self.store.get(job["session_id"])) is not None:
                self.live_for(stored)

    def _session_for(self, session_id: str | None) -> LiveSession | None:
        if session_id:
            return self.live.get(session_id)
        return self.session

    # ── logging ───────────────────────────────────────────────────────

    def log(self, message: str) -> None:
        logger.info(message)


#: Goal pauses that an until-done task's next tick retries by itself; every other one waits for the user.
RETRY_PAUSES = ("turn failed", "provider unavailable", "daemon restart", "halted")

#: What ``unpause_task`` sends: the transcript holds the task and every finished step.
TASK_RESUME_PROMPT = HarnessPrompt(
    "<system-reminder>\nThe user paused this task and resumed it now. Continue where you left off.\n</system-reminder>"
)


def _take_all(queue: list[str]) -> list[str]:
    """Empty ``queue`` in place and return what it held."""
    taken = queue[:]
    queue.clear()
    return taken


def _running_tool(session: Any) -> str:
    """Name of the tool the loop was in the middle of (last assistant tool call), else ``turn``."""
    for m in reversed(getattr(getattr(session, "loop", None), "turn_messages", None) or []):
        calls = getattr(m, "tool_calls", None)
        if getattr(m, "role", "") == "assistant" and calls:
            return str(calls[-1].name)
    return "turn"


def _has_verification(plan: str) -> bool:
    import re as _re

    m = _re.search(r"^\s*#{1,4}\s*Verification\s*\n(.*?)(?=^\s*#{1,4}\s|\Z)", plan or "", _re.S | _re.M | _re.I)
    return bool(m and m.group(1).strip())


class ApprovalTimeout(RuntimeError):
    """A server→client request (approval, plan, clarify) went unanswered past ``approval_timeout_s``."""


class _InvalidParams(Exception):
    """Raised by handlers for schema-invalid params (JSON-RPC -32602)."""


def _resolve_model_specs(config: Any, key: str) -> list[str | list[str]]:
    """Per-provider model specs for ``key`` (same fallback logic as the CLI)."""
    resolved: list[str | list[str]] = []
    for p in config.providers:
        spec = p.models.get(key)
        if spec is None:
            spec = p.models.get("default")
        if spec is None:
            spec = next(iter(p.models.values()), "")
        resolved.append(spec)
    return resolved


def _run_level_stop(reason: str) -> bool:
    """A loop-guard stop for refusals, wandering or the output cap (``loop_guard:<kind>``): a stronger tier would hit
    the same wall (and a refused read would go on to a cloud model), so the turn ends as needs_input, no climb."""
    kind = reason.split(":", 1)[1] if reason.startswith("loop_guard:") else ""
    return kind in RUN_STOP_KINDS


def _serialize_messages(messages: list[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in messages:
        entry: dict[str, Any] = {"role": m.role, "content": m.content}
        if m.tool_call_id:
            entry["tool_call_id"] = m.tool_call_id
        if m.name:
            entry["name"] = m.name
        if m.tool_calls:
            entry["tool_calls"] = [_stored_tool_call(tc) for tc in m.tool_calls]
        if m.meta:
            entry["meta"] = dict(m.meta)
        out.append(entry)
    return out


def _stored_tool_call(tc: ToolCall) -> dict[str, Any]:
    """A tool call as stored. ``raw_arguments`` (the model's own argument text) is kept: a turn rebuilt from storage
    must re-send the same bytes as the turn that made the call, or the provider's prompt cache misses from there."""
    stored: dict[str, Any] = {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
    if tc.raw_arguments is not None:
        stored["raw_arguments"] = tc.raw_arguments
    return stored


def _listed_rules(rules: list[Rule], scope: str) -> list[str]:
    """``allow bash touch * [project]``: rules as /permissions lists them, for the approval prompt."""
    return [f"{r.action} {r.tool} {r.pattern} [{scope}]" for r in rules]


def _always_scope(value: Any) -> str:
    """The config an "always" reply stores its rule in: ``user`` or ``project`` (the default, also for a client that
    predates ``scope``); anything else is treated as ``project``, logged without the value."""
    if value is None or value in ("project", "user"):
        return value or "project"
    logger.warning("approval reply has an unknown scope; storing the rule in the project config")
    return "project"


def _record_ask(
    session: LiveSession,
    tool: str,
    arguments: dict[str, Any],
    decision: Any,
    pattern: str,
    rules: dict[str, list[str]],
) -> AskRecord:
    """A pending ask in ``session.asks``; command, pattern and rules are scrubbed too (a `curl -H "Authorization: …"`
    pattern keeps its token), the ring redacts the arguments."""
    return session.asks.add(
        tool,
        arguments,
        command=scrub_text(_command_for_tool(tool, arguments)),
        pattern=scrub_text(pattern),
        rules={scope: [scrub_text(r) for r in listed] for scope, listed in rules.items()},
        decision_message=scrub_text(getattr(decision, "message", None) or ""),
    )


def _record_denial(session: LiveSession, tool: str, arguments: dict[str, Any], decision: Any) -> None:
    """A call refused without a prompt, in ``session.asks`` as denied; the reason says why: ``hardline``, a deny
    ``rule``, or ``unattended`` (an ask nobody is there to answer)."""
    reason = "hardline" if decision.hardline else "rule" if decision.action == "deny" else "unattended"
    rid = _record_ask(session, tool, arguments, decision, ", ".join(decision.patterns), {}).rid
    _resolve_ask(session, rid, "deny", reason)


def _resolve_ask(session: LiveSession, rid: str, choice: str, reason: str | None) -> None:
    """Answer ask ``rid``; one already dropped off the ring (concurrent sub-agent asks) is not an error."""
    with contextlib.suppress(KeyError):
        session.asks.resolve(rid, status="denied" if choice == "deny" else "allowed", choice=choice, reason=reason)  # type: ignore[arg-type]


async def _change_preview(tool_name: str, arguments: dict[str, Any], cwd: Path) -> str | None:
    """The approval prompt's diff for a write/edit (see tools.preview), read off the event loop; None for other tools
    and whenever it cannot be made: a preview must never stand in the way of the prompt itself."""
    if tool_name not in ("write", "edit"):
        return None
    from k3code.tools.preview import change_preview

    try:
        return await asyncio.to_thread(change_preview, tool_name, arguments, cwd)
    except Exception:  # noqa: BLE001
        logger.warning("approval preview failed for %s", tool_name, exc_info=True)
        return None


def _command_for_tool(tool_name: str, arguments: dict[str, Any]) -> str:
    """Human-readable command line shown in the approval prompt."""
    if tool_name in ("bash", sudo_run.NAME):
        return str(arguments.get("command", ""))
    if tool_name in ("write", "edit"):
        return f"{tool_name} {arguments.get('path', '')}"
    if tool_name == "read":
        return f"read {arguments.get('path', '')}"
    return f"{tool_name} {json.dumps(arguments, ensure_ascii=False)[:120]}"


def _file_keys(base: Path) -> set[str]:
    """Top-level keys of the user and project config files (none when a file is absent or unreadable)."""
    keys: set[str] = set()
    for path in (_user_cfg(), _proj_cfg(base)):
        try:
            keys |= set(confio.read_yaml(path))
        except confio.ConfigError:
            continue
    return keys


def _context_fields(used: int, window: int) -> dict[str, int]:
    """``context_used`` / ``context_max`` / ``context_percent`` (percent capped at 100; ``context_used`` is not);
    empty when either is unknown, so clients hide the segment."""
    if used <= 0 or window <= 0:
        return {}
    return {"context_used": used, "context_max": window, "context_percent": min(100, round(100 * used / window))}


def _usage_payload(usage: Usage, context_max: int = 0) -> dict[str, Any]:
    """The ``usage`` of ``session.usage`` and ``message.complete``. The cache counts are part of prompt_tokens.

    ``usage`` is one model request's (the last of the turn for ``message.complete``), so its prompt_tokens is the
    current context size. ``cache_hit_pct`` is present only when the provider reported cache reads; the context keys
    only with ``context_max`` and a reported prompt (clients hide a segment whose key is missing)."""
    extra: dict[str, int] = {}
    if usage.cache_read_tokens > 0 and usage.prompt_tokens > 0:
        extra["cache_hit_pct"] = round(100 * usage.cache_read_tokens / usage.prompt_tokens)
    extra.update(_context_fields(usage.prompt_tokens, context_max))
    return {
        **extra,
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.prompt_tokens + usage.completion_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
        "cache_write_tokens": usage.cache_creation_tokens,
    }


# ── M1-core method handlers ──────────────────────────────────────────────


def _norm_cwd(cwd: str | None) -> str | None:
    """One spelling per directory (symlinks resolved, no trailing slash), so clients can compare cwds for equality."""
    return os.path.realpath(cwd) if cwd else None


_MAX_PASTE_SPANS = 10_000


def _paste_spans(params: dict[str, Any], text: Any) -> tuple[tuple[int, int], ...]:
    """``paste_spans`` of prompt.submit / session.steer: ``[start, end]`` code-point offsets of pasted text in ``text``.

    Optional (absent or null: nothing pasted); anything malformed is refused rather than guessed at."""
    raw = params.get("paste_spans")
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > _MAX_PASTE_SPANS:
        raise _InvalidParams(f"paste_spans must be a list of at most {_MAX_PASTE_SPANS} [start, end] pairs")
    size = len(str(text))
    spans: list[tuple[int, int]] = []
    for span in raw:
        ok = isinstance(span, list) and len(span) == 2
        ok = ok and all(isinstance(n, int) and not isinstance(n, bool) for n in span)
        if not ok or not 0 <= span[0] <= span[1] <= size:
            raise _InvalidParams(f"paste_spans: bad span {span!r} (want [start, end], 0 <= start <= end <= {size})")
        spans.append((span[0], span[1]))
    return tuple(spans)


def _require(params: dict[str, Any], key: str) -> Any:
    value = params.get(key)
    if value is None or value == "":
        raise _InvalidParams(f"missing required param: {key}")
    return value


async def _session_create(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    ultra = params.get("ultra_mode")
    if ultra is not None and ultra not in tune_cmd.ULTRA_MODES:
        raise _InvalidParams(f"unknown ultra_mode: {ultra} (one of {', '.join(tune_cmd.ULTRA_MODES)})")
    stored = server.store.create(
        model=params.get("model") or server.config.default_model,
        provider=params.get("provider") or "",
        cwd=_norm_cwd(params.get("cwd")) or str(Path.cwd()),
    )
    if params.get("background"):
        stored.meta["background"] = True
    if ultra == "ultracode":  # kept in the meta, so a resume and a /fork of this session have it
        stored.meta["ultra_mode"] = ultra
    if params.get("effort"):  # kept as well: a reload dropped it
        stored.meta["reasoning_effort"] = params["effort"]
    if stored.meta:
        await server._save_stored(stored)
    live = LiveSession(stored.session_id, stored, server)
    server.session = live
    if server.learning.enabled and not params.get("background"):
        server.learning.spawn(server.learning.prepare_project(live))
    return {"session_id": stored.session_id, "info": live.live_info()}


#: Most stored sessions ``session.list {cwd}`` considers looking for that project's (the newest non-empty,
#: non-automation ones; older history of a project buried under this many newer sessions elsewhere is not listed).
#: Old rows can spell the cwd with a symlink or trailing slash, so the match is made in Python, not with
#: ``WHERE cwd = ?``; only ids and cwds are scanned, full rows are loaded for the matches alone.
_SESSION_LIST_SCAN_CAP = 2000


def _project_session_ids(server: GatewayServer, cwd: str, *, archived: bool = False) -> list[str]:
    """Ids of the newest non-empty, non-automation sessions whose normalised cwd is ``cwd`` (already normalised), newest
    first, out of the newest ``_SESSION_LIST_SCAN_CAP``; archived ones only with ``archived``, else none of them."""
    spelled: dict[str, str | None] = {}  # one realpath per distinct stored spelling
    ids: list[str] = []
    for sid, stored_cwd in server.store.worked_in(limit=_SESSION_LIST_SCAN_CAP, archived=archived):
        if stored_cwd not in spelled:
            spelled[stored_cwd] = _norm_cwd(stored_cwd)
        if spelled[stored_cwd] == cwd:
            ids.append(sid)
    return ids


def _project_sessions(
    server: GatewayServer, cwd: str, limit: int, *, archived: bool = False, offset: int = 0
) -> list[SessionSummary]:
    """The ``limit`` sessions of :func:`_project_session_ids` after the first ``offset``."""
    return server.store.summaries(_project_session_ids(server, cwd, archived=archived)[offset : offset + limit])


def _bool_param(params: dict[str, Any], key: str) -> bool:
    """A boolean parameter, absent or null meaning false. ``"false"`` is false, not a non-empty string."""
    value = params.get(key)
    if value is None:
        return False
    if isinstance(value, bool):  # before int: bool is an int subclass
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    raise _InvalidParams(f"{key} must be true or false")


async def _session_list(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``cwd`` (optional) narrows the list to that project's earlier sessions: same normalised cwd, at least one
    message, no automation runs, ``limit`` applied after the filter. Without it: the newest ``limit`` of all.
    ``offset`` skips that many rows first (page with the number of rows already fetched); ``total`` counts every
    matching row, out of the newest ``_SESSION_LIST_SCAN_CAP`` when ``cwd`` is given.
    Archived sessions are left out, unless ``archived`` is true: then only they are listed."""
    try:
        limit = int(params.get("limit") or 50)
        offset = max(0, int(params.get("offset") or 0))
    except (TypeError, ValueError) as e:
        raise _InvalidParams("limit and offset must be whole numbers") from e
    cwd = _norm_cwd(params.get("cwd"))
    archived = _bool_param(params, "archived")
    if cwd:
        ids = _project_session_ids(server, cwd, archived=archived)
        total = len(ids)
        sessions = server.store.summaries(ids[offset : offset + max(1, limit)])
    else:
        total = server.store.count(archived=archived)
        sessions = server.store.list(limit=limit, offset=offset, archived=archived)
    rows = []
    for s in sessions:
        preview = s.preview
        live = server.live.get(s.session_id)
        state = live.state if live is not None else ("completed" if s.message_count else "new")
        rows.append(
            {
                "id": s.session_id,
                "title": s.title or preview or "Session",
                "preview": preview,
                "started_at": s.created_at,
                "updated_at": s.updated_at,
                "archived_at": s.archived_at,
                "message_count": s.message_count,
                "status": state,
                "state": state,
                "cwd": _norm_cwd(s.cwd),
                # the agents view files a stored job session under Jobs while its job exists
                **server._job_fields_of(s.session_id),
            }
        )
    return {"sessions": rows, "total": total, "offset": offset}


#: Most rows one ``session.archive_suggestions`` reply carries (``total`` counts them all).
_ARCHIVE_SUGGESTIONS_MAX = 20


def _session_ids(params: dict[str, Any]) -> list[str]:
    raw = params.get("session_ids")
    if not isinstance(raw, list) or not all(isinstance(sid, str) for sid in raw):
        raise _InvalidParams("session_ids must be a list of session ids")
    return list(dict.fromkeys(raw))


async def _session_archive(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """Archive stored sessions (``archived`` false: restore them). A live session is skipped either way: it is in
    use (attaching to it already took it out of the archive). Neither direction touches ``updated_at``;
    ``archived`` counts the rows that changed."""
    ids = _session_ids(params)
    archive = params.get("archived", True)
    if not isinstance(archive, bool):
        raise _InvalidParams("archived must be true or false")
    known = server.store.existing(ids)
    skipped: list[dict[str, str]] = []
    todo: list[str] = []
    for sid in ids:
        if sid not in known:
            skipped.append({"id": sid, "reason": "unknown"})
        elif sid in server.live:
            skipped.append({"id": sid, "reason": "live"})
        else:
            todo.append(sid)
    changed = server.store.set_archived(todo, time.time() if archive else None)
    return {"archived": changed, "skipped": skipped}


async def _session_archive_decline(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """Mark sessions "keep, stop asking": ``session.archive_suggestions`` leaves each out until it is saved again."""
    return {"declined": server.store.decline_archive(_session_ids(params), time.time())}


async def _session_archive_suggestions(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """The project's worked-in sessions untouched for ``retention.session_archive_days`` (oldest first, at most
    ``_ARCHIVE_SUGGESTIONS_MAX``; ``total`` is the full count). Never one the sweep would keep: live, current, a
    client's, or one a loop or automation points at; without the automation engine that cannot be told, so none."""
    cwd = _norm_cwd(str(_require(params, "cwd")))
    days = session_archive_days(server.config)
    keep = server._sweep_keep()
    if days == 0 or keep is None:
        return {"days": days, "total": 0, "items": []}
    now = time.time()
    spelled: dict[str, str | None] = {}  # one realpath per distinct stored spelling, as in _project_sessions
    ids: list[str] = []
    for sid, stored_cwd in server.store.idle_candidates(now - days * 86400):
        if stored_cwd not in spelled:
            spelled[stored_cwd] = _norm_cwd(stored_cwd)
        if spelled[stored_cwd] == cwd and not keep(sid):
            ids.append(sid)
    items = [
        {
            "id": s.session_id,
            "title": s.title or s.preview or "Session",
            "preview": s.preview,
            "idle_days": int((now - s.updated_at) // 86400),
            "message_count": s.message_count,
        }
        for s in server.store.summaries(ids[:_ARCHIVE_SUGGESTIONS_MAX])
    ]
    return {"days": days, "total": len(ids), "items": items}


async def _session_active_list(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``cwd`` (optional) scopes the rows to that project; the client's later pushed snapshots keep that scope."""
    raw_cwd = params.get("cwd")
    if raw_cwd is not None and not isinstance(raw_cwd, str):
        raise _InvalidParams("cwd must be a string")
    cwd = _norm_cwd(raw_cwd)
    client = _ctx_client.get()
    if client is not None and cwd:
        client.cwd = cwd
    current = server.session
    out: dict[str, Any] = {"sessions": server._active_rows(current.session_id if current else None, cwd)}
    automation = server.automation_counts()
    if automation is not None:
        out["automation"] = automation
    return out


def transcript_rows(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stored (OpenAI-shaped) messages -> the ``{role, text, name, context}`` rows the TUI renders on resume.

    System prompts, assistant tool-call stubs and the harness's own user messages (marked in ``meta``: a nudge, a
    goal's continuation; never shown live either) are dropped; a tool result becomes a ``tool`` row named after the
    call that produced it.
    """
    names: dict[str, tuple[str, str]] = {}
    rows: list[dict[str, Any]] = []
    for m in messages:
        role = m.get("role")
        if role == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                names[str(tc.get("id"))] = (
                    str(tc.get("name") or fn.get("name") or "tool"),
                    str(tc.get("arguments") or fn.get("arguments") or "")[:80],
                )
        content = m.get("content")
        if isinstance(content, list):
            content = "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
        if role == "tool":
            name, ctx = names.get(str(m.get("tool_call_id")), (str(m.get("name") or "tool"), ""))
            rows.append({"role": "tool", "name": name, "context": ctx})
        elif is_harness_text(m):
            continue
        elif role in ("user", "assistant") and isinstance(content, str) and content.strip():
            rows.append({"role": role, "text": content})
    return rows


async def _session_resume(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    sid = _require(params, "session_id")
    stored = server.store.get(str(sid))
    if stored is None:
        raise _InvalidParams(f"unknown session: {sid}")
    # in use again: out of the archive, and not proposed again until saved
    server.store.set_archived([stored.session_id], None)
    live = server.live_for(stored)  # a background session keeps its running state
    server.live[live.session_id] = live
    server.attach(_ctx_client.get() or server._stdio_client, live, replay_delay=0.15)
    server.emit("session.resume_progress", {"phase": "done", "status": "done", "message_count": len(stored.messages)})
    return {
        "session_id": stored.session_id,
        "message_count": len(live.stored.messages),
        "messages": transcript_rows(live.stored.messages),
        "info": live.live_info(),
        # like session.activate: attaching to (or reconnecting into) a session mid-turn must show it busy, or the
        # composer looks idle and the next prompt is typed into a running turn
        "running": live.streaming,
        "status": live.state,
    }


async def _session_activate(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    sid = _require(params, "session_id")
    stored = server.store.get(str(sid))
    if stored is None:
        raise _InvalidParams(f"unknown session: {sid}")
    server.store.set_archived([stored.session_id], None)  # as session.resume
    live = server.live_for(stored)
    server.live[live.session_id] = live
    server.attach(_ctx_client.get() or server._stdio_client, live, replay_delay=0.15)
    return {
        "session_id": stored.session_id,
        "info": live.live_info(),
        "status": live.state,
        "running": live.streaming,
        "messages": transcript_rows(live.stored.messages),
    }


async def _session_close(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """The TUI closes the session it just left (``/resume``, new session). An idle foreground session is dropped from
    the live registry (its stored copy stays resumable); one that is running, backgrounded or waiting for an
    answer keeps going, so it stays in the agent strip.

    ``disposable_only`` (sent after the caller attached elsewhere) closes only an empty, idle session no loop or
    automation is bound to (its stored row stays); anything else is left alone with ``{closed: false, reason}``, not
    an error. A caller still on the session counts as using it either way."""
    return await server.close_live(
        str(params.get("session_id") or ""), disposable_only=bool(params.get("disposable_only"))
    )


async def _session_delete(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    sid = _require(params, "session_id")
    deleted = server.store.delete(str(sid))
    live = server.live.pop(str(sid), None)
    if live is not None:
        live.stop_precheck()
    server.learning.settle_turns(str(sid))
    await tool_jobs.reap(str(sid))  # background bash jobs end with their session
    if live is not None:
        if live.turn_task is not None and not live.turn_task.done():
            live.turn_task.cancel()
        if live.reliability is not None:
            await live.reliability.stop()  # closes the journal file before it goes
    server.remove_session_files(str(sid))
    for client in server.clients:
        if client.session_id == sid:
            client.session_id = None
    return {"deleted": deleted}


async def _session_title(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    sid = _require(params, "session_id")
    title = _require(params, "title")
    # The live session's own record, when it runs: a fresh copy left the agent view on the old name and the next
    # turn's save wrote the old title back.
    live = server.live.get(str(sid))
    stored = live.stored if live is not None else server.store.get(str(sid))
    if stored is None:
        raise _InvalidParams(f"unknown session: {sid}")
    stored.title = str(title)
    await server._save_stored(stored, session=live)
    server.active_list_changed()
    return {"ok": True}


async def _session_interrupt(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    session = server._session_for(params.get("session_id"))
    if params.get("hold") is True and session is not None:
        return {"interrupted": await server.hold_session(session)}
    interrupted = await server.interrupt_turn(params.get("session_id"))
    return {"interrupted": interrupted}


async def _session_pause(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``session.pause {session_id, paused?}``: pause a k3task session, or with ``paused: false`` continue it."""
    session = server.live.get(str(_require(params, "session_id")))
    if session is None:
        raise _InvalidParams(f"unknown session: {params['session_id']}")
    pause = params.get("paused", True) is not False
    try:
        finishing = server.pause_task(session) if pause else server.unpause_task(session)
    except ValueError as e:
        raise _InvalidParams(str(e)) from e
    return {"paused": pause, "finishing_step": bool(finishing)}


async def _session_steer(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    text = _require(params, "text")
    pasted = _paste_spans(params, text)
    session = server.session
    if session is None or not session.streaming:
        return {"steered": False}
    # The running loop adds it before its next model call. Appending to stored.messages lost it: the loop never saw
    # it and the turn's persist overwrote the list. Typed text keeps its marker: if no loop takes it, it runs as the
    # next prompt, wake words and all (``automated`` is the TUI's own text, see _prompt_submit).
    typed = TypedPrompt(text, pasted)
    session.steer_queue.append(str(text) if params.get("automated") is True else typed)
    return {"steered": True}


async def _session_control_read(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    session = server.session
    empty = {"goal": "", "loop": "", "heartbeat": "", "revision": 0, "updated_at": 0.0}
    return {"control": dict(session.control) if session else empty}


async def _session_control(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    session = server.session
    if session is None:
        raise _InvalidParams("no active session")
    for key in ("goal", "loop", "heartbeat"):
        if key in params and params[key] is not None:
            session.control[key] = params[key]
    session.control["revision"] += 1
    session.control["updated_at"] = time.time()
    server.emit("session.control.update", {"control": dict(session.control)})
    return {"ok": True}


async def _session_workspace_move(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    path = Path(str(_require(params, "path"))).expanduser().resolve()
    if not path.is_dir():
        raise _InvalidParams(f"not a directory: {path}")
    session = server.session
    if session is None:
        raise _InvalidParams("no active session")
    if session.turn_in_flight:  # its loop, tools and approvals work in the old directory until it ends
        raise _InvalidParams("a turn is running in this session; move the workspace when it ends")
    session.stored.cwd = str(path)
    # everything a loop reads comes from perms.cwd: the prompt's scope and memory, the tools, the sandbox root, the
    # project's rules (and where an "always" answer stores one). The banner's tools and skills follow the directory too.
    session.perms.cwd = path
    session.perms.reload()
    session._tools_cache = session._skills_cache = None
    session.refresh_prompt_inputs()  # the new project's memory and notes, not the old one's
    await server._save_stored(session.stored, session=session)
    return {"ok": True, "cwd": str(path)}


async def _session_most_recent(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    stored = server.store.most_recent()
    if stored is None:
        return {"session_id": None}
    return {"session_id": stored.session_id, "info": {"title": stored.title, "message_count": len(stored.messages)}}


async def _session_events_since(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    _require(params, "session_id")
    return {"events": [], "latest_seq": 0, "truncated": False, "count": 0, "epoch": 1, "open_requests": []}


async def _session_events_stats(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    _require(params, "session_id")
    return {"total": 0, "by_type": {}}


async def _prompt_submit(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    session = server.session
    if session is None:
        raise _InvalidParams("no active session")
    text = _require(params, "text")
    if server.halted:
        raise _InvalidParams("daemon is halted (/daemon pause); resume with /daemon resume")
    if session.stored.meta.get("held") and params.get("automated") is True and params.get("background"):
        raise _InvalidParams("the user stopped this session: it takes no more unattended prompts")
    if session.task_paused and params.get("automated") is True and params.get("background"):
        raise _InvalidParams("this task is paused: it takes no unattended prompts until /unpause")
    unattended = params.get("automated") is True and bool(params.get("background"))
    if unattended and session.task_over:
        job = server.task_job(session)
        raise _InvalidParams(f"this task is {job['state']}: it takes no unattended prompts until /jobs bg {job['id']}")
    if unattended and server.goal_manager(session).plan_refused:  # a paused goal is not gated: its task would just run
        raise _InvalidParams(
            "the goal's plan was not approved: no unattended prompts until /goal resume or /goal clear"
        )
    server.last_user_activity = time.time()
    spans.mark("key_enter", session=session.session_id, chars=len(str(text)))
    # `automated`: text the TUI generated (a /skill expansion, the /go send, an accepted proposal), not typed by the
    # user. Only typed text is checked for wake words and the ultracode mode, now or when it drains from the queue.
    prompt = str(text) if params.get("automated") is True else TypedPrompt(text, _paste_spans(params, text))
    if unattended:
        prompt = UnattendedPrompt(text)
    if session.resume_prompt and str(text) == session.resume_prompt:
        prompt = HarnessPrompt(text)
    if session.turn_in_flight:
        # really queued: it runs when the current turn ends. The task check covers a turn that has not reached
        # `streaming = True` yet (compaction, MCP start): a second task there overwrote turn_task, so /stop missed one.
        session.pending_prompts.append(prompt)
        return {"turn_id": "", "status": "queued"}
    if params.get("background"):
        session.background = True
        session.stored.meta["background"] = True
    if session.background and server.background_paused:
        raise _InvalidParams("background work is paused (restart-storm safe mode); resume with /daemon resume")
    session.stored.model = params.get("model") or session.stored.model
    session.turn_task = asyncio.get_running_loop().create_task(server._run_turn(session, prompt))
    return {"turn_id": session.turn_task.get_name(), "status": "streaming"}


async def _prompt_background(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``/bg``/Ctrl+B. With ``text``: new background session. Without: hand the running turn off."""
    session = server._session_for(params.get("session_id")) or server.session
    if session is None:
        raise _InvalidParams("no active session")
    text = str(params.get("text") or "").strip()
    if text:
        live = server.start_background(
            session, text, cwd=params.get("cwd"), no_subagents=bool(params.get("no_subagents"))
        )
        return {
            "session_id": live.session_id,
            "status": "started",
            "no_subagents": live.no_subagents,  # a caller that asked for it sees whether this daemon knows the flag
            "info": live.live_info(),
        }
    if not session.streaming or session.turn_task is None or session.turn_task.done():
        raise _InvalidParams("nothing is running in this session; give a prompt: /bg <prompt>")
    fresh = server.background_current(session, _ctx_client.get())
    return {
        "session_id": session.session_id,
        "new_session_id": fresh.session_id,
        "status": "backgrounded",
        "info": fresh.live_info(),
    }


async def _subagent_list(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    sid = params.get("session_id") or (server.session.session_id if server.session else "")
    rows = [
        {
            "subagent_id": h.id,
            "parent_id": h.parent_child_id,
            "depth": h.depth - 1,
            "goal": h.description,
            "model": h.model or h.tier,
            "started_at": h.started_wall,
            # how long a finished child ran (None while it runs): the TUI's strip drops a finished child a minute
            # after its end, and without this one known only from this list never left it and kept repainting
            "duration_seconds": h.finished_at - h.started_at if h.done and h.finished_at else None,
            "status": h.status,
            "tool_count": h.tool_count,
            "last_tool": h.last_tool,
        }
        for h in server.subagents.for_session(sid)
    ]
    return {"subagents": rows, "delegations": []}


async def _subagent_interrupt(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    hid = str(_require(params, "subagent_id"))
    return {"found": server.subagents.interrupt(hid), "subagent_id": hid}


TAIL_LINES = 30


async def _subagent_tail(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    h = server.subagents.handles.get(str(_require(params, "subagent_id")))
    text = "\n".join(h.tail[-TAIL_LINES:]) + (("\n" + h.result) if h and h.done else "") if h else ""
    return {
        # the TUI's live view shows "unavailable" unless this is true: a known child always has a transcript to show
        "available": h is not None,
        "truncated": bool(h and len(h.tail) > TAIL_LINES),
        "text": text,
        "status": h.status if h else "unknown",
        "done": bool(h and h.done),
    }


async def _clipboard_paste(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    # M1: no clipboard integration and no image input (text-only providers); `message` is what /paste shows.
    return {"attached": False, "message": "Image paste is not supported yet (text-only providers)"}


async def _process_list(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """The TUI's process dock (polled): the session's running foreground ``bash`` commands and its background jobs.

    In memory only (no disk, no subprocess): it is asked every 1.5 s. Each entry has the TUI's ``ProcessEntry`` shape
    plus ``pid``, ``started``, ``cwd`` and ``kind``; its ``session_id`` is the process's own id (the TUI keys rows on
    it), the owning session is the one asked for."""
    live = server._session_for(params.get("session_id"))
    return {"processes": tool_jobs.REGISTRY.processes(live.session_id) if live is not None else []}


#: Pasted text the TUI collapsed into a token is kept here, one directory per session (removed with the session).
PASTES_DIR = "pastes"


async def _paste_collapse(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """Store a large paste the TUI shows as a ``[Pasted text #N]`` token; returns ``{path}`` of the stored copy.

    The file name is the content hash, so pasting the same text twice writes one file. The session is the caller's
    live session (the TUI sends no session id); only a live session's id ever becomes a directory name."""
    text = params.get("text")
    if not isinstance(text, str):
        raise _InvalidParams("text must be a string")
    live = server.live.get(str(params.get("session_id") or "")) or server.session
    sid = live.session_id if live is not None else "unbound"
    folder = server._home() / PASTES_DIR / sid
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = text.encode("utf-8")
    path = folder / f"{hashlib.sha256(data).hexdigest()[:16]}.txt"
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    return {"path": str(path), "chars": len(text), "lines": text.count("\n") + 1}


async def _image_attach(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    raise _InvalidParams("image.attach is not supported in M1 (text-only providers)")


async def _image_detach(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    return {"detached": 0, "count": 0}


IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".svg", ".heic"})
#: Longest text ``input.detect_drop`` looks at; every submitted prompt passes through it, a dropped path is short.
MAX_DROP_CHARS = 4096


def _dropped_file(server: GatewayServer, params: dict[str, Any]) -> Path | None:
    """The one existing file ``params["text"]`` names (quoted, backslash-escaped, ``~``, ``file://`` or relative to the
    session directory), else None: a prompt that merely mentions a path is not a drop."""
    text = params.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_DROP_CHARS or "\n" in text.strip():
        return None
    try:
        words = shlex.split(text.strip())
    except ValueError:  # an unbalanced quote: ordinary prose
        return None
    if len(words) != 1:
        return None
    word = words[0]
    if word.startswith("file://"):
        word = urllib.parse.unquote(urllib.parse.urlparse(word).path)
    try:
        path = Path(word).expanduser()
        if not path.is_absolute():
            path = _session_dir(server, params) / path
        return path if path.is_file() else None
    except (OSError, RuntimeError, ValueError):
        return None


async def _input_detect_drop(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """The TUI's drop check (every submit, and a pasted path): ``{matched, text}`` where ``text`` is ``@path`` for a
    dropped file (``@"path"`` if the path has whitespace). Images are not attached (no image input yet), so an image
    drop is just a reference the model can open with its tools."""
    path = _dropped_file(server, params)
    if path is None:
        return {"matched": False}
    shown = f'"{path}"' if any(c.isspace() for c in str(path)) else str(path)
    return {
        "matched": True,
        "text": f"@{shown}",
        "name": path.name,
        "is_image": path.suffix.lower() in IMAGE_SUFFIXES,
    }


async def _command_dispatch(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    name = str(_require(params, "name")).lstrip("/")
    arg = str(params.get("arg") or "")
    return await server.dispatch_command(name, arg, params.get("session_id"))


async def _slash_exec(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    # The TUI sends the command without its leading slash ("model foo"); accept both.
    command = str(_require(params, "command")).strip().lstrip("/")
    session_id = params.get("session_id")
    parts = command.split(None, 1)
    name, arg = parts[0], parts[1] if len(parts) > 1 else ""
    cmd = server.commands.get(name)
    client = _ctx_client.get() or server._stdio_client
    if params.get("menu") is True and cmd is not None and command_menu.opens(server, cmd, arg, session_id, client):
        return command_menu.start(server, cmd, session_id, client)
    token = _ctx_cwd.set(params.get("cwd") or None)
    try:
        return await server.dispatch_command(name, arg, session_id)
    finally:
        _ctx_cwd.reset(token)


def _model_capabilities(entry: Any) -> dict[str, dict[str, bool]]:
    """``{key: {reasoning, fast}}`` for the model keys of ``entry`` whose effort support is known.

    ``reasoning`` is :func:`effort.takes_effort` on the key's first model id, the test the provider applies when it
    builds a request. A claude-cli entry passes ``--effort`` to the CLI for any model, so its keys are True there. A key
    whose answer is unknown (no model id, a provider kind effort.py does not know) is left out: the picker then keeps
    offering the effort step for it rather than hiding a control that may work. ``fast`` is not known per model here
    and is always False (the field is required by the contract)."""
    out: dict[str, dict[str, bool]] = {}
    for key, spec in entry.models.items():
        model = _first_model_id(spec)
        takes = (True if model else None) if entry.kind == "claude-cli" else effort_mod.takes_effort(model, entry.kind)
        if takes is not None:
            out[key] = {"reasoning": takes, "fast": False}
    return out


def _provider_option(entry: Any, active: str, config: Any) -> dict[str, Any]:
    """One ``model.options`` provider row (the ``ModelOptionProvider`` shape the TUI picker reads)."""
    keyed = entry.kind != "claude-cli" and bool(entry.api_key_env)  # claude-cli and keyless endpoints take no key
    row: dict[str, Any] = {
        "slug": entry.name,
        "name": entry.name,
        "kind": entry.kind,  # the TUI offers no edit form for claude-cli
        "models": sorted(entry.models.keys()),  # the keys /model and --provider take
        "model_ids": {k: _first_model_id(spec) for k, spec in entry.models.items()},  # key -> the model id it sends
        # key -> what the model is shown as: its alias (model_aliases, the block's aliases), else the real id
        "labels": {
            k: tune_cmd.model_label(config, _first_model_id(spec), entry.name) for k, spec in entry.models.items()
        },
        "descriptions": {k: v for k, v in entry.descriptions.items() if v},  # key -> config `descriptions` text
        "capabilities": _model_capabilities(entry),
        "api_url": entry.base_url,
        "is_current": entry.name == active,
        "auth_type": "api_key" if keyed else "none",
        "authenticated": bool(entry.api_key) if keyed else True,
    }
    if keyed:
        row["key_env"] = entry.api_key_env  # the variable's name only, never its value
        if not entry.api_key:
            row["warning"] = f"paste {entry.api_key_env} to activate"
    return row


async def _model_options(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    # the session asked about (else the current one): its model key and its /provider pick, not only the defaults
    session = server._session_for(params.get("session_id"))
    active = active_provider(server.config, session.stored.provider if session is not None else "")
    providers = [_provider_option(p, active, server.config) for p in server.config.providers]
    return {"providers": providers, "model": tune_cmd.current_model(server.config, session), "provider": active}


async def _tune_get(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``tune.get``: what the tune popup shows (models, effort levels, ultracode mode, wake words)."""
    return tune_cmd.snapshot(server, server._session_for(params.get("session_id")))


async def _tune_set(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``tune.set {session_id?, model?, effort?, ultra_mode?, scope?}``: validate all, apply all or nothing."""
    session = _named_session(server, params)
    try:
        outcome = tune_cmd.apply_tune(server, session, tune_cmd.request_from_params(params))
    except tune_cmd.TuneError as e:
        raise _InvalidParams(str(e)) from None
    return {**tune_cmd.snapshot(server, session), "ok": True, "changed": outcome.changed}


def _keyed_provider(server: GatewayServer, params: dict[str, Any]) -> Any:
    """The provider block ``params['slug']`` names, which must take an API key from an environment variable."""
    slug = str(_require(params, "slug"))
    entry = next((p for p in server.config.providers if p.name == slug), None)
    if entry is None:
        valid = ", ".join(p.name for p in server.config.providers) or "none configured"
        raise _InvalidParams(f"Unknown provider: {slug} (valid: {valid})")
    if entry.kind == "claude-cli" or not entry.api_key_env:
        how = "it uses the Claude Code login" if entry.kind == "claude-cli" else "its endpoint takes none"
        raise _InvalidParams(f"{slug} takes no API key ({how})")
    # load_config: the process environment wins over the env file. Under systemd the unit loads that file
    # (EnvironmentFile=), so a saved key is in the environment too, with the same value: that one is ours to change.
    # A different value was exported some other way, and a key saved or removed here would be ignored.
    from k3code.setup.state import read_env_file

    exported = os.environ.get(entry.api_key_env)
    if exported and exported != read_env_file().get(entry.api_key_env):
        raise _InvalidParams(
            f"{entry.api_key_env} is set in the daemon's environment, which wins over the saved keys: change or unset "
            "it there and restart the daemon"
        )
    return entry


#: What a pasted key may not contain: whitespace and control characters (a line break would add a line of its own to
#: the env file, which systemd loads into the daemon's environment), quotes and backslashes (they change how systemd's
#: EnvironmentFile= and read_env_file read the line; a trailing backslash joins the next line).
_BAD_KEY_CHARS = frozenset("'\"`\\")


def _use_saved_key(server: GatewayServer, name: str, value: str) -> None:
    """Give every provider block whose key variable is ``name`` the key ``value`` (what load_config would read now).

    The blocks are replaced, not edited, in a new list: the routers are rebuilt from it on the next turn and only the
    changed providers are swapped (``_swap_providers``), as after a config reload; a turn in flight keeps its own. The
    daemon's environment follows when the variable came from the env file (_keyed_provider allowed only that), as the
    setup wizard does: a later config reload then reads the same key. Child processes never see it (child_env)."""
    if name in os.environ:
        if value:
            os.environ[name] = value
        else:
            os.environ.pop(name, None)
    server.config.providers = [
        p.model_copy(update={"api_key": value}) if p.api_key_env == name else p for p in server.config.providers
    ]
    server.router = None
    server._tiers = None


async def _permissions_get(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``permissions.get``: the interactive /permissions popup's rows (mode, modes, effective rules)."""
    from k3code.commands import permissions_cmd

    session = server._session_for(params.get("session_id"))
    if session is not None:
        perms = session.perms
    else:
        from k3code.commands._util import session_cwd
        from k3code.permissions.state import PermissionState

        perms = PermissionState(cwd=session_cwd(server, params.get("session_id")))
    perms.reload()
    rules = [
        {"id": rid, "source": src, "action": r.action, "tool": r.tool, "pattern": r.pattern}
        for rid, src, r in permissions_cmd.effective_rules(perms)
    ]
    return {"mode": perms.mode.value, "modes": list(MODE_CYCLE_NAMES), "rules": rules}


def _hub_perms(server: GatewayServer, params: dict[str, Any]) -> tuple[LiveSession | None, Any]:
    """(live session or None, its permission state): without a session, a fresh state of the project dir."""
    session = server._session_for(params.get("session_id"))
    if session is not None:
        return session, session.perms
    from k3code.commands._util import session_cwd
    from k3code.permissions.state import PermissionState

    perms = PermissionState(cwd=session_cwd(server, params.get("session_id")))
    perms.reload()
    return None, perms


def _mcp_rows(server: GatewayServer, params: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per MCP server: the running set (config and enabled .mcp.json servers) plus the available ones."""
    cwd = _session_cwd(server, params) or default_project_dir()
    enabled, available = mcpjson.split(cwd)
    config_servers = server.config.mcp.servers
    states = {st.name: st for st in server.mcp.states()}
    rows: list[dict[str, Any]] = []
    for name in [*server.mcp.servers, *(n for n in available if n not in server.mcp.servers)]:
        from_config = name in config_servers
        on = config_servers[name].enabled if from_config else name in enabled
        st = states.get(name)
        row: dict[str, Any] = {
            "name": name,
            "source": "config" if from_config else ".mcp.json",
            "enabled": on,
            "status": st.status if st is not None else ("pending" if on else "available"),
            "tools": len(st.tools) if st is not None else 0,
        }
        if st is not None and st.error:
            row["error"] = st.error
        if st is not None and (retry := server.mcp.retry_in(st)) is not None:
            row["retry_in"] = retry  # failed: seconds until the next turn may restart it
        rows.append(row)
    return rows


def _permissions_snapshot_for(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    from k3code.commands import permissions_cmd

    session, perms = _hub_perms(server, params)
    if session is not None:
        perms.reload()
    rules = [
        {
            "id": rid,
            "source": src,
            "scope": None if src == "builtin" else src,
            "action": r.action,
            "tool": r.tool,
            "pattern": r.pattern,
            "editable": src != "builtin",
        }
        for rid, src, r in permissions_cmd.effective_rules(perms)
    ]
    return {
        "mode": perms.mode.value,
        "modes": list(MODE_CYCLE_NAMES),
        "rules": rules,
        "recent": recent_asks(session, 50) if session is not None else [],
        "mcp": _mcp_rows(server, params),
    }


async def _permissions_snapshot(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``permissions.snapshot {session_id?}``: the permissions hub (mode, rules, recent asks, MCP servers)."""
    return _permissions_snapshot_for(server, params)


async def _permissions_set(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``permissions.set {session_id?, action, tool, pattern, scope, replace_id?}``: add or replace one rule."""
    from k3code.commands import permissions_cmd

    session, perms = _hub_perms(server, params)
    scope = str(_require(params, "scope"))
    if scope == "session" and session is None:
        raise _InvalidParams("a session-scope rule needs a live session")
    replace_id = params.get("replace_id")
    try:
        rule = permissions_cmd.set_rule(
            perms,
            action=str(_require(params, "action")),
            tool=str(_require(params, "tool")),
            pattern=str(_require(params, "pattern")),
            scope=scope,  # type: ignore[arg-type]  # set_rule rejects an unknown scope
            replace_id=str(replace_id) if replace_id else None,
        )
    except ValueError as e:
        raise _InvalidParams(str(e)) from None
    return {"ok": True, "rule": rule, "snapshot": _permissions_snapshot_for(server, params)}


async def _permissions_remove(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``permissions.remove {session_id?, id}``: remove one rule; ``ok`` false when there is no such rule."""
    from k3code.commands import permissions_cmd

    session, perms = _hub_perms(server, params)
    rule_id = str(_require(params, "id"))
    if rule_id.startswith("s") and session is None:
        raise _InvalidParams("removing a session rule needs a live session")
    try:
        ok = permissions_cmd.remove_rule(perms, rule_id)
    except ValueError as e:
        raise _InvalidParams(str(e)) from None
    return {"ok": ok, "snapshot": _permissions_snapshot_for(server, params)}


def _read_only_tool(name: str) -> bool:
    """A built-in tool whose spec changes nothing (as the loop's parallel batches judge it); MCP, web, task and skill
    tools are not in the built-in registry and count as side-effecting."""
    from k3code.permissions import EXIT_PLAN_TOOL

    found = None if name in ("bash", EXIT_PLAN_TOOL) else build_tool_registry().get(name)
    return found is not None and not found[0].side_effect


def _queue_automated_turn(server: GatewayServer, session: LiveSession, text: str) -> str | None:
    """Run ``text`` as an automated prompt of ``session`` (queued behind a running turn); None, or why it cannot."""
    if server.halted:
        return "daemon is halted (/daemon pause); resume with /daemon resume"
    if session.turn_in_flight:
        session.pending_prompts.append(text)
        return None
    if session.background and server.background_paused:
        return "background work is paused (restart-storm safe mode); resume with /daemon resume"
    session.turn_task = asyncio.get_running_loop().create_task(server._run_turn(session, text))
    return None


async def _permissions_retry(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``permissions.retry {session_id?, rid, scope?, action?, confirm?}``: a denied call is finished, so it is not
    replayed; optionally store a rule for it, then ask the model to retry in an automated turn. A side-effecting tool
    needs ``confirm`` true first; without it the reply is a preview and nothing changes."""
    from k3code.commands import permissions_cmd

    session = server._session_for(params.get("session_id"))
    rid = str(_require(params, "rid"))
    rec = session.asks.get(rid) if session is not None else None
    if session is None or rec is None:
        raise _InvalidParams(f"unknown ask: {rid}")
    if not _read_only_tool(rec.tool) and params.get("confirm") is not True:
        preview = {"tool": rec.tool, "command": rec.command, "pattern": rec.pattern, "arguments": rec.arguments}
        return {"needs_confirm": True, "preview": preview}
    out: dict[str, Any] = {}
    if scope := params.get("scope"):
        if not rec.pattern:
            raise _InvalidParams(f"ask {rid} has no pattern to store a rule for")
        try:
            out["rule"] = permissions_cmd.set_rule(
                session.perms,
                action=str(params.get("action") or "allow"),
                tool=rec.tool,
                pattern=rec.pattern,
                scope=str(scope),  # type: ignore[arg-type]  # set_rule rejects an unknown scope
            )
        except ValueError as e:
            raise _InvalidParams(str(e)) from None
        out["scope"] = scope
    target = " ".join(x for x in (rec.tool, rec.pattern) if x)
    reason = _queue_automated_turn(
        server, session, f"Permission is now granted for {target}; retry the previous request."
    )
    return {"queued": True, **out} if reason is None else {"queued": False, "reason": reason, **out}


async def _mcp_list(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``mcp.list {session_id?}``: the permissions hub's MCP rows (config and ``.mcp.json`` servers)."""
    return {"servers": _mcp_rows(server, params)}


async def _mcp_set(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``mcp.set {name, enabled, session_id?}``: what ``/mcp enable|disable <name>`` does, for a ``.mcp.json``
    server. The new set is configured, not started (as /mcp, the next use or ``mcp.reload`` starts it)."""
    name = str(_require(params, "name"))
    enabled = _require(params, "enabled")
    if not isinstance(enabled, bool):
        raise _InvalidParams("enabled must be true or false")
    if name in server.config.mcp.servers:
        raise _InvalidParams(f"{name!r} is declared in config (mcp.servers): change it there, not here")
    cwd = _session_cwd(server, params) or default_project_dir()
    servers = mcpjson.declared(cwd)
    if name not in servers:
        raise _InvalidParams(f"no server {name!r} in this project's .mcp.json (or the project is not trusted)")
    mcpjson.set_enabled(cwd, name, servers[name] if enabled else None)
    server.apply_file_config(cwd)
    return {"ok": True, "servers": _mcp_rows(server, params)}


async def _mcp_reload(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``mcp.reload {session_id?}``: ``/mcp reload`` (re-read the config, restart the MCP servers)."""
    await _reload_mcp(server, params)
    return {"ok": True, "servers": _mcp_rows(server, params)}


def _option_for(server: GatewayServer, params: dict[str, Any], slug: str) -> dict[str, Any] | None:
    session = server._session_for(params.get("session_id"))
    active = active_provider(server.config, session.stored.provider if session is not None else "")
    entry = next((p for p in server.config.providers if p.name == slug), None)
    return _provider_option(entry, active, server.config) if entry is not None else None


async def _model_save_key(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``model.save_key {slug, api_key}``: store the key of provider ``slug`` and use it from the next turn.

    The key goes where the setup wizard puts it (``set_env_var``): the 0600 env file ``~/.config/k3code/env`` under the
    variable the user's provider block names (``api_key_env``), never into config.yaml; the client cannot pick another
    variable. The daemon reads that file at start (systemd ``EnvironmentFile=``, load_config), and the running gateway
    uses the key from the next turn. Refused: a variable the daemon's environment sets (it would win over the saved
    key), and one another endpoint also uses (its requests would carry this key, issues #114 and #120). Nothing
    echoes the key: not the reply, not an error, not the log."""
    from k3code.setup.state import set_env_var

    entry = _keyed_provider(server, params)
    key = params.get("api_key")
    if not isinstance(key, str) or not key.strip():
        raise _InvalidParams("missing required param: api_key")
    key = key.strip()
    if any(c.isspace() or not c.isprintable() or c in _BAD_KEY_CHARS for c in key):
        raise _InvalidParams("that does not look like an API key (spaces, quotes or control characters): paste the key")
    name = entry.api_key_env
    url = entry.base_url.rstrip("/")
    others = sorted(
        {p.name for p in server.config.providers if p.api_key_env == name and p.base_url.rstrip("/") != url}
    )
    if others:
        raise _InvalidParams(
            f"{name} is also the key variable of {', '.join(others)} (another endpoint), which would then send this "
            f"key there too: give {entry.name} a variable of its own (k3code setup --step providers) first"
        )
    set_env_var(name, key)
    _use_saved_key(server, name, key)
    logger.info("model.save_key: stored %s for provider %s", name, entry.name)
    return {"provider": _option_for(server, params, entry.name)}


#: A provider block name the popup may create: a slug (``/provider <name>`` and ``provider/model`` take it as one word).
_PROVIDER_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")
#: The custom kinds the add form offers next to the vendor presets of the setup wizard (``probe.PRESETS``).
_CUSTOM_PRESETS = {
    "custom": ("openai", "any OpenAI-compatible endpoint"),
    "custom-anthropic": ("anthropic", "any Anthropic-compatible endpoint"),
}


async def _provider_presets(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``provider.presets``: the /provider add form's first step, from the setup wizard's own preset list.

    ``key_set`` says whether the preset's variable already holds a key (never the key);
    ``name`` is a free block name."""
    from k3code.config import env_value
    from k3code.setup import probe
    from k3code.setup.onboard import PROVIDER_HELP
    from k3code.setup.steps import unique_name

    taken = {p.name.lower() for p in server.config.providers}
    rows = [
        {
            "id": pid,
            "label": PROVIDER_HELP.get(pid, pid),
            "kind": spec["kind"],
            "base_url": spec["base_url"],
            "key_env": spec["api_key_env"],
            "keyless": pid == "local",
            "key_set": bool(env_value(spec["api_key_env"])),
            "name": unique_name(pid, taken),
        }
        for pid, spec in probe.PRESETS.items()
    ]
    rows += [
        {"id": pid, "label": label, "kind": kind, "base_url": "", "key_env": "", "keyless": False, "key_set": False}
        | {"name": unique_name("endpoint", taken)}
        for pid, (kind, label) in _CUSTOM_PRESETS.items()
    ]
    return {"presets": rows}


def _add_form_endpoint(params: dict[str, Any]) -> tuple[str, dict[str, str], str]:
    """``(preset id, {kind, base_url}, key to send)`` of an add-form request; the key is never part of an error."""
    from k3code.config import env_value
    from k3code.setup import probe
    from k3code.setup.onboard import clean_key

    preset = str(params.get("preset") or "custom")
    kind = str(params.get("kind") or "")
    if kind not in ("openai", "anthropic"):
        raise _InvalidParams("kind must be openai or anthropic")
    known = probe.PRESETS.get(preset, {})
    if known:
        kind = known["kind"]  # a vendor preset speaks its own protocol, whatever the client sent
    url = str(params.get("base_url") or "").strip().rstrip("/")
    try:
        parts = urllib.parse.urlsplit(url)
        host, userinfo = parts.hostname, parts.username is not None or parts.password is not None
    except ValueError:  # e.g. an unclosed IPv6 bracket
        raise _InvalidParams("base URL must start with http:// or https:// and name a host") from None
    if parts.scheme not in ("http", "https") or not host or any(c.isspace() for c in url):
        raise _InvalidParams("base URL must start with http:// or https:// and name a host")
    if userinfo:  # it would land in config.yaml and the log; the URL is not echoed, it holds a password
        raise _InvalidParams("base URL must not carry a user name or password: the key goes in the API key field")
    if parts.query or parts.fragment or "?" in url or "#" in url:  # same: a secret there is stored and shown, and
        raise _InvalidParams("base URL must not carry a query string or fragment")  # models_url cannot build on it
    if parts.query or parts.fragment or "?" in url or "#" in url:  # same: a secret there is stored and shown, and
        raise _InvalidParams("base URL must not carry a query string or fragment")  # models_url cannot build on it
    if params.get("reuse_key"):
        if not known or url != known["base_url"].rstrip("/"):
            raise _InvalidParams("a saved key is reused only at its own vendor's URL")
        key = env_value(known["api_key_env"])
        if not key:
            raise _InvalidParams(f"{known['api_key_env']} holds no key to reuse")
        return preset, {"kind": kind, "base_url": url}, key
    raw = params.get("api_key")
    key = clean_key(raw) if isinstance(raw, str) else ""
    if any(c.isspace() or not c.isprintable() or c in _BAD_KEY_CHARS for c in key):
        raise _InvalidParams("that does not look like an API key (spaces, quotes or control characters): paste the key")
    return preset, {"kind": kind, "base_url": url}, key


async def _provider_probe(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``provider.probe {preset, kind, base_url, api_key? | reuse_key?}``: the setup wizard's live test (list the
    endpoint's models) for the add form. Models come best first; ``suggested`` is the default model to preselect."""
    from k3code.setup import probe
    from k3code.setup.onboard import TIER_MODELS

    preset, entry, key = _add_form_endpoint(params)
    ok, ms, ids, detail = await asyncio.to_thread(probe.list_models, entry, key)
    hint = "" if ok else probe.explain(detail)[1]
    known = TIER_MODELS.get(preset, {}).get("main", "")
    suggested = known if known in ids else (ids[0] if ids else "")
    return {"ok": ok, "ms": round(ms), "detail": detail, "hint": hint, "models": ids, "suggested": suggested}


async def _provider_add(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``provider.add {preset, name, kind, base_url, model, api_key? | reuse_key?}``: the /provider popup's add form.

    The block is added the way ``/model chain add`` adds one (``chain_config.edit_config``: validate, back up, write
    config.yaml) and the live providers are rebuilt the same way (``reload_providers``). The key goes where the setup
    wizard and ``model.save_key`` put it: ``set_env_var`` into the 0600 env file under the block's ``api_key_env``, a
    variable that held nothing (the vendor preset's own when it is free and the URL is the vendor's, else
    ``K3CODE_<NAME>_API_KEY``: that variable holds only the vendor's key, as in ``key_env_at``), so no other block's
    key is replaced; a reused key keeps the preset's variable. Nothing echoes the key: not the reply, an error or the
    log. A failed config write (any error) removes the key line it stored; a failed reload after the write does not: the
    reply is the normal one plus a ``warning`` string."""
    from k3code import chain_config
    from k3code.setup import probe
    from k3code.setup.state import read_env_file, set_env_var, unset_env_var
    from k3code.setup.steps import key_env_for

    preset, entry, key = _add_form_endpoint(params)
    name = str(params.get("name") or "").strip()
    if not _PROVIDER_NAME.match(name):
        raise _InvalidParams("name: a letter, then letters, digits, - or _ (at most 40)")
    model = str(params.get("model") or "").strip()
    if not model or any(c.isspace() for c in model):
        raise _InvalidParams("model: one model id, no spaces")
    path = chain_config.config_path()
    # The config lock (reentrant: edit_config takes it again) makes the name check, the choice of a free variable
    # and both writes one step for every k3code process, so a second add of the same name cannot slip in between.

    def commit() -> tuple[str, str]:
        """The locked read-modify-write; no await in it, so it runs on a worker thread (the flock does not block the
        event loop). ``(key variable, backup)``."""
        with confio.locked(path):
            try:
                on_disk = confio.read_yaml(path).get("providers") or []
            except confio.ConfigSyntaxError:
                raise _InvalidParams(f"cannot read {path}: not valid YAML") from None  # its text may hold anything
            except (confio.ConfigError, OSError) as e:
                raise _InvalidParams(f"cannot read {path}: {e}") from None
            blocks = [p for p in on_disk if isinstance(p, dict)]
            names = {p.name.lower() for p in server.config.providers} | {str(p.get("name", "")).lower() for p in blocks}
            if name.lower() in names:
                raise _InvalidParams(f"a provider named {name} already exists")
            stored = ""
            if params.get("reuse_key"):
                var = probe.PRESETS[preset]["api_key_env"]
            elif not key:
                if preset != "local":
                    raise _InvalidParams("an API key is needed (the local preset is the keyless one)")
                var = ""  # Ollama takes no key: an empty name declares the block keyless (#107)
            else:
                used = {str(p.get("api_key_env") or "") for p in blocks} | {
                    p.api_key_env for p in server.config.providers
                }
                held = {*os.environ, *read_env_file()}
                own = probe.PRESETS.get(preset, {}).get("api_key_env", "")
                # the vendor's variable holds only the vendor's key: a key for an edited URL gets a variable of its own
                at_vendor = own and entry["base_url"] == probe.PRESETS[preset]["base_url"].rstrip("/")
                free = at_vendor and own not in used and own not in held
                presets = {s["api_key_env"] for s in probe.PRESETS.values()}
                var = own if free else key_env_for(name, used | held | presets)
                try:
                    set_env_var(var, key)
                except OSError as e:
                    raise _InvalidParams(f"cannot write the key file: {e.strerror or type(e).__name__}") from None
                stored = var
            args = [name, model, f"kind={entry['kind']}", f"base_url={entry['base_url']}", f"key_env={var}"]
            try:
                backup = chain_config.edit_config("add", args)
            except Exception as e:  # whatever it was, the key line stored above must not outlive the failed add
                if stored:
                    unset_env_var(stored)
                if isinstance(e, yaml.YAMLError):
                    msg = f"{path} is not valid YAML"
                elif isinstance(e, chain_config.ChainEditError | OSError):
                    msg = e.strerror if isinstance(e, OSError) and e.strerror else str(e)
                else:  # RuntimeError (a $K3CODE_HOME another user owns), ValueError ...: the class says enough
                    msg = type(e).__name__
                if key:
                    msg = msg.replace(key, REDACTED)
                raise _InvalidParams(f"could not add {name}: {msg}") from None
            return var, backup

    var, backup = await asyncio.to_thread(commit)
    warning = ""
    try:
        chain_config.reload_providers(server)
    except Exception as e:  # the block and key are written for good: report the add, not a failure
        warning = f"providers not reloaded: {type(e).__name__}; run /reload"
        logger.warning("provider.add: added %s but the provider reload failed: %s", name, type(e).__name__)
    logger.info("provider.add: added %s (%s), key variable %s", name, scrub_urls(entry["base_url"]), var or "(keyless)")
    reply = {"provider": _option_for(server, params, name), "key_env": var, "backup": backup}
    return reply | {"warning": warning} if warning else reply


#: The context windows (tokens) ``provider.edit`` accepts for ``models.<id>.context_window``.
_WINDOW_MIN, _WINDOW_MAX = 1_024, 10_000_000


def _named_provider(server: GatewayServer, params: dict[str, Any]) -> Any:
    name = str(_require(params, "name"))
    entry = next((p for p in server.config.providers if p.name == name), None)
    if entry is None:
        valid = ", ".join(p.name for p in server.config.providers) or "none configured"
        raise _InvalidParams(f"Unknown provider: {name} (valid: {valid})")
    return entry


async def _provider_get(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``provider.get {name}``: one block for the /provider edit form: kind, base URL, its ``models`` (key -> id or
    fallback list) and each model id's ``models.<id>.context_window`` (None: the default window). Never the key."""
    entry = _named_provider(server, params)
    ids = sorted({m for spec in entry.models.values() for m in ([spec] if isinstance(spec, str) else spec)})
    table = server.config.models or {}
    windows = {m: (table.get(m) or {}).get("context_window") if isinstance(table.get(m), dict) else None for m in ids}
    takes_key = entry.kind != "claude-cli" and bool(entry.api_key_env)
    return {
        "name": entry.name,
        "kind": entry.kind,
        "base_url": entry.base_url,
        "models": dict(entry.models),
        "context_windows": windows,
        # the key: whether the block takes one, its variable's name and a masked preview, never the key itself (the
        # popup's explicit reveal is ``provider.key``)
        "takes_key": takes_key,
        "key_env": entry.api_key_env if takes_key else "",
        "key_set": bool(entry.api_key),
        "key_preview": _key_preview(entry.api_key) if takes_key else "",
        "is_default": server.config.default_provider == entry.name,
    }


def _key_preview(key: str) -> str:
    """A key for the eye: the start and the last four characters of a long one, bullets for a short one, "" if none."""
    if not key:
        return ""
    if len(key) <= 12:
        return "\u2022" * len(key)
    return f"{key[:3]}\u2026{key[-4:]}"


async def _provider_key(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``provider.key {name}``: the block's API key, for the edit form's explicit reveal. Privileged (not an open
    method): a remote client that may only read cannot ask for it. Nothing logs it."""
    entry = _named_provider(server, params)
    if entry.kind == "claude-cli" or not entry.api_key_env:
        raise _InvalidParams(f"{entry.name} takes no API key")
    return {"name": entry.name, "api_key": entry.api_key or ""}


async def _provider_models(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``provider.models {name}``: the models the block's endpoint offers (its saved key, the setup wizard's own
    listing), for the edit form's checklist. ``configured`` are the ids the block lists now. An unreachable endpoint
    is a reply (``ok: false`` with the reason), not an error: the form still shows what is configured."""
    from k3code.setup import probe

    entry = _named_provider(server, params)
    configured = sorted({m for spec in entry.models.values() for m in ([spec] if isinstance(spec, str) else spec)})
    if entry.kind == "claude-cli":
        return {
            "name": entry.name,
            "ok": True,
            "detail": "the models of the Claude Code login",
            "hint": "",
            "models": configured,
            "configured": configured,
        }
    ok, ms, ids, detail = await asyncio.to_thread(
        probe.list_models, {"kind": entry.kind, "base_url": entry.base_url}, entry.api_key
    )
    hint = "" if ok else probe.explain(detail)[1]
    return {
        "name": entry.name,
        "ok": ok,
        "ms": round(ms),
        "detail": detail,
        "hint": hint,
        "models": ids,
        "configured": configured,
    }


def _edit_models(raw: Any) -> dict[str, str | list[str]]:
    if not isinstance(raw, dict) or not raw:
        raise _InvalidParams("models: at least one model key -> model id")
    out: dict[str, str | list[str]] = {}
    for key, spec in raw.items():
        ids = [spec] if isinstance(spec, str) else spec
        bad = not isinstance(ids, list) or not ids or not str(key).strip()
        if bad or any(not isinstance(m, str) or not m.strip() or any(c.isspace() for c in m) for m in ids):
            raise _InvalidParams(f"models.{key}: one model id or a list of them, no spaces")
        out[str(key).strip()] = ids[0] if len(ids) == 1 else list(ids)
    return out


def _edit_windows(raw: Any) -> dict[str, int | None]:
    if not isinstance(raw, dict):
        raise _InvalidParams("context_windows: a mapping of model id -> tokens (null clears it)")
    for model, window in raw.items():
        whole = isinstance(window, int) and not isinstance(window, bool)
        if not str(model).strip() or (window is not None and not (whole and _WINDOW_MIN <= window <= _WINDOW_MAX)):
            raise _InvalidParams(
                f"context_windows.{model}: a whole number of tokens from {_WINDOW_MIN} to {_WINDOW_MAX}, or null"
            )
    return {str(m).strip(): w for m, w in raw.items()}


async def _provider_edit(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``provider.edit {name, models?, context_windows?, base_url?}``: the /provider edit form's save.

    ``models`` replaces the block's model keys (a model left out is removed); ``context_windows`` sets
    ``models.<id>.context_window`` per model id, ``null`` clears the override; ``base_url`` is checked as the add form
    checks it. One locked read-modify-write of config.yaml (validate, back up, write), then the live providers and the
    ``models`` table are reloaded, so the next turn's router and context budget use the new windows. The key and its
    variable are not touched."""
    from k3code import chain_config

    entry = _named_provider(server, params)
    name = entry.name
    models = _edit_models(params["models"]) if params.get("models") is not None else None
    windows = _edit_windows(params.get("context_windows") or {})
    new_name = None
    if params.get("new_name") is not None:
        new_name = str(params["new_name"]).strip()
        if new_name != name:
            if not _PROVIDER_NAME.match(new_name):
                raise _InvalidParams("name: a letter first, then letters, digits, - or _ (40 at most)")
            if any(p.name == new_name for p in server.config.providers):
                raise _InvalidParams(f"there is already a provider named {new_name}")
        else:
            new_name = None
    url = None
    if params.get("base_url") is not None:
        if entry.kind == "claude-cli":
            raise _InvalidParams(f"{name} uses the Claude Code login: it has no base URL")
        url = _add_form_endpoint({"kind": entry.kind, "base_url": params["base_url"]})[1]["base_url"]
    path = chain_config.config_path()

    def commit() -> str:
        with confio.locked(path):
            try:
                data = confio.read_yaml(path)
            except confio.ConfigSyntaxError:
                raise _InvalidParams(f"cannot read {path}: not valid YAML") from None
            except (confio.ConfigError, OSError) as e:
                raise _InvalidParams(f"cannot read {path}: {e}") from None
            block = next(
                (p for p in data.get("providers") or [] if isinstance(p, dict) and p.get("name") == name), None
            )
            if block is None:
                raise _InvalidParams(f"{name} is not in {path} (a project config defines it): edit it there")
            if models is not None:
                block["models"] = models
            if url is not None:
                block["base_url"] = url
            if new_name is not None:
                if any(isinstance(p, dict) and p.get("name") == new_name for p in data["providers"]):
                    raise _InvalidParams(f"there is already a provider named {new_name}")
                block["name"] = new_name
                for key in ("default_provider",):  # what names a block by its name
                    if data.get(key) == name:
                        data[key] = new_name
            table = dict(data["models"]) if isinstance(data.get("models"), dict) else {}
            for model, window in windows.items():
                spec = dict(table.get(model) or {})
                if window is None:
                    spec.pop("context_window", None)
                else:
                    spec["context_window"] = window
                if spec:
                    table[model] = spec
                else:
                    table.pop(model, None)
            if table:
                data["models"] = table
            else:
                data.pop("models", None)
            try:
                confio.validate(data)
                return str(confio.write_yaml(path, data) or "")
            except confio.ConfigError as e:
                raise _InvalidParams(f"could not edit {name}: {e}") from None
            except OSError as e:
                raise _InvalidParams(f"could not edit {name}: {e.strerror or type(e).__name__}") from None

    backup = await asyncio.to_thread(commit)
    if new_name is not None:  # the sessions that use this block keep it under its new name
        server.store.rename_provider(name, new_name)
        for live in server.live.values():
            if live.stored.provider == name:
                live.stored.provider = new_name
    reply: dict[str, Any] = {"backup": backup}
    try:
        chain_config.reload_providers(server)
    except Exception as e:  # the edit is written for good: report it, not a failure
        reply["warning"] = f"providers not reloaded: {type(e).__name__}; run /reload"
        logger.warning("provider.edit: edited %s but the provider reload failed: %s", name, type(e).__name__)
    logger.info("provider.edit: edited %s", name)
    return {"provider": await _provider_get(server, {"name": new_name or name}), **reply}


async def _model_disconnect(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``model.disconnect {slug}``: remove the saved key of provider ``slug`` and stop using it from the next turn.

    Only the line the picker or the setup wizard wrote (``api_key_env`` in ``~/.config/k3code/env``) is removed
    (``unset_env_var``); the provider block stays in config.yaml, so pasting a key brings it back. A key in the daemon's
    own environment is refused (_keyed_provider): the picker never says "disconnected" while that key is still used."""
    from k3code.setup.state import unset_env_var

    entry = _keyed_provider(server, params)
    name = entry.api_key_env
    if unset_env_var(name):
        logger.info("model.disconnect: removed %s (provider %s) from the saved keys", name, entry.name)
    _use_saved_key(server, name, "")
    return {
        "slug": entry.name,
        "name": entry.name,
        "disconnected": True,
        "provider": _option_for(server, params, entry.name),
    }


def _named_session(server: GatewayServer, params: dict[str, Any]) -> LiveSession | None:
    """The session a change is for. An id that is not live is an error: the change would land on the default."""
    session = server._session_for(params.get("session_id"))
    if session is None and params.get("session_id"):
        raise _InvalidParams(f"session {params['session_id']} is not active; nothing was changed")
    return session


async def _mode_session(server: GatewayServer, params: dict[str, Any]) -> LiveSession:
    session = server._session_for(params.get("session_id"))
    if session is None:
        raise _InvalidParams("no active session")
    return session


async def _session_mode_cycle(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    session = await _mode_session(server, params)
    session.set_mode(session.perms.cycle_mode())
    return {"mode": session.perms.mode.value, "info": session.live_info()}


async def _session_mode_set(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    session = await _mode_session(server, params)
    raw = str(_require(params, "mode"))
    try:
        mode = PermissionMode(raw)
    except ValueError:
        raise _InvalidParams(f"unknown mode: {raw} (one of {', '.join(MODE_CYCLE_NAMES)})") from None
    session.set_mode(mode)
    return {"mode": mode.value, "info": session.live_info()}


async def _config_get(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    key = str(_require(params, "key"))
    if key == "mtime":
        return {"mtime": 0.0}
    if key == "focus_view":  # the TUI reads display.focus_mode (setup: "Focus mode on by default?") under this name
        return {"value": "1" if server.config.display.focus_mode else "0"}
    if tui_display.handles(key):
        return tui_display.get(server.config.display, key)
    if key == "sandbox.enabled":  # resolved: K3CODE_SANDBOX / --no-sandbox win over the config
        from k3code.reliability import sandbox

        return {"value": not sandbox.disabled()}
    # Every key is looked up in the redacted JSON dump: provider api_key, mcp server env/headers never go to clients,
    # and a section ("providers", "mcp.servers") is plain JSON. Before, a sub-key returned the pydantic object (the
    # reply failed to encode and never came) or a secret unredacted ("mcp.servers.x.headers").
    value: Any = redact(server.config.model_dump(mode="json"))
    if key == "full":
        return {"config": value}
    for part in key.split("."):
        value = value.get(part) if isinstance(value, dict) else None
        if value is None:
            break
    return {"value": value}


async def _config_set(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    key = str(_require(params, "key"))
    if key == "yolo":  # TUI /yolo toggle
        session = await _mode_session(server, params)
        yolo = session.perms.mode != PermissionMode.YOLO
        session.set_mode(PermissionMode.YOLO if yolo else PermissionMode.DEFAULT)
        return {"ok": True, "key": key, "value": "1" if yolo else "0"}
    if key in ("focus", "display.focus"):  # /focus: display-only, stored as display.focus_mode
        raw = params.get("value")
        on = raw if isinstance(raw, bool) else str(raw).lower() in ("1", "true", "on", "yes")
        server.config.display.focus_mode = on
        tui_display._persist("display.focus_mode", on)  # survives a restart; a failed write keeps the live change
        return {"ok": True, "key": key, "value": "on" if server.config.display.focus_mode else "off"}
    if key == "model":  # TUI /model <key> and the model picker: switch the session's model key
        return await _config_set_model(server, params)
    if key == "reasoning":  # TUI /reasoning show|hide|<level>
        return await _config_set_reasoning(server, params)
    if tui_display.handles(key):  # TUI /theme /indicator /statusbar /battery /pet ...: saved to display.*
        try:
            return tui_display.set_(server.config.display, key, params.get("value"))
        except tui_display.DisplayValueError as e:
            raise _InvalidParams(f"{key}: {e}") from None
    if key not in SETTABLE_CONFIG_KEYS:
        # Before, any section.field was setattr'd with the raw value: a dict section matched its methods
        # ("permissions.update"), and a pydantic field took any type (goal.max_turns = "lots").
        raise _InvalidParams(f"unsupported config key: {key} (settable: {', '.join(sorted(SETTABLE_CONFIG_KEYS))})")
    section, field_name = key.split(".", 1)
    section_obj = getattr(server.config, section)
    annotation = type(section_obj).model_fields[field_name].annotation
    try:
        value = TypeAdapter(annotation).validate_python(params.get("value"))
    except ValidationError as e:
        raise _InvalidParams(f"{key}: {e.errors()[0].get('msg', 'invalid value')}") from None
    setattr(section_obj, field_name, value)
    if section == "display":  # a display preference must survive a restart; a failed write keeps the live change
        tui_display._persist(key, value)
    return {"ok": True, "key": key, "value": value}


#: ``section.field`` keys the generic ``config.set`` path may change at runtime (each value validated against the
#: field's type). Display keys, ``model``, ``reasoning`` and ``yolo`` have their own branches above.
SETTABLE_CONFIG_KEYS = frozenset(
    {
        "display.theme",
        "display.focus_mode",
        "goal.max_turns",
        "goal.gate_max_retries",
        "goal.judge_model",
        "gamify.level",
        "gamify.reduce_motion",
    }
)


async def _config_set_reasoning(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``config.set reasoning``: ``show``/``hide`` toggles the thinking display (saved); a level sets /effort."""
    words = [w for w in str(params.get("value") or "").lower().split() if not w.startswith("--")]
    value = words[0] if words else ""
    if value in ("show", "on", "hide", "off"):
        show = value in ("show", "on")
        server.config.display.show_reasoning = show  # type: ignore[attr-defined]  # DisplayConfig allows extras
        tui_display._persist("display.show_reasoning", show)
        return {"ok": True, "key": "reasoning", "value": "show" if show else "hide"}
    if not value:  # bare /reasoning: report the session's effort
        session = server._session_for(params.get("session_id"))
        return {"ok": True, "key": "reasoning", "value": (session and session.reasoning_effort) or "default"}
    if value not in (*effort_mod.LEVELS, "default"):
        raise _InvalidParams(f"reasoning: expected show, hide or one of {', '.join(effort_mod.LEVELS)}, default")
    live = await _mode_session(server, params)
    live.reasoning_effort = None if value == "default" else value
    if live.reasoning_effort is None:
        live.stored.meta.pop("reasoning_effort", None)
    else:
        live.stored.meta["reasoning_effort"] = live.reasoning_effort
    await server._save_stored(live.stored, session=live)
    live.emit("session.info", live.live_info())
    return {"ok": True, "key": "reasoning", "value": value}


async def _config_set_model(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``config.set model``: value is ``<model-key> [--provider p] [--reasoning <level>] [--session|--global]``.

    ``--global`` also makes the key (and a ``--provider`` pin) the saved default of new sessions (#365);
    ``--reasoning`` sets the session's effort (ignored without a session); ``--provider`` pins the session to that
    provider block like /provider; the other picker flags are ignored. Returns the resolved model id as ``value``
    (not just the key) so the TUI status bar shows the id, not the alias."""
    parts = iter(str(params.get("value") or "").split())
    keys: list[str] = []
    reasoning: str | None = None
    provider: str | None = None
    scope = "session"
    for part in parts:
        if part == "--provider":
            provider = next(parts, None)
        elif part == "--reasoning":
            reasoning = next(parts, "")
        elif part == "--global":
            scope = "default"
        elif not part.startswith("--"):
            keys.append(part)
    if not keys:
        raise _InvalidParams("model key required")
    key = keys[0]
    known = {m for p in server.config.providers for m in p.models} | {server.config.default_model}
    if key not in known:
        raise _InvalidParams(f"unknown model key: {key} (known: {', '.join(sorted(known))})")
    session = _named_session(server, params)
    try:
        effort = tune_cmd.normalize_effort(reasoning, legacy=True) if reasoning is not None and session else None
        req = tune_cmd.TuneRequest(model=key, effort=effort, provider=provider, scope=scope)
        tune_cmd.apply_tune(server, session, req)
    except tune_cmd.TuneError as e:
        raise _InvalidParams(str(e)) from None
    pinned = session.stored.provider if session is not None else (provider or "")
    return {"ok": True, "key": "model", "value": _model_label(server.config, key, pinned)}


async def _setup_status(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider_configured": bool(server.config.providers),
        "ready": bool(server.config.providers),
        "version": build_version(),  # doctor and `k3code update` compare it with `current` to spot a stale daemon
        "background_paused": server.background_paused,  # restart-storm safe mode; doctor warns about it
    }


async def _k3d_ping(server: GatewayServer, params: dict[str, Any]) -> Any:
    """Forward ``k3d.ping`` to the k3d sidecar and return its reply (``{ok: true}``); K3D_UNAVAILABLE without one."""
    return await k3d_client.call("k3d.ping")


async def _k3d_version(server: GatewayServer, params: dict[str, Any]) -> Any:
    """Forward ``k3d.version`` to the k3d sidecar (``{name, version}``); K3D_UNAVAILABLE without a reply."""
    return await k3d_client.call("k3d.version")


async def _system_battery(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """Host battery, power profile and temperature for the TUI status bar (#413).

    Linux sysfs only (no subprocess): ``/sys/class/power_supply/BAT*/capacity`` +
    ``status``, ``/sys/class/thermal/thermal_zone*/temp`` (millidegree C), and the
    platform profile (``/sys/firmware/acpi/platform_profile`` or power-profiles-daemon).
    Missing files mean no battery / no sensor: ``available`` False, never a raise.
    """
    import pathlib

    def _read(path: str) -> str:
        try:
            return pathlib.Path(path).read_text(encoding="utf-8", errors="replace").strip()
        except (OSError, ValueError):
            return ""

    percent: int | None = None
    plugged: bool | None = None
    for bat in (
        sorted(pathlib.Path("/sys/class/power_supply").glob("BAT*"))
        if pathlib.Path("/sys/class/power_supply").is_dir()
        else []
    ):
        cap = _read(str(bat / "capacity"))
        if cap.isdigit():
            percent = max(0, min(100, int(cap)))
            status = _read(str(bat / "status")).lower()
            plugged = status in ("charging", "full") if status else None
            break
    if percent is None:
        return {"available": False}
    temp_c: float | None = None
    for zone in (
        sorted(pathlib.Path("/sys/class/thermal").glob("thermal_zone*"))
        if pathlib.Path("/sys/class/thermal").is_dir()
        else []
    ):
        raw = _read(str(zone / "temp"))
        if raw.lstrip("-").isdigit():
            try:
                temp_c = int(raw) / 1000.0
                break
            except ValueError:
                continue
    profile = _read("/sys/firmware/acpi/platform_profile") or ""
    if not profile:
        # power-profiles-daemon holds the active profile; no daemon means no profile.
        profile = ""
    category = "good" if percent >= 60 else "warn" if percent >= 25 else "bad" if percent >= 10 else "critical"
    out: dict[str, Any] = {"available": True, "category": category, "percent": percent, "plugged": plugged}
    if temp_c is not None:
        out["temp_c"] = round(temp_c, 1)
    if profile:
        out["power_profile"] = profile
    return out


def _session_dir(server: GatewayServer, params: dict[str, Any]) -> Path:
    """The directory completions resolve against: the session's cwd, else the process cwd."""
    try:
        live = server.live.get(params.get("session_id")) if params.get("session_id") else None
        if live is not None and getattr(live.stored, "cwd", ""):
            return Path(live.stored.cwd)
    except Exception:  # noqa: BLE001 - completion must never fail the composer
        pass
    return Path.cwd()


async def _complete_slash(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """Slash-command completion for the composer; ``text`` is the input, starting with ``/``."""
    text = str(params.get("text", ""))
    if not text.startswith("/") or " " in text:
        return {"items": [], "replace_from": 1}
    prefix = text[1:].lower()
    items: list[dict[str, str]] = []
    for name in server.commands.names():
        if name.lower().startswith(prefix):
            cmd = server.commands.get(name)
            items.append(
                {"text": f"/{name}", "display": f"/{name}", "meta": (cmd.help if cmd else "") or "", "kind": "command"}
            )
    try:  # skills are offered too (kind="skill"); best effort
        from k3code.skills import discover

        for sk in discover(_session_dir(server, params), getattr(server.config.skills, "roots", None)):
            if sk.name.lower().startswith(prefix):
                items.append(
                    {"text": f"/{sk.name}", "display": f"/{sk.name}", "meta": sk.description or "", "kind": "skill"}
                )
    except Exception:  # noqa: BLE001 - skills are optional
        pass
    return {"items": items[:50], "replace_from": 1}


async def _complete_suggest(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """Tab suggestions from k3suite: ``{items: [{text, why, kind: "suggest"|"pin"}]}``; any failure is no items."""
    try:
        from k3code.commands.k3suite_cmd import clamp_limit, suggest_items

        cwd = params.get("cwd")
        if not isinstance(cwd, str) or not cwd:
            cwd = str(_session_dir(server, params))
        query = params.get("query")
        query = query if isinstance(query, str) else ""
        return {"items": await suggest_items(cwd, clamp_limit(params.get("limit")), query)}
    except Exception:  # noqa: BLE001 - suggestions must never fail the composer
        return {"items": []}


#: directory entries `complete.path` looks at before it stops reading; the rest of a huge directory is not offered
COMPLETE_PATH_SCAN_CAP = 2000


def _scan_path_matches(directory: Path, stem: str) -> list[tuple[str, bool]]:
    """``(name, is_dir)`` of the entries in ``directory`` that complete ``stem``: at most 50, directories first.

    Blocking; the caller runs it on a worker thread. Reads at most ``COMPLETE_PATH_SCAN_CAP`` entries and sorts
    only the matches."""
    low = stem.lower()
    matches: list[tuple[str, bool]] = []
    with os.scandir(directory) as it:
        for entry in itertools.islice(it, COMPLETE_PATH_SCAN_CAP):
            name = entry.name
            if name.startswith(".") and not stem.startswith("."):
                continue
            if not name.lower().startswith(low):
                continue
            try:
                is_dir = entry.is_dir()
            except OSError:
                is_dir = False
            matches.append((name, is_dir))
    matches.sort(key=lambda m: (not m[1], m[0].lower()))
    return matches[:50]


async def _complete_path(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """Path completion for ``@file`` / ``./x`` words, relative to the session's directory."""
    word = str(params.get("word", ""))
    raw = word.lstrip("@")
    expanded = Path(raw).expanduser()
    directory = expanded if raw.endswith("/") else expanded.parent
    if not directory.is_absolute():
        directory = _session_dir(server, params) / directory
    stem = "" if raw.endswith("/") else expanded.name
    items: list[dict[str, str]] = []
    try:
        matches = await asyncio.to_thread(_scan_path_matches, directory, stem)
    except OSError:
        matches = []
    for name, is_dir in matches:
        shown = raw[: len(raw) - len(stem)] + name + ("/" if is_dir else "")
        items.append(
            {
                "text": ("@" if word.startswith("@") else "") + shown,
                "display": shown,
                "meta": "dir" if is_dir else "file",
                "kind": "path",
            }
        )
    return {"items": items}


async def _browser_manage(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """Inspect, attach to the configured ``browser.cdp_url``, or drop the browser the browser tools use."""
    action = str(params.get("action") or "status").strip().lower()
    if action not in ("status", "connect", "disconnect"):
        raise _InvalidParams(f"browser.manage action must be status, connect or disconnect, not {action!r}")
    url = params.get("url")
    return await server.browser.manage(action, url=str(url) if url else None)


# ── TUI conveniences the Ink UI calls directly (each used to answer "Method not found", shown as "out of sync") ──

#: `!cmd` and `{!cmd}`: the user's own command, so it gets a terminal's timeout, not an agent tool's
USER_SHELL_TIMEOUT_S = 300


async def _shell_exec(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """`!cmd` in the composer and `{!cmd}` inside a prompt: run the user's own command in the session's directory.

    Not sandboxed (the user typed it, as in a terminal), but the hardline rules, including the user's own
    ``permissions.hardline`` patterns, still refuse it."""
    from k3code.permissions import hardline
    from k3code.tools import tool_bash

    command = str(_require(params, "command"))
    session = server._session_for(params.get("session_id"))
    cwd = Path(session.perms.cwd) if session is not None else Path.cwd()
    extra = list(session.perms.hardline_extra) if session is not None else []
    if denied := hardline.check(command, extra):
        return {"code": 126, "stdout": "", "stderr": f"denied by hardline rule: {denied}"}
    res = await tool_bash({"command": command, "timeout": USER_SHELL_TIMEOUT_S}, cwd=cwd)
    code = res.get("exit_code")
    return {
        "code": int(code) if code is not None else 1,
        "stdout": res.get("stdout") or "",
        "stderr": (res.get("stderr") or "") + (res.get("error") or ""),
    }


async def _session_undo(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """/undo and /retry: drop the last user message and everything after it.

    The goal's continuation prompts and the loop's nudges are no user messages here: after an auto-continued (or
    /goal) run, /undo drops the whole run back to the prompt the user sent, as the TUI's transcript does (it never
    showed the continuations). It used to drop only the last continuation turn, so the run's earlier turns stayed in
    the conversation the next prompt (and /retry) went on from. ``removed``: the number of messages dropped.

    The files the dropped turns' write/edit calls changed are rewound too (k3code.checkpoints): when there was any,
    or a shell command ran in them (its changes are not rewound), the result also lists the files and has a ``note``
    to show. /rewind is the same command."""
    session = server._session_for(params.get("session_id"))
    if session is None:
        raise _InvalidParams("no active session")
    if session.turn_in_flight:
        raise _InvalidParams("a turn is running in this session; /undo when it ends")
    messages = list(session.messages)
    users = [i for i, m in enumerate(messages) if m.get("role") == "user" and not is_late_result(m)]
    last_user = users[-1] if users else None
    for i in reversed(users):
        if compaction.is_handoff(messages[i].get("content")):
            break  # the run's own prompt was compacted into this summary: drop only the last turn, as before
        if not is_continuation(messages[i].get("meta")):
            last_user = i
            break
    if last_user is None:
        return {"removed": 0}
    # the turns these messages came from (each turn of an auto-continued run) were rejected: their outcomes are
    # failures, not "finished" (issue #140)
    server.learning.turn_undone(session, last_user)
    # a turn's checkpoints are filed under where its messages start: the first one's with the system prompt
    start = last_user
    while start > 0 and messages[start - 1].get("role") == "system":
        start -= 1
    roots = [str(session.stored.cwd or session.perms.cwd), *session.perms.add_dirs]
    rewind = await asyncio.to_thread(checkpoints.restore, session.session_id, start, roots)
    called = {c.get("name") for m in messages[last_user:] for c in m.get("tool_calls") or []}
    shell, delegated = "bash" in called, "task" in called  # neither's changes on disk are checkpointed
    session.messages = messages[:last_user]
    session.last_prompt_tokens = 0
    await server._save_stored(session.stored, session=session)
    out: dict[str, Any] = {"removed": len(messages) - last_user}
    if rewind or shell or delegated:
        out.update(rewind.report(shell=shell, delegated=delegated))
    return out


async def _session_usage(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """/usage: this session's model calls and tokens (``/stats`` covers every session)."""
    session = server._session_for(params.get("session_id"))
    if session is None:
        return {"calls": 0}
    rows = await server.usage.aggregate_async(by="session", session=session.session_id)
    row = rows[0] if rows else {}
    t_in, t_out = int(row.get("tokens_in") or 0), int(row.get("tokens_out") or 0)
    reported = session.last_prompt_tokens > 0
    used = session.last_prompt_tokens if reported else server._request_tokens(session)
    ctx = _context_fields(used, server._context_max(session))
    policy = server.autocompact_policy(session)
    if ctx:
        ctx["context_estimated"] = not reported
    model = session.stored.model or server.config.default_model
    return {
        "model": model,
        "input": t_in,
        "output": t_out,
        "total": t_in + t_out,
        "calls": int(row.get("calls") or 0),
        # tokens at which this session compacts on its own; null when /autocompact is off
        "autocompact_at": (
            compact_threshold(server.config_for(session), server._active_model(session), policy)
            if policy.enabled
            else None
        ),
        **ctx,
    }


async def _session_status(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """/status: the same view as /settings (model, tiers, providers, permissions, theme)."""
    from k3code.commands.settings_cmd import build_settings_view, render_text

    session = server._session_for(params.get("session_id"))
    return {"output": render_text(build_settings_view(server, session.session_id if session else None))}


async def _settings_get(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``settings.get``: the structured /settings view (plus its text) for the interactive settings panel."""
    from k3code.commands.settings_cmd import build_settings_view, render_text

    session = server._session_for(params.get("session_id"))
    view = build_settings_view(server, session.session_id if session else None)
    return {"settings": view, "output": render_text(view)}


async def _session_save(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """/save: write the session's transcript as JSON into its working directory."""
    session = server._session_for(params.get("session_id"))
    if session is None:
        raise _InvalidParams("no active session")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = Path(session.perms.cwd) / f"k3code-session-{session.session_id[:8]}-{stamp}.json"
    payload = {
        "session_id": session.session_id,
        "title": session.stored.title,
        "model": session.stored.model,
        "messages": list(session.messages),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"file": str(path)}


def recent_asks(session: LiveSession, limit: int | None = None) -> list[dict[str, Any]]:
    """The session's latest permission asks, newest first (the permissions hub's Recent list)."""
    return session.asks.recent(limit)


def _session_cwd(server: GatewayServer, params: dict[str, Any]) -> str | None:
    session = server._session_for(params.get("session_id"))
    return str(session.perms.cwd) if session is not None else None


async def _reload_mcp(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """/reload-mcp: re-read the config and restart the MCP servers (the gateway's `/mcp reload`)."""
    server.apply_file_config(_session_cwd(server, params))
    await server.mcp.reload(
        mcpjson.merged(server.config.mcp.servers, _session_cwd(server, params) or default_project_dir())
    )
    server.refresh_prompts("mcp")
    return {"status": "reloaded"}


async def _reload_env(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """/reload: re-read config.yaml and the key file (~/.config/k3code/env) into the running gateway."""
    from k3code.setup.state import read_env_file

    server.apply_file_config(_session_cwd(server, params))
    server.refresh_prompts("style", "skills", "mcp")  # the config names the skill roots, the style, the servers
    return {"updated": len(read_env_file())}


async def _skills_reload(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """/reload-skills: lists what a fresh scan finds, and the session's prompt names those skills from its next loop
    (its skills index is otherwise the snapshot of its first prompt)."""
    server.refresh_prompts("skills")  # skill files are global: every session, as /mcp reload does for the servers
    res = await server.dispatch_command("skills", "", params.get("session_id"))
    return {"output": str(res.get("message") or res.get("output") or "")}


#: How /help groups the gateway's commands. A command missing here still shows up, under "Other".
HELP_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Session",
        (
            "clear",
            "compact",
            "rename",
            "resume",
            "fork",
            "branch",
            "export",
            "session-export",
            "import",
            "add-dir",
            "stop",
            "unpause",
            "bg",
            "exit",
        ),
    ),
    (
        "Model and settings",
        (
            "tune",
            "model",
            "effort",
            "provider",
            "settings",
            "config",
            "output-style",
            "permissions",
            "update-config",
            "focus",
        ),
    ),
    (
        "Autonomy",
        ("goal", "loop", "jobs", "schedule", "automations", "go", "scope", "proposals", "advisor", "preview", "review"),
    ),
    ("Orchestration", ("ultraplan", "ultracode", "ultraresearch", "artifacts")),
    ("Knowledge", ("memory", "skills", "mcp", "learn", "optimizer", "self-improve")),
    ("System", ("help", "doctor", "update", "stats", "vibe", "debug", "daemon")),
)


async def _commands_catalog(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """The command list the TUI's /help shows and its slash completion resolves aliases against.

    Without it ``/help`` listed only the TUI's own commands, and `/goal`, `/loop`, `/review`, ... were
    undiscoverable."""
    from k3code import skills as skills_mod
    from k3code.commands._util import session_cwd

    registry = server.commands
    defs = {name: registry.get(name) for name in registry.names()}
    pair = {name: [f"/{name}", (cmd.help.splitlines()[0] if cmd and cmd.help else "")] for name, cmd in defs.items()}
    canon: dict[str, str] = {}
    for name, cmd in defs.items():
        canon[f"/{name}"] = f"/{name}"
        for alias in cmd.aliases if cmd else []:
            canon[f"/{alias}"] = f"/{name}"
    grouped: set[str] = set()
    categories: list[dict[str, Any]] = []
    for title, names in HELP_GROUPS:
        rows = [pair[n] for n in names if n in pair]
        grouped.update(n for n in names if n in pair)
        if rows:
            categories.append({"name": title, "pairs": rows})
    if rest := [pair[n] for n in pair if n not in grouped]:
        categories.append({"name": "Other", "pairs": rest})
    skills = skills_mod.discover(session_cwd(server, params.get("session_id")), list(server.config.skills.roots))
    return {
        "pairs": list(pair.values()),
        "canon": canon,
        "categories": categories,
        "skill_count": len(skills),
        "sub": {},
    }


async def _gamify_snapshot(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """``gamify.snapshot``: level, XP, streak, quick wins, achievements and the focus timer; also fires any due
    focus check-in as a ``gamify.event``."""
    server.gamify.tick(str(params.get("session_id") or ""))
    return server.gamify.snapshot()


async def _delegation_status(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    from k3code.subagents.runner import MAX_DEPTH

    return {
        "paused": server.subagents.paused,
        "max_spawn_depth": MAX_DEPTH,
        # the limit the session's `task` children run under (fan-out's own cap is bounded the same way)
        "max_concurrent_children": server.subagents.task_limit(),
    }


async def _delegation_pause(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """`p` in the agents overlay, `/agents pause|resume`: stop or allow new sub-agents (running ones finish)."""
    server.subagents.paused = bool(params.get("paused", not server.subagents.paused))
    return {"paused": server.subagents.paused}


async def _subagent_steer(server: GatewayServer, params: dict[str, Any]) -> dict[str, Any]:
    """`e` in the agents overlay: a message the running child reads before its next model call."""
    sub_id = str(_require(params, "subagent_id"))
    text = str(_require(params, "text")).strip()
    handle = server.subagents.handles.get(sub_id)
    if handle is None or handle.status != "running":
        return {"status": "not_queued", "message": "that agent is not running"}
    handle.steer_queue.append(text)
    return {"status": "queued"}


_HANDLERS: dict[str, Any] = {
    "session.create": _session_create,
    "session.list": _session_list,
    "session.active_list": _session_active_list,
    "session.resume": _session_resume,
    "session.activate": _session_activate,
    "session.close": _session_close,
    "session.delete": _session_delete,
    "session.archive": _session_archive,
    "session.archive_decline": _session_archive_decline,
    "session.archive_suggestions": _session_archive_suggestions,
    "session.title": _session_title,
    "session.interrupt": _session_interrupt,
    "session.pause": _session_pause,
    "session.steer": _session_steer,
    "session.control.read": _session_control_read,
    "session.control": _session_control,
    "session.workspace.move": _session_workspace_move,
    "session.branch_stored": None,  # filled below (needs create+copy)
    "session.most_recent": _session_most_recent,
    "session.events.since": _session_events_since,
    "session.events.stats": _session_events_stats,
    "session.mode.cycle": _session_mode_cycle,
    "session.mode.set": _session_mode_set,
    "prompt.submit": _prompt_submit,
    "prompt.background": _prompt_background,
    "subagent.list": _subagent_list,
    "subagent.interrupt": _subagent_interrupt,
    "subagent.tail": _subagent_tail,
    "clipboard.paste": _clipboard_paste,
    "paste.collapse": _paste_collapse,
    "process.list": _process_list,
    "image.attach": _image_attach,
    "image.attach_bytes": _image_attach,
    "image.detach": _image_detach,
    "file.attach": _image_attach,
    "pdf.attach": _image_attach,
    "input.detect_drop": _input_detect_drop,
    "command.dispatch": _command_dispatch,
    "slash.exec": _slash_exec,
    "complete.slash": _complete_slash,
    "complete.suggest": _complete_suggest,
    "complete.path": _complete_path,
    "model.options": _model_options,
    "tune.get": _tune_get,
    "permissions.get": _permissions_get,
    "permissions.snapshot": _permissions_snapshot,
    "permissions.set": _permissions_set,
    "permissions.remove": _permissions_remove,
    "permissions.retry": _permissions_retry,
    "mcp.list": _mcp_list,
    "mcp.set": _mcp_set,
    "mcp.reload": _mcp_reload,
    "settings.get": _settings_get,
    "tune.set": _tune_set,
    "model.save_key": _model_save_key,
    "model.disconnect": _model_disconnect,
    "provider.presets": _provider_presets,
    "provider.probe": _provider_probe,
    "provider.add": _provider_add,
    "provider.get": _provider_get,
    "provider.edit": _provider_edit,
    "provider.key": _provider_key,
    "provider.models": _provider_models,
    "config.get": _config_get,
    "config.set": _config_set,
    "setup.status": _setup_status,
    "system.battery": _system_battery,
    "k3d.ping": _k3d_ping,
    "k3d.version": _k3d_version,
    "browser.manage": _browser_manage,
    "commands.catalog": _commands_catalog,
    "shell.exec": _shell_exec,
    "session.undo": _session_undo,
    "session.usage": _session_usage,
    "session.status": _session_status,
    "session.save": _session_save,
    "reload.mcp": _reload_mcp,
    "reload.env": _reload_env,
    "skills.reload": _skills_reload,
    "delegation.status": _delegation_status,
    "gamify.snapshot": _gamify_snapshot,
    "delegation.pause": _delegation_pause,
    "subagent.steer": _subagent_steer,
}

_HANDLERS["session.branch_stored"] = _session_resume  # M1: fork == resume the source


LOOP_LAG_ENV = "K3CODE_LOOP_LAG_LOG"
LOOP_LAG_TICK_S = 0.01
LOOP_LAG_MIN_S = 0.05


async def _loop_lag_heartbeat(tick: float, threshold: float) -> None:
    loop = asyncio.get_running_loop()
    expected = loop.time() + tick
    while True:
        await asyncio.sleep(tick)
        now = loop.time()
        late = now - expected
        if late >= threshold:
            logger.warning("loop-lag: event loop blocked %.0f ms", late * 1000)
        expected = now + tick


def start_loop_lag_log() -> asyncio.Task[None] | None:
    """Opt-in (``K3CODE_LOOP_LAG_LOG=1``): log a ``loop-lag:`` line each time the event loop is blocked 50 ms or more.

    A 10 ms heartbeat measures its own lateness, so any synchronous sqlite/file/subprocess call in a handler shows."""
    if os.environ.get(LOOP_LAG_ENV, "").strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    return asyncio.get_running_loop().create_task(
        _loop_lag_heartbeat(LOOP_LAG_TICK_S, LOOP_LAG_MIN_S), name="k3-loop-lag"
    )


async def main() -> None:
    """Entry point for ``k3code gateway --stdio``."""
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    server = GatewayServer()
    lag_task = start_loop_lag_log()
    try:
        await server.serve()
    finally:
        if lag_task is not None:
            lag_task.cancel()
        await server.close()
