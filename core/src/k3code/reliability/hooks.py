"""Reliability hooks: glue between the agent loop and the reliability layer.

The loop holds one :class:`Reliability` bundle; every hook is off when the
bundle says so, cheap (no disk, no extra network), and marked in the loop code
with an ``M2:`` comment. NetWatch polling is only started when the entry point
opted in (``reliability.start()`` in the CLI); everything else works without it.

Events are forwarded through the same ``on_event`` callback the loop already
has, using the ``reliability.*`` / ``net.state`` kinds from
:mod:`k3code.reliability.events`.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from k3code.paths import ensure_private_dir, private_file
from k3code.providers.types import Message, StreamEvent, ToolCall, ToolSpec
from k3code.reliability import events as ev
from k3code.reliability.events import EventEmitter
from k3code.reliability.governor import DAY_LEDGER, Budget, BudgetExceeded, DiskGuardFull, Governor, GovernorConfig
from k3code.reliability.journal import ToolJournal, interrupted_result
from k3code.reliability.loopguard import GuardOutcome, LoopGuard, Verdict
from k3code.reliability.netwatch import NetState, NetWatch, NetWatchConfig
from k3code.reliability.persistent_retry import CancelToken, PersistentRetry, RetryConfig

logger = logging.getLogger(__name__)


@dataclass
class ReliabilityFlags:
    """Per-hook switches; all on by default when a Reliability bundle is built."""

    netwatch: bool = True
    persistent_retry: bool = True
    journal: bool = True
    loop_guard: bool = True
    budget_guard: bool = True


@dataclass
class ReliabilitySettings:
    """Config-file shape for the reliability layer."""

    enabled: bool = True
    flags: ReliabilityFlags = field(default_factory=ReliabilityFlags)
    max_wait: float | None = None  # persistent-retry total wait bound; None = forever
    max_park_seconds: float = 600.0  # park ladder cap (RetryConfig.park_max)
    retry_forever: bool = False  # never abort a run on transient/infra errors (park + retry forever)
    # Optional session budget caps, enforced from router usage reports.
    session_tokens: int | None = None
    session_usd: float | None = None
    day_tokens: int | None = None
    day_usd: float | None = None
    # Raw NetWatchConfig overrides (e.g. http_probe_url/tcp_probe_host/tcp_probe_port)
    # so chaos tooling can point the generic internet probe at a local proxy
    # instead of the real internet. Empty means NetWatchConfig defaults.
    netwatch: dict[str, Any] = field(default_factory=dict)
    # LoopGuard run-level thresholds (deny_stop, wander_note, wander_stop, wander_recoveries, cut_note, cut_stop); 0
    # turns one off.
    # Empty means the LoopGuard defaults.
    loop_limits: dict[str, Any] = field(default_factory=dict)
    # Price per model for the USD budgets, the shape of learning.optimizer.prices:
    # {model: {in: USD per 1M input tokens, out: ..., cache_read: ...}}. Empty: every model costs the flat rate.
    prices: dict[str, Any] = field(default_factory=dict)


#: LoopGuard fields ``reliability.loop_limits`` may set: only the run-level ones, where 0 means off (on the older
#: repeat counts, 0 would fire on every call)
LOOP_LIMIT_KEYS = frozenset({"deny_stop", "wander_note", "wander_stop", "wander_recoveries", "cut_note", "cut_stop"})


def loop_guard_from(limits: dict[str, Any] | None) -> LoopGuard:
    """A LoopGuard with ``limits`` applied: whole numbers >= 0 for known keys; anything else is logged and skipped."""
    kwargs: dict[str, int] = {}
    for key, value in (limits or {}).items():
        if key not in LOOP_LIMIT_KEYS or isinstance(value, bool) or not isinstance(value, int) or value < 0:
            logger.warning("reliability.loop_limits: ignoring %s=%r (known: %s)", key, value, sorted(LOOP_LIMIT_KEYS))
            continue
        kwargs[key] = value
    return LoopGuard(**kwargs)


class Reliability:
    """One bundle of all reliability hooks for an agent loop.

    Construct with :meth:`disabled` for unit tests, or :meth:`from_settings`
    in the CLI/REPL entry points. :meth:`start` begins NetWatch polling (with
    provider endpoints registered from the router chain); :meth:`stop` ends it.
    """

    def __init__(
        self,
        *,
        flags: ReliabilityFlags | None = None,
        session: str = "default",
        home: Path | None = None,
        cancel_token: CancelToken | None = None,
        max_wait: float | None = None,
        max_park_seconds: float | None = None,
        retry_forever: bool = False,
        netwatch_config: dict[str, Any] | None = None,
        netwatch: NetWatch | None = None,
        loop_limits: dict[str, Any] | None = None,
        prices: dict[str, Any] | None = None,
    ) -> None:
        self.flags = flags or ReliabilityFlags()
        self.session = session
        self.home = home
        self.events = EventEmitter()
        self.cancel_token = cancel_token or CancelToken()
        # #109: one NetWatch per gateway process, shared by every session's bundle (passed in as ``netwatch``), so
        # there is one monitor loop and one nmcli poll for the whole daemon instead of a pair per session. Without a
        # shared one (headless, tests, an automation bundle) the bundle owns its own; either way it is refcounted
        # (acquire/release) so the loops run only while at least one bundle has it started.
        if not self.flags.netwatch:
            self.netwatch = None
        else:
            self.netwatch = netwatch if netwatch is not None else NetWatch(NetWatchConfig(**(netwatch_config or {})))
        self.retry_config = RetryConfig(max_wait=None if retry_forever else max_wait, retry_forever=retry_forever)
        if max_park_seconds is not None:  # reliability.max_park_seconds used to be read and then dropped
            self.retry_config.park_max = float(max_park_seconds)
        self.governor = (
            Governor(GovernorConfig(prices=dict(prices or {})), events=self.events, day_ledger=DAY_LEDGER)
            if self.flags.budget_guard
            else None
        )
        self.loop_guard = loop_guard_from(loop_limits) if self.flags.loop_guard else None
        self.journal: ToolJournal | None = None  # opened lazily in _open_journal
        self.retry: PersistentRetry | None = None  # built in attach_router
        self.unattended = False  # see set_unattended
        self._started = False
        # what the transcript file holds: these messages (by identity, in order) in this many bytes; see save_transcript
        self._saved: list[Message] = []
        self._saved_bytes = -1

    # ── construction ──

    @classmethod
    def disabled(cls) -> Reliability:
        """All hooks off (unit-test seam)."""
        return cls(flags=ReliabilityFlags(False, False, False, False, False))

    @classmethod
    def from_settings(
        cls,
        settings: ReliabilitySettings | None,
        *,
        session: str = "default",
        home: Path | None = None,
        netwatch: NetWatch | None = None,
    ) -> Reliability:
        """Build from config; settings=None means "reliability on, all defaults". ``netwatch`` shares one instance
        across the process (the gateway passes its own; headless/tests/automation leave it None and own one)."""
        if settings is not None and not settings.enabled:
            return cls.disabled()
        r = cls(
            flags=settings.flags if settings else ReliabilityFlags(),
            session=session,
            home=home,
            max_wait=settings.max_wait if settings else None,
            max_park_seconds=settings.max_park_seconds if settings else None,
            retry_forever=settings.retry_forever if settings else False,
            netwatch_config=settings.netwatch if settings else None,
            netwatch=netwatch,
            loop_limits=settings.loop_limits if settings else None,
            prices=settings.prices if settings else None,
        )
        if settings and r.governor is not None:
            if settings.session_tokens is not None or settings.session_usd is not None:
                r.governor.add_budget(Budget(scope="session", tokens=settings.session_tokens, usd=settings.session_usd))
            if settings.day_tokens is not None or settings.day_usd is not None:
                r.governor.add_budget(Budget(scope="day", tokens=settings.day_tokens, usd=settings.day_usd))
        return r

    # ── lifecycle ──

    def attach_router(self, router: Any) -> None:
        """Build the persistent-retry wrapper around the live router (once per router)."""
        if self.retry is not None and self.retry.router is router:
            return
        if self.flags.persistent_retry:
            self.retry = PersistentRetry(
                router,
                self.netwatch,
                config=self.retry_config,
                events=self.events,
                cancel_token=self.cancel_token,
            )
            self.retry.unattended = self.unattended
            self.retry_config = self.retry.config

    def set_unattended(self, flag: bool) -> None:
        """Unattended runs (background, goals, loops) park on provider exhaustion; interactive turns fail fast."""
        self.unattended = bool(flag)
        if self.retry is not None:
            self.retry.unattended = self.unattended

    async def start(self) -> None:
        """Begin NetWatch polling (providers should already be registered). With a shared NetWatch this adds a
        reference (the first one starts the loops) and subscribes this bundle's forwarder; later bundles reuse the
        running loops."""
        if self.netwatch is not None and not self._started:
            self._forward_net_states()
            await self.netwatch.acquire()
            self._started = True

    async def stop(self) -> None:
        if self.netwatch is not None and self._started:
            self.netwatch.unsubscribe(self._on_net_change)  # leave the shared instance; another bundle may hold it
            await self.netwatch.release()
            self._started = False
        if self.journal is not None:
            self.journal.close()
            self.journal = None

    def register_providers(self, chain: Any) -> None:
        """Register each router chain entry's base URL with NetWatch."""
        if self.netwatch is None:
            return
        for entry in chain or []:
            name = getattr(entry, "provider_name", None) or getattr(entry, "name", None)
            base_url = getattr(entry, "base_url", None)
            if name and base_url:
                self.netwatch.add_provider(str(name), str(base_url))

    # ── stream wrapper (M2: persistent retry) ──

    def stream(
        self,
        router: Any,
        messages: list[Message],
        tools: list[ToolSpec],
        *,
        model: str | None = None,
        max_tokens: int = 8192,
        temperature: float | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Route the stream through PersistentRetry when enabled, else straight through."""
        if self.flags.persistent_retry and self.retry is not None:
            return self.retry.stream(messages, tools, model=model, max_tokens=max_tokens, temperature=temperature)
        return router.stream(messages, tools, model=model, max_tokens=max_tokens, temperature=temperature)

    # ── tool hooks (M2: journal + loop guard) ──

    def begin_turn(self, *, fresh: bool = True) -> None:
        """Start a fresh run: clear a previous ``/stop`` and judge loop-guard repetition only *within* one run.

        ``/stop`` sets the cancel token; the bundle (and its token) lives as long as the session, so without the
        reset every later turn of that session was refused as "interrupted" without a single model call.

        The bundle lives as long as the session, so without this an identical reply in two
        separate turns (a ``/loop`` tick that answers "nothing changed" twice) counted as a
        doom loop and escalated a cheap background turn to the main tier.

        ``fresh=False`` (a goal's continuation turn) keeps the guard's run-level counts (refusals, calls without
        progress, cut-off streak): each continuation used to start them at zero, so a goal could wander for ever.
        """
        self.cancel_token.reset()
        if self.loop_guard is not None:
            self.loop_guard.reset(run=fresh)

    def observe_tool_request(self, call: ToolCall) -> GuardOutcome | None:
        """Loop-guard check for a pending tool call (None when the guard is off)."""
        if self.loop_guard is None:
            return None
        outcome = self.loop_guard.observe_tool_call(call.name, call.arguments)
        self._emit_guard(outcome)
        return outcome

    def observe_tool_result(
        self,
        call: ToolCall,
        failure: str | None,
        describe: str = "",
        *,
        changed: str | None = None,
        edited: Sequence[str] = (),
        output: str = "",
        counted: bool = True,
    ) -> GuardOutcome | None:
        """Loop-guard check for a finished tool call (``failure``: its error signature, None on success; ``changed``:
        the file a write/edit changed; ``edited``: those bash changed; ``output``: a successful result's text;
        ``counted``: False for a call of the step that already got a checkpoint request)."""
        if self.loop_guard is None:
            return None
        outcome = self.loop_guard.observe_tool_result(
            call.name, call.arguments, failure, describe, changed=changed, edited=edited, output=output, counted=counted
        )
        self._emit_guard(outcome)
        return outcome

    def note_delivered(self, outcome: GuardOutcome) -> None:
        """Tell the loop guard a NOTE reached the model (see ``LoopGuard.delivered``)."""
        if self.loop_guard is not None:
            self.loop_guard.delivered(outcome)

    def observe_denial(self, reason: str) -> GuardOutcome | None:
        """Loop-guard check for a call the permission policy refused."""
        if self.loop_guard is None:
            return None
        outcome = self.loop_guard.observe_denial(reason)
        self._emit_guard(outcome)
        return outcome

    def observe_cut(self, cut: bool) -> GuardOutcome | None:
        """Loop-guard check for a model reply (``cut``: it stopped at max_tokens)."""
        if self.loop_guard is None:
            return None
        outcome = self.loop_guard.observe_cut(cut)
        self._emit_guard(outcome)
        return outcome

    def observe_assistant(self, content: str | None) -> GuardOutcome | None:
        """Loop-guard check for an assistant message without tool calls."""
        if self.loop_guard is None:
            return None
        outcome = self.loop_guard.observe_message(content)
        self._emit_guard(outcome)
        return outcome

    def _emit_guard(self, outcome: GuardOutcome) -> None:
        if outcome.verdict in (Verdict.NOTE, Verdict.RECOVER):
            self.events.emit(ev.LOOP_NOTE_INJECTED, detail=outcome.key)
        elif outcome.verdict is Verdict.STOP:
            # the client shows this as the error: a bare "wander:" told the user neither why nor how to go on
            detail = outcome.note if outcome.key == "wander:" else outcome.key
            self.events.emit(ev.LOOP_DETECTED, detail=detail)
            self.events.emit(ev.NEEDS_INPUT, detail="loop guard stopped the turn")

    def journal_intent(self, call: ToolCall, *, side_effect: bool) -> None:
        """M2: fsync an intent record before the tool runs."""
        if not self.flags.journal:
            return
        journal = self._open_journal()
        if journal is not None:
            journal.record_intent(call.id, call.name, call.arguments, side_effect)

    def journal_done(self, call_id: str, result: Any) -> None:
        """M2: record a completion digest after the tool runs."""
        if self.journal is not None:
            self.journal.record_done(call_id, result)

    # ── transcript persistence (resume after a crash) ──

    def _transcript_path(self) -> Path | None:
        if self.home is None:
            return None
        return self.home / "journal" / f"{self.session}.messages.json"

    def save_transcript(self, messages: list[Message]) -> None:
        """M2: persist the conversation so a crashed run can resume.

        One JSON line per message. The loop saves after every step and tool result, so a save appends only the
        messages added since the last one: rewriting the whole conversation each time cost O(steps × transcript)
        on the event loop (#72). The file is rewritten (tmp + replace) only when it no longer holds a prefix of
        ``messages``: another list (a resume, another loop on this session) or a file changed or gone underneath."""
        path = self._transcript_path()
        if path is None or not self.flags.journal:
            return
        saved, size = self._saved, self._saved_bytes
        self._saved, self._saved_bytes = [], -1  # what the file holds is unknown until this save succeeds
        try:
            # the whole conversation, tool output included: 0700/0600 whatever the umask (saved before any tool
            # call opens the journal, so it cannot rely on ToolJournal for the directory's mode)
            ensure_private_dir(path.parent)
            if (
                len(saved) <= len(messages)
                and all(a is b for a, b in zip(saved, messages, strict=False))
                and path.exists()
                and path.stat().st_size == size
            ):
                with path.open("ab") as fh:
                    fh.write(_transcript_lines(messages[len(saved) :]))
                    size = fh.tell()
            else:
                data = _transcript_lines(messages)
                tmp = path.with_suffix(".tmp")
                private_file(tmp).write_bytes(data)  # write_bytes truncates and keeps the 0600 mode
                os.replace(tmp, path)
                size = len(data)
            self._saved, self._saved_bytes = list(messages), size
        except OSError as e:
            logger.debug("transcript not saved (%s)", e)

    def clear_transcript(self) -> None:
        """A turn that ended cleanly has nothing left to resume: the session store holds the conversation."""
        path = self._transcript_path()
        if path is None:
            return
        with contextlib.suppress(OSError):
            path.unlink()

    def load_transcript(self) -> list[Message] | None:
        path = self._transcript_path()
        if path is None or not path.exists():
            return None
        try:
            raw: list[Any] = []
            lines = path.read_text(encoding="utf-8").split("\n")
            for i, line in enumerate(lines):
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    if i == len(lines) - 1:
                        break  # a crash cut the last append short: resume from the messages before it
                    raise
                if isinstance(rec, list):  # the whole transcript as one JSON array, as saved before it was appended to
                    raw.extend(rec)
                else:
                    raw.append(rec)
            return [
                Message(
                    role=d["role"],
                    content=d.get("content"),
                    tool_call_id=d.get("tool_call_id"),
                    name=d.get("name"),
                    tool_calls=[
                        ToolCall(
                            id=c["id"], name=c["name"], arguments=c["arguments"], raw_arguments=c.get("raw_arguments")
                        )
                        for c in d.get("tool_calls", [])
                    ],
                    meta=d.get("meta") if isinstance(d.get("meta"), dict) else None,
                )
                for d in raw
            ]
        except (OSError, ValueError, KeyError):
            return None

    def interrupted_for(self, call: ToolCall) -> dict[str, Any] | None:
        """INTERRUPTED result if this call has an intent without done and is side-effecting."""
        journal = self._open_journal()
        if journal is None:
            return None
        for pending in journal.resume_plan():
            if pending.id == call.id and pending.side_effect:
                self.events.emit(ev.INTERRUPTED_TOOL, detail=f"{pending.tool} ({pending.id})")
                return interrupted_result(pending.tool)
        return None

    def _open_journal(self) -> ToolJournal | None:
        if self.journal is None and self.home is not None:
            try:
                self.journal = ToolJournal(self.home, self.session)
            except OSError as e:
                logger.debug("journal unavailable (%s); continuing without it", e)
                return None
        return self.journal

    # ── budget hooks (M2: governor) ──

    def record_usage(self, usage: Any, model: str | None = None) -> None:
        """Apply a usage report (done event → usage → governor)."""
        if self.governor is None or usage is None:
            return
        try:
            p = int(getattr(usage, "prompt_tokens", 0) or 0)
            c = int(getattr(usage, "completion_tokens", 0) or 0)
            cached = int(getattr(usage, "cache_read_tokens", 0) or 0)
            self.governor.record_usage(p, c, usd=getattr(usage, "cost_usd", None), model=model, cached_tokens=cached)
        except (TypeError, ValueError):
            logger.debug("ignoring malformed usage report: %r", usage)

    def check_budgets(self) -> BudgetExceeded | None:
        """M2: report the first violated budget (emits reliability.budget_exceeded)."""
        if self.governor is None:
            return None
        err = self.governor.check_budgets()
        if err is not None:
            self.events.emit(ev.BUDGET_EXCEEDED, detail=str(err), scope=err.scope, budget_kind=err.kind)
        return err

    def check_disk(self) -> DiskGuardFull | None:
        """M2: report the disk guard trip before starting new work."""
        if self.governor is None:
            return None
        return self.governor.disk_stop()

    # ── resume ──

    def pending_tool_results(self) -> list[tuple[ToolCall, dict[str, Any]]]:
        """M2: crash-resume plan — pure intents for re-run, INTERRUPTED for side effects.

        Returns (call, synthesized-or-empty) pairs; the caller re-runs pure
        intents verbatim and injects the synthesized INTERRUPTED result for
        side-effectful ones (never re-runs them).
        """
        journal = self._open_journal()
        if journal is None:
            return []
        out: list[tuple[ToolCall, dict[str, Any]]] = []
        for pending in journal.resume_plan():
            call = ToolCall(id=pending.id, name=pending.tool, arguments=pending.args)
            if pending.side_effect:
                self.events.emit(ev.INTERRUPTED_TOOL, detail=f"{pending.tool} ({pending.id})")
                res: dict[str, Any] = interrupted_result(pending.tool)
            else:
                res = {}
            out.append((call, res))
        return out

    # ── internals ──

    def _forward_net_states(self) -> None:
        """Subscribe this bundle's forwarder to the (shared) NetWatch, exactly once per started interval. stop()
        unsubscribes it again, so an idle-sweep re-arm re-subscribes and a connectivity change still reaches this
        session's clients once, never N times (the subscriber used to stack on every re-arm)."""
        assert self.netwatch is not None
        self.netwatch.unsubscribe(self._on_net_change)  # drop a stale copy before re-adding: deliver once, not twice
        self.netwatch.subscribe(self._on_net_change)

    def _on_net_change(self, old: NetState, new: NetState) -> None:
        self.events.emit(ev.NET_STATE, detail=f"{old.value} -> {new.value}", old=old.value, new=new.value)

    def cancel(self) -> None:
        """Abort any paused/parked wait (wired to /stop)."""
        self.cancel_token.cancel()

    @property
    def needs_input(self) -> bool:
        """True when the loop guard stopped a turn waiting for user input."""
        return self.loop_guard is not None and self.loop_guard.needs_input


def reliability_settings(config: Any) -> ReliabilitySettings:
    """Parse ``config.reliability`` (a dict shaped like ReliabilitySettings) into a settings object."""
    raw = dict(getattr(config, "reliability", None) or {})
    flags_raw = raw.pop("flags", None)
    flags = ReliabilityFlags(**flags_raw) if isinstance(flags_raw, dict) else None
    known = {
        "enabled",
        "max_wait",
        "max_park_seconds",
        "retry_forever",
        "session_tokens",
        "session_usd",
        "day_tokens",
        "day_usd",
        "netwatch",
        "loop_limits",
        "prices",
    }
    settings = ReliabilitySettings(flags=flags) if flags else ReliabilitySettings()
    for key in known & set(raw):
        setattr(settings, key, raw[key])
    return settings


def build_reliability(
    config: Any, session: str, home: Path | None = None, *, netwatch: NetWatch | None = None
) -> Reliability:
    """Build the reliability bundle from ``config.reliability``; ``netwatch`` shares one instance across the process
    (see :meth:`Reliability.from_settings`)."""
    return Reliability.from_settings(reliability_settings(config), session=session, home=home, netwatch=netwatch)


def shared_netwatch(config: Any) -> NetWatch | None:
    """A NetWatch built from ``config.reliability`` for the whole process to share, or None when netwatch is off. Its
    probe knobs come from ``reliability.netwatch``; sessions subscribe/unsubscribe and it is refcounted."""
    settings = reliability_settings(config)
    if not settings.enabled or not settings.flags.netwatch:
        return None
    return NetWatch(NetWatchConfig(**(settings.netwatch or {})))


def _transcript_lines(messages: list[Message]) -> bytes:
    """``messages`` as transcript lines: one JSON object per message (see :meth:`Reliability.save_transcript`)."""
    return "".join(
        json.dumps(
            {
                "role": m.role,
                "content": m.content,
                "tool_call_id": m.tool_call_id,
                "name": m.name,
                "tool_calls": [
                    {"id": c.id, "name": c.name, "arguments": c.arguments, "raw_arguments": c.raw_arguments}
                    for c in m.tool_calls
                ],
                **({"meta": m.meta} if m.meta else {}),
            }
        )
        + "\n"
        for m in messages
    ).encode()
