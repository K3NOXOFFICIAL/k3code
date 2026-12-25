"""CLI entry point: headless -p and minimal REPL."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import selectors
import shlex
import sys
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import click

if TYPE_CHECKING:  # annotations only: the engine is imported inside the functions, so --version and --help stay cheap
    from k3code.permissions import PermissionMode
    from k3code.reliability import Reliability
    from k3code.router import RouterEvent

# WARNING by default: at INFO, httpx request lines and "Turn N/20" were interleaved with the answer of every `-p` run.
# The gateway and the daemon set their own level (force=True) because this runs first, at import.
logging.basicConfig(level=os.environ.get("K3CODE_LOG_LEVEL", "WARNING").upper(), format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

#: the journal/transcript name of a headless run that was given no ``--session``
HEADLESS_SESSION = "headless"


def _resolve_model_specs(config: Any) -> list[str | list[str]]:
    """Pick each provider's configured model(s) for ``config.default_model``.

    ``provider.models`` maps keys (e.g. "default", "cheap") to a model id or a
    per-provider fallback list; this resolves the active key (falling back to
    "default", then any entry) into the ``models`` argument ``build_chain()``
    expects.
    """
    key = config.default_model
    resolved: list[str | list[str]] = []
    for p in config.providers:
        spec = p.models.get(key)
        if spec is None:
            spec = p.models.get("default")
        if spec is None:
            spec = next(iter(p.models.values()), "")
        resolved.append(spec)
    return resolved


def _use_model_key(config: Any, key: str) -> str | None:
    """Make ``key`` (``-m``, REPL ``/model``) the active model key; returns an error message for an unknown key.

    A key ("cheap") used to go to the router as the literal model id, so the provider got model "cheap".
    """
    known = {m for p in config.providers for m in p.models} | {config.default_model}
    if key not in known:
        return f"unknown model key: {key} (known: {', '.join(sorted(known))})"
    config.default_model = key
    return None


def _cooldown_path() -> Path:
    from k3code.config import _current_home

    return _current_home() / "cooldowns.json"


#: Reliability waits a ``-p`` or REPL run reports on stderr: the INFO log line was invisible at the default level, so
#: a run that paused or parked looked hung (#108).
_WAIT_NOTICES = {
    "reliability.paused": "paused",
    "reliability.parked": "parked",
    "reliability.resumed": "resumed",
    "reliability.unparked": "unparked",
    "reliability.gave_up": "gave up",
}


def _print_event(event: RouterEvent) -> None:
    if event.kind == "router.attempt":
        logger.debug("Attempt %d: %s/%s", event.attempt, event.provider, event.model)
    elif event.kind == "router.failover":
        logger.info("Failover: %s/%s (reason: %s) — %s", event.provider, event.model, event.reason, event.detail)
    elif event.kind == "router.exhausted":
        logger.warning("Chain exhausted: %s", event.detail)
    elif (word := _WAIT_NOTICES.get(event.kind)) is not None:
        data = getattr(event, "data", None) or {}  # a ReliabilityEvent
        line = f"[k3code] {word}: {event.detail}"
        if event.kind == "reliability.parked" and "delay" in data:
            line += f"; next try in {data['delay']:.0f}s"
        elif event.kind == "reliability.gave_up":
            line += " (--max-wait or reliability.max_wait sets the limit)"
        sys.stderr.write(line + "\n")
    elif event.kind.startswith(("reliability.", "net.state")):
        # M2: reliability events surface as info lines.
        logger.info("%s %s", event.kind, event.detail)


def _warn_unsandboxed(mode: str) -> None:
    """An auto/yolo run whose bash has no sandbox here (bwrap unusable): said once on stderr, not only in the log."""
    what = (
        "yolo mode runs every command on this machine"
        if mode == "yolo"
        else "auto mode refuses each command it would have run in the sandbox (nobody can approve it here)"
    )
    sys.stderr.write(
        "[k3code] no sandbox: bubblewrap is unusable here, or the session's root is your home directory or above, "
        f"so {what}; see k3code doctor\n"
    )


def _warn_home_started() -> None:
    """A run whose cwd is $HOME: said once on stderr (see AgentLoop._tell_home_started)."""
    sys.stderr.write(
        "[k3code] k3code started in your home directory: no sandbox here (auto asks before each command, yolo runs"
        " them all). Start it inside a project for full auto mode\n"
    )


def _build_reliability(config: Any, session: str) -> Reliability:
    """M2: build the reliability bundle from the config's reliability dict."""
    from k3code.paths import home as k3code_home
    from k3code.reliability import build_reliability

    return build_reliability(config, session=session, home=k3code_home())


#: How long a ``-p`` run waits for a provider (paused offline, or parked with every provider down) before it gives up.
HEADLESS_MAX_WAIT = 300.0


def _headless_max_wait(flag: float | None, config: Any) -> float | None:
    """The wait bound of a headless run: ``--max-wait``, else ``reliability.max_wait`` when the config sets the key,
    else 5 minutes; 0 (or a null config value) waits for ever, the ``max_turns: 0`` idiom. Waiting for ever used to
    be the only behaviour, so a cron job whose provider was down hung until something killed it (#108)."""
    if flag is None:
        raw = getattr(config, "reliability", None) or {}
        flag = raw.get("max_wait", HEADLESS_MAX_WAIT)
    if flag is None:
        return None
    return float(flag) or None


def _gave_up_result(exc: Exception, event: dict[str, Any], cause: str) -> dict[str, Any]:
    """The result of a run that waited its bound out; ``main`` exits 75 (EX_TEMPFAIL) on it, so a scheduler retries."""
    waited = float(event.get("waited") or 0)
    return {
        "error": "gave_up",
        "message": f"gave up after {waited:.0f}s waiting for a provider: {exc}",
        "waited": waited,
        "cause": cause,
    }


async def _reap_jobs(session: str) -> None:
    """Kill the run's background bash jobs: their process groups (start_new_session) would outlive the CLI."""
    from k3code.tools import jobs

    with contextlib.suppress(Exception):
        await jobs.reap(session)


async def _run_headless(
    prompt: str,
    *,
    model: str | None,
    permission_mode: PermissionMode,
    config: Any,
    json_output: bool,
    session: str | None = None,
    resume: bool = False,
    continue_session: bool = False,
    project_dir: Path | None = None,
    max_wait: float | None = None,
    tier: str | None = None,
    max_turns: int | None = None,
    max_tool_repetitions: int = 0,
) -> dict[str, Any] | None:
    """Run headless mode and return final result dict.

    ``session`` names the journal and transcript (default ``headless``, so ``--resume`` finds the last run). The run's
    own id, which the prompt overlay's A/B arm and the usage rows use, is that name when given and otherwise unique:
    all unnamed runs used to be one session, one pooled A/B sample.

    ``max_wait`` is the ``--max-wait`` flag; see :func:`_headless_max_wait` for the default. ``max_turns`` (the
    ``--max-turns`` flag) wins over the config's ``max_turns`` when given; ``max_tool_repetitions`` is
    ``--max-tool-repetitions`` (0 = off).

    ``tier`` (a recipe's ``settings.tier``) picks each provider's model through the tier routing (``tiers.<tier>``,
    then ``models.<tier>``, then the default); an explicit ``model`` wins over it.
    """
    from k3code import userhooks
    from k3code.agent.loop import AgentLoop
    from k3code.context_budget import router_window, tool_output_chars
    from k3code.errors import AllProvidersUnreachable, ChainExhausted, ContextOverflow
    from k3code.extratools import register_skill_tool
    from k3code.memory import fenced
    from k3code.permissions.state import PermissionState
    from k3code.prompting import base_prompt, build_system_prompt, prompt_profile
    from k3code.providers import make_providers
    from k3code.reliability import BudgetExceeded, DiskGuardFull
    from k3code.reliability.events import GAVE_UP
    from k3code.reliability.persistent_retry import TurnCancelled
    from k3code.router import CooldownStore, Router, build_chain
    from k3code.routing.tiers import router_options, tier_model_specs

    if model and (err := _use_model_key(config, model)):
        return {"error": "unknown_model", "message": err}
    specs = _resolve_model_specs(config)
    if tier and not model:
        specs = tier_model_specs(config, tier)
        if not any(specs):
            return {"error": "unknown_model", "message": f"tier {tier}: no provider has a model for it"}
    run_id = session or f"{HEADLESS_SESSION}-{uuid.uuid4().hex[:8]}"
    session = session or HEADLESS_SESSION
    system_prompt = build_system_prompt(
        base_prompt(prompt_profile(config)), cwd=Path.cwd(), config=config, session_id=run_id
    )

    providers = make_providers(config.providers)
    chain = build_chain(providers, specs)
    cooldowns = CooldownStore(path=_cooldown_path())
    usage = _HeadlessUsage(run_id)
    router = Router(chain, cooldowns=cooldowns, on_event=usage.on_router_event, **router_options(config))

    # M2: reliability bundle (netwatch, persistent retry, journal, guards).
    reliability = _build_reliability(config, session=session)
    reliability.register_providers(chain)
    # the retry wrapper is built from retry_config when AgentLoop attaches the router: bound the wait before that
    raw_rel = getattr(config, "reliability", None) or {}
    if raw_rel.get("retry_forever"):
        reliability.retry_config.retry_forever = True
        reliability.retry_config.max_wait = None  # forever ignores --max-wait
    else:
        reliability.retry_config.max_wait = _headless_max_wait(max_wait, config)
    gave_up: dict[str, Any] = {}
    reliability.events.add(lambda ev: gave_up.update(ev.data) if ev.kind == GAVE_UP else None)

    loop = AgentLoop(
        router,
        system_prompt=system_prompt,
        max_turns=config.max_turns if max_turns is None else max_turns,
        nudge_stalled=config.nudge_stalled_turns,
        # the config of the project the run applies (--config-dir) is the one its rules come from
        permissions=PermissionState(mode=permission_mode, cwd=Path.cwd(), project_dir=project_dir),
        headless=True,
        on_event=_print_event,
        cwd=Path.cwd(),
        reliability=reliability,
        session=session,
        tool_output_chars=tool_output_chars(config),
        context_window=router_window(config, router, config.default_model),
    )
    loop.max_tool_repetitions = max_tool_repetitions
    if max_tool_repetitions and reliability.loop_guard is not None:
        # the flag takes precedence: the guard sees at most N-1 identical calls in a row (the blocker hides the
        # rest), so its same-call check, which would otherwise stop the turn at TOOL_REPEATS + 1, never fires
        reliability.loop_guard.tool_repeats = max_tool_repetitions + 1
    loop.on_unsandboxed = lambda: _warn_unsandboxed(loop.permissions.mode.value)
    loop.on_home_started = _warn_home_started
    register_skill_tool(loop.tools, Path.cwd(), list(config.skills.roots))
    loop.hooks = userhooks.load(project_dir or Path.cwd(), session)  # the directory the trust check keys on

    final_text = ""
    tool_results = usage.tools

    async def on_text_delta(text: str) -> None:
        nonlocal final_text
        final_text += text
        if not json_output:
            sys.stdout.write(text)
            sys.stdout.flush()

    async def on_text_reset() -> None:
        # a retry after partial output streams the answer again: the result keeps one copy, the terminal a line break
        nonlocal final_text
        final_text = ""
        if not json_output:
            sys.stdout.write("\n")
            sys.stdout.flush()
            sys.stderr.write("[k3code] the reply was cut off; retrying (the partial text above is discarded)\n")

    loop.on_text_delta = on_text_delta
    loop.on_text_reset = on_text_reset

    try:
        await reliability.start()
        run_prompt = prompt
        if loop.hooks:
            started = await loop.hooks.run("SessionStart", {"source": "resume" if resume else "startup"})
            submitted = await loop.hooks.run("UserPromptSubmit", {"prompt": prompt})
            if submitted.blocked:
                return {
                    "error": "prompt_blocked",
                    "message": f"Prompt blocked by a UserPromptSubmit hook: {submitted.reason}",
                }
            if extra := "\n".join(c for c in (started.context_text(), submitted.context_text()) if c):
                run_prompt = f"{prompt}\n\n" + fenced("context from the user's hooks:", extra)
        async for event in loop.run(
            run_prompt,
            max_tokens=config.max_tokens,
            temperature=config.temperature,
            resume=resume,
            continue_session=continue_session,
        ):
            usage.on_stream_event(event)
        if loop.hooks:
            await loop.hooks.run("Stop", {"stop_hook_active": False})
        if loop.escalation_reason == "max_turns":  # the task is not finished: a script must not read success
            return {
                "error": "max_turns",
                "message": f"stopped after {loop.max_turns} model calls (the max_turns cap; 0 = no limit)",
                "text": final_text,
                "tools": tool_results,
            }
        if loop.escalation_reason == "max_tool_repetitions":
            return {
                "error": "max_tool_repetitions",
                "message": f"stopped after {loop._repeats.blocked} blocked calls that repeated an identical tool call "
                f"{max_tool_repetitions} times in a row (the max_tool_repetitions cap; 0 = off)",
                "text": final_text,
                "tools": tool_results,
            }
        return {"text": final_text, "tools": tool_results}
    except AllProvidersUnreachable as e:
        if gave_up:
            return _gave_up_result(e, gave_up, "all_providers_unreachable")
        return {"error": "all_providers_unreachable", "message": str(e), "attempts": e.attempts}
    except ChainExhausted as e:
        if gave_up:
            return _gave_up_result(e, gave_up, "chain_exhausted")
        return {"error": "chain_exhausted", "message": str(e), "last_reason": e.last_reason}
    except ContextOverflow as e:
        return {"error": "context_overflow", "message": str(e)}
    except TurnCancelled as e:
        return {"error": "cancelled", "message": str(e)}
    except BudgetExceeded as e:
        return {"error": "budget_exceeded", "message": str(e), "scope": e.scope, "kind": e.kind}
    except DiskGuardFull as e:
        return {"error": "disk_guard", "message": str(e)}
    except Exception as e:
        logger.exception("Agent failed")
        return {"error": "agent_error", "message": str(e)}
    finally:
        await _reap_jobs(session)  # no background bash job outlives the run
        await reliability.stop()
        await _close_providers(providers)
        usage.close()


async def _close_providers(providers: list[Any]) -> None:
    """Close every provider before the event loop ends: a claude-cli provider keeps persistent ``claude`` processes,
    and one left to the garbage collector printed "Event loop is closed" from its pipe transport after the answer."""
    for p in providers:
        try:
            await p.aclose()
        except Exception:  # noqa: BLE001 - closing must not turn a finished run into a failure
            logger.warning("closing provider %s failed", getattr(p, "name", "?"), exc_info=True)


def _headless_slash(prompt: str) -> tuple[Any, str, str] | None:
    """(command, name, arg) when the prompt's first word is exactly a registered slash command (``/project rescan``).

    None sends the prompt to the model, including one that only starts with a path (``/etc/hosts explain this``).
    """
    from k3code.commands.builtin import build_registry

    parts = prompt.split(None, 1)
    if not parts or not parts[0].startswith("/"):
        return None
    name = parts[0][1:]
    cmd = build_registry().get(name) if name and not name.startswith("/") else None
    return (cmd, name, parts[1] if len(parts) > 1 else "") if cmd is not None else None


#: How long ``-p TEXT`` waits for anything on a piped stdin (data or end of file) before it goes on without it.
_STDIN_WAIT_SECONDS = 3.0


def _read_stdin(wait: float | None) -> str:
    """All the text on stdin. With ``wait``, "" when nothing at all arrives within that many seconds.

    A scheduler or harness that leaves stdin open and idle must not hang ``k3code -p TEXT``; ``-p -`` asked for stdin,
    so it passes ``wait=None`` and waits for the end of the input.
    """
    stream = sys.stdin
    if stream is None:  # fd 0 was closed
        return ""
    if wait is not None:
        try:
            # epoll where there is one: select() fails on a descriptor >= FD_SETSIZE (1024), which must not turn into a
            # blocking read of an idle pipe
            with selectors.DefaultSelector() as sel:
                sel.register(stream, selectors.EVENT_READ)
                ready = bool(sel.select(wait))
        except (AttributeError, OSError, ValueError, TypeError):
            # no descriptor to poll (an in-memory stream) or one epoll refuses (a regular file): neither can block
            ready = True
        if not ready:
            click.echo(
                f"k3code: no input arrived on stdin within {wait:g} s, going on without it "
                "(`< /dev/null` skips the wait)",
                err=True,
            )
            return ""
    try:
        return stream.read()
    except UnicodeDecodeError:
        raise click.ClickException("stdin is not UTF-8 text") from None


def _headless_prompt(prompt: str | None, *, literal_dash: bool = False) -> str | None:
    """The prompt a headless run sends: ``-p -`` is read from stdin, and a piped stdin follows a ``-p TEXT`` prompt.

    ``echo text | k3code -p summarize`` sends "summarize", a blank line and the text. A terminal is never read for
    ``-p TEXT``, and neither is stdin for a slash command (``-p /stats``), which involves no model.
    ``literal_dash``: a prompt of ``-`` is the text "-" (``k3code term run`` reads stdin itself).
    """
    if prompt == "-" and not literal_dash:
        if not (text := _read_stdin(wait=None)).strip():
            raise click.UsageError("-p -: no prompt on stdin")
        return text.rstrip()
    if not prompt or sys.stdin is None or sys.stdin.isatty() or _headless_slash(prompt) is not None:
        return prompt
    return f"{prompt}\n\n{text}" if (text := _read_stdin(wait=_STDIN_WAIT_SECONDS).rstrip()) else prompt


class _LightCommandContext:
    """What a command with ``needs_server = False`` may use: the config and the registry, nothing on disk."""

    def __init__(self, config: Any, commands: Any) -> None:
        self.config = config
        self.commands = commands


async def _run_headless_slash(cmd: Any, name: str, arg: str, config: Any) -> dict[str, Any]:
    """Run a slash command through the gateway's own dispatch, without a session, a client or any provider."""
    if not cmd.headless:
        return {"error": "interactive_only", "message": f"/{name} needs an interactive session"}
    if cmd.needs_server:
        from k3code.gateway.server import GatewayServer

        server = GatewayServer(config=config)
        try:
            result = await server.dispatch_command(name, arg, None)
        finally:
            await server.close()
    else:  # /help and /skills: a plain `-p "/help"` must not create the home databases
        from k3code.commands.builtin import build_registry

        registry = build_registry()
        result = await registry.dispatch(_LightCommandContext(config, registry), name, arg, None)
    text = str(result.get("output") or result.get("message") or "")
    if result.get("error"):  # a handler that raised: dispatch turned it into text, but -p must fail
        return {"error": str(result["error"]), "message": text}
    if text.lstrip().lower().startswith("usage:"):  # a command that only printed its usage line did not run
        return {"error": "usage", "message": text}
    data = {k: v for k, v in result.items() if k not in ("type", "message", "output")}
    return {"text": text, "command": f"/{cmd.name}", "data": data}


#: Characters of each tool result kept in ``k3code -p --json``'s ``tools`` list.
HEADLESS_RESULT_CHARS = 2000


class _HeadlessUsage:
    """What a ``k3code -p`` run reports and records: its tool calls (the ``--json`` ``tools`` list) and the same
    ``call``/``tool``/``retry``/``failover`` rows in ``$K3CODE_HOME/usage.db`` that a gateway turn writes (headless
    runs used to write none, so ``k3code stats`` never saw them). A usage.db that cannot be opened is skipped."""

    def __init__(self, session: str) -> None:
        from k3code.daemon import k3_home
        from k3code.usage import UsageDB

        self.session = session
        self.tools: list[dict[str, Any]] = []
        self._by_id: dict[str, dict[str, Any]] = {}
        self._last: tuple[str, str] = ("", "")
        #: monotonic start of the model call in flight, and of the tool the loop runs next (the rows' ``seconds``)
        self._call_started: float | None = None
        self._tool_mark: float | None = None
        try:
            self.db: Any = UsageDB(k3_home() / "usage.db")
        except Exception:  # noqa: BLE001 - accounting must never stop the run
            logger.warning("usage.db unavailable; this run is not recorded", exc_info=True)
            self.db = None

    def _record(self, kind: str, **kw: Any) -> None:
        if self.db is None:
            return
        try:
            self.db.record(kind, session=self.session, **kw)
        except Exception:  # noqa: BLE001
            logger.warning("usage row not recorded", exc_info=True)

    def on_router_event(self, event: RouterEvent) -> None:
        if event.kind == "router.attempt":
            self._last = (event.provider, event.model)
            if self._call_started is None:  # retries and failovers of one call count towards its time
                self._call_started = time.monotonic()
        elif event.kind == "router.exhausted":
            self._call_started = None
        elif event.kind in ("router.retry", "router.failover"):
            self._record(
                event.kind.removeprefix("router."), provider=event.provider, model=event.model, detail=event.reason
            )
        _print_event(event)

    def _tool(self, call: Any) -> None:
        if call.id in self._by_id:
            return
        entry = {"id": call.id, "name": call.name, "arguments": call.arguments}
        self._by_id[call.id] = entry
        self.tools.append(entry)

    def on_stream_event(self, event: Any) -> None:
        if event.type == "tool_call" and event.tool_call:
            self._tool(event.tool_call)
        elif event.type == "done" and event.message is not None:
            msg = event.message
            if msg.role == "assistant":
                u = msg.usage
                provider, model = self._last
                self._record(
                    "call",
                    provider=provider,
                    model=model,
                    tokens_in=u.prompt_tokens if u else 0,
                    tokens_out=u.completion_tokens if u else 0,
                    cost_usd=u.cost_usd if u else None,
                    cache_read=u.cache_read_tokens if u else 0,
                    cache_write=u.cache_creation_tokens if u else 0,
                    seconds=time.monotonic() - self._call_started if self._call_started is not None else 0.0,
                )
                self._call_started = None
                self._tool_mark = time.monotonic()  # the loop executes the tool calls right after this message
                for call in msg.tool_calls:
                    self._tool(call)
            elif msg.role == "tool" and (entry := self._by_id.get(msg.tool_call_id or "")) is not None:
                now = time.monotonic()
                self._record(
                    "tool", detail=entry["name"], seconds=now - self._tool_mark if self._tool_mark is not None else 0.0
                )
                self._tool_mark = now
                text = msg.content if isinstance(msg.content, str) else json.dumps(msg.content, default=str)
                entry["result"] = text[:HEADLESS_RESULT_CHARS]

    def close(self) -> None:
        if self.db is not None:
            with contextlib.suppress(Exception):
                self.db.close()


async def _run_repl(
    *,
    model: str | None,
    permission_mode: PermissionMode,
    config: Any,
    project_dir: Path | None = None,
) -> None:
    """Run minimal REPL."""
    from k3code import userhooks
    from k3code.agent.loop import AgentLoop
    from k3code.context_budget import router_window, tool_output_chars
    from k3code.errors import AllProvidersUnreachable, ChainExhausted, ContextOverflow
    from k3code.extratools import register_skill_tool
    from k3code.memory import fenced
    from k3code.permissions.state import PermissionState
    from k3code.prompting import base_prompt, build_system_prompt, prompt_profile
    from k3code.providers import make_providers
    from k3code.reliability import BudgetExceeded, DiskGuardFull
    from k3code.reliability.persistent_retry import TurnCancelled
    from k3code.router import CooldownStore, Router, build_chain
    from k3code.routing.tiers import router_options

    if model and (err := _use_model_key(config, model)):
        print(f"[Error] {err}; using {config.default_model}")
        model = None
    system_prompt = build_system_prompt(base_prompt(prompt_profile(config)), cwd=Path.cwd(), config=config)

    providers = make_providers(config.providers)
    chain = build_chain(providers, _resolve_model_specs(config))
    cooldowns = CooldownStore(path=_cooldown_path())

    def make_router() -> Router:
        return Router(
            build_chain(providers, _resolve_model_specs(config)),
            cooldowns=cooldowns,
            on_event=_print_event,
            **router_options(config),
        )

    router = make_router()

    # M2: reliability bundle; one journal/session per REPL process.
    reliability = _build_reliability(config, session="repl")
    reliability.register_providers(chain)

    loop = AgentLoop(
        router,
        system_prompt=system_prompt,
        max_turns=config.max_turns,
        nudge_stalled=config.nudge_stalled_turns,
        # the config of the project the run applies (--config-dir) is the one its rules come from
        permissions=PermissionState(mode=permission_mode, cwd=Path.cwd(), project_dir=project_dir),
        headless=False,
        on_event=_print_event,
        cwd=Path.cwd(),
        reliability=reliability,
        tool_output_chars=tool_output_chars(config),
        context_window=router_window(config, router, config.default_model),
    )
    loop.on_unsandboxed = lambda: _warn_unsandboxed(loop.permissions.mode.value)
    loop.on_home_started = _warn_home_started
    register_skill_tool(loop.tools, Path.cwd(), list(config.skills.roots))
    loop.hooks = userhooks.load(project_dir or Path.cwd(), "repl")
    hooks_started = False

    print("k3code REPL (type /exit to quit, /model <name> to switch, /stop to cancel a stuck turn)")
    print(f"Permission mode: {permission_mode.value}")
    if model:
        print(f"Model override: {model}")

    try:
        await reliability.start()
    except Exception:
        logger.debug("netwatch start failed; continuing without it")

    while True:
        try:
            user_input = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not user_input:
            continue
        if user_input == "/exit":
            break
        if user_input == "/stop":
            # M2: abort a paused/parked wait in another turn (best effort here:
            # the REPL is single-threaded, so /stop mainly guards the next turn).
            reliability.cancel()
            print("Stop requested.")
            continue
        if user_input.startswith("/model "):
            if err := _use_model_key(config, user_input[7:].strip()):
                print(f"[Error] {err}")
            else:
                router = make_router()  # the chain resolves the key to each provider's model id
                loop.router = router
                loop.context_window = router_window(config, router, config.default_model)
                print(f"Model set to: {config.default_model}")
            continue

        print()  # spacing
        final_text = ""

        async def on_text_delta(text: str) -> None:
            nonlocal final_text
            final_text += text
            sys.stdout.write(text)
            sys.stdout.flush()

        async def on_text_reset() -> None:
            nonlocal final_text
            final_text = ""
            print("\n[retrying: the partial reply above was discarded]")

        loop.on_text_delta = on_text_delta
        loop.on_text_reset = on_text_reset

        try:
            run_input = user_input
            if loop.hooks:
                extra_parts: list[str] = []
                if not hooks_started:
                    hooks_started = True
                    extra_parts.append((await loop.hooks.run("SessionStart", {"source": "startup"})).context_text())
                submitted = await loop.hooks.run("UserPromptSubmit", {"prompt": user_input})
                if submitted.blocked:
                    print(f"[Blocked] Prompt blocked by a UserPromptSubmit hook: {submitted.reason}")
                    continue
                extra_parts.append(submitted.context_text())
                if extra := "\n".join(c for c in extra_parts if c):
                    run_input = f"{user_input}\n\n" + fenced("context from the user's hooks:", extra)
            async for _ in loop.run(run_input, max_tokens=config.max_tokens, temperature=config.temperature):
                pass
            if loop.hooks:
                await loop.hooks.run("Stop", {"stop_hook_active": False})
            print()  # newline after streaming
        except AllProvidersUnreachable as e:
            print(f"\n[Error] All providers unreachable: {e}")
        except ChainExhausted as e:
            print(f"\n[Error] Chain exhausted: {e}")
        except ContextOverflow as e:
            print(f"\n[Error] Context overflow: {e}")
        except TurnCancelled as e:
            print(f"\n[Stopped] {e}")
        except BudgetExceeded as e:
            print(f"\n[Budget] {e} — raise the limit in config (reliability.session_*) to continue.")
        except DiskGuardFull as e:
            print(f"\n[Disk] {e}")
        except KeyboardInterrupt:
            # M2: Ctrl-C mid-turn cancels any parked/paused wait.
            reliability.cancel()
            print("\n[Interrupted] turn cancelled (/stop semantics).")
        except Exception as e:
            logger.exception("REPL turn failed")
            print(f"\n[Error] {e}")
    await _reap_jobs(loop.session_id)
    await reliability.stop()
    await _close_providers(providers)


#: ``--permission`` values. ``auto`` is what an unattended ``-p`` run needs: it allows what would only ask (bash
#: included, run in the sandbox), while the hardline list and deny rules still refuse, exactly as in an interactive
#: auto session; ``default`` and ``accept-edits`` deny every shell command that would ask, since nobody can answer.
#: Every name ``permission_mode`` accepts: the modes as the TUI shows them, then the older names ``ask``/``auto-edit``.
PERMISSION_CHOICES = ["default", "accept-edits", "plan", "auto", "yolo", "ask", "auto-edit"]
PERMISSION_HELP = (
    "Permission mode: default, accept-edits, plan (read-only), auto (runs what is not denied, bash in the sandbox; "
    "the hardline list and deny rules still refuse; the mode for unattended -p runs) or yolo; ask and auto-edit are "
    "older names for default and accept-edits. Default: permission_mode from the config, or headless_permission "
    "for -p"
)
NO_SANDBOX_HELP = (
    "Run every command on this machine, without the bubblewrap sandbox (also K3CODE_SANDBOX=off, or "
    "sandbox.enabled: false in the user config). Use it where bubblewrap is unusable"
)


def _load_config_or_exit(project_dir: Path | None = None) -> Any:
    """`load_config`, but a broken config ends the command with a clean message and exit 78 (EX_CONFIG) instead of a
    traceback. The message never holds text from the file (it can be a key): not a validator's text, which can quote
    the value, unless the validator marks it as fixed (FIXED_TEXT)."""
    from pydantic import ValidationError

    from k3code import confio
    from k3code.config import FIXED_TEXT, field_path, load_config

    try:
        return load_config(project_dir=project_dir)
    except confio.ConfigValueError:
        click.echo("k3code: error: config: ultracode or autonomy.agents: invalid value", err=True)
    except confio.ConfigError as e:  # not a YAML mapping
        click.echo(f"k3code: error: {e}", err=True)
    except ValidationError as e:  # a value the settings reject; never str(e), it quotes the provider block
        first = e.errors()[0]
        why = first["msg"] if first["type"] == FIXED_TEXT else f"invalid value ({first['type']})"
        click.echo(f"k3code: error: config: {field_path(first['loc'])}: {why}", err=True)
    sys.exit(78)  # EX_CONFIG


def _no_sandbox(flag: bool) -> None:
    """``--no-sandbox``: switch the sandbox off for this process and its children (the TUI's gateway) unless
    ``K3CODE_SANDBOX`` already says otherwise. A daemon already running keeps its own setting."""
    if flag:
        os.environ.setdefault("K3CODE_SANDBOX", "off")


def _permission_from_config(key: str, value: str) -> PermissionMode:
    """The PermissionMode for a config string. An unknown value is a usage error, not a ValueError traceback."""
    from k3code.permissions import InvalidPermissionMode, permission_mode_from_config

    try:
        return permission_mode_from_config(key, value)
    except InvalidPermissionMode as e:
        raise click.ClickException(str(e)) from None


#: headless run caps, shared by `k3code` (the group) and the command it invokes
_max_turns_option = click.option(
    "--max-turns",
    "max_turns",
    type=click.IntRange(min=0),
    default=None,
    help="Headless: model calls this run may make (0 = no limit); overrides max_turns from the config",
)


def _no_single_repetition(_ctx: click.Context, _param: click.Parameter, value: int) -> int:
    """``--max-tool-repetitions 1`` would block every first call, so no tool could ever run."""
    if value == 1:
        raise click.BadParameter("1 blocks every tool call; use 0 to disable or a value >= 2")
    return value


_max_tool_repetitions_option = click.option(
    "--max-tool-repetitions",
    "max_tool_repetitions",
    type=click.IntRange(min=0),
    default=0,
    callback=_no_single_repetition,
    help="Headless: do not run the N-th identical tool call in a row (same tool, same arguments); the model is told "
    "to change approach, and a run that keeps repeating ends with exit code 1. 0 = off (default)",
)


@click.command()
@click.option(
    "-p",
    "--prompt",
    "prompt",
    help="Headless prompt; omit for REPL. '-' reads it from stdin; piped stdin text is added after it",
)
@click.option("-m", "--model", help="Model override (e.g., 'default', 'cheap')")
@click.option(
    "--permission",
    type=click.Choice(PERMISSION_CHOICES),
    default=None,
    help=PERMISSION_HELP,
)
@click.option("--no-sandbox", "no_sandbox", is_flag=True, help=NO_SANDBOX_HELP)
@click.option("--json", "json_output", is_flag=True, help="Output final result as JSON (headless only)")
@click.option("--session", "session", default=None, help="Session id (journal + transcript name; default: headless)")
@click.option("--resume", is_flag=True, help="Resume the session's saved transcript after a crash (headless)")
@click.option("--continue-session", "continue_session", is_flag=True, hidden=True)  # `k3code term run` only
@click.option(
    "--max-wait",
    "max_wait",
    type=click.FloatRange(min=0),
    default=None,
    help="Headless: seconds to wait for a provider (offline, or every provider down) before giving up with exit "
    "code 75; 0 waits for ever. Default: reliability.max_wait from the config, else 300",
)
@_max_turns_option
@_max_tool_repetitions_option
@click.option("--config-dir", type=click.Path(path_type=Path), help="Project directory for config")
@click.option("--repl", is_flag=True, help="Force the legacy line REPL instead of the TUI")
@click.option(
    "--stdio",
    "stdio_flag",
    is_flag=True,
    help="(gateway subcommand) serve JSON-RPC 2.0 on stdin/stdout",
)
def main(
    prompt: str | None,
    model: str | None,
    permission: str | None,
    no_sandbox: bool,
    json_output: bool,
    session: str | None,
    resume: bool,
    max_wait: float | None,
    max_turns: int | None,
    max_tool_repetitions: int,
    config_dir: Path | None,
    repl: bool,
    stdio_flag: bool,
    continue_session: bool = False,
) -> None:
    """k3code — terminal coding agent.

    Examples:
      k3code -p "create hello.py" --permission auto
      k3code -p "fix the bug" --json
      git diff | k3code -p "review this"
      k3code  # starts the TUI (or the REPL with --repl / non-tty)
    """
    _no_sandbox(no_sandbox)
    if stdio_flag:
        # `k3code gateway --stdio` / `k3code --stdio`: JSON-RPC on stdio.
        _run_gateway()
        return

    import asyncio

    from k3code import trust
    from k3code.permissions import PermissionMode

    prompt = _headless_prompt(prompt, literal_dash=continue_session)
    # Load config. A project config is applied only once the user trusted this exact file. Interactive opens are
    # asked here, in this process (the TUI's gateway is a piped child and cannot ask); headless runs never ask.
    project_dir = config_dir or Path.cwd()
    if not prompt and _is_interactive():
        _offer_project_trust(project_dir)
    config = _load_config_or_exit(project_dir)
    if trust.decision(project_dir) in (trust.UNDECIDED, trust.DECLINED):
        click.echo(f"k3code: ignoring {trust.subject(project_dir)} (not trusted; `k3code trust` applies it)", err=True)
    # `-p "/project"` runs the command, as the TUI would, before the provider check: no model is involved
    if prompt and (slash := _headless_slash(prompt)) is not None:
        result = asyncio.run(_run_headless_slash(*slash, config=config))
        if json_output:
            print(json.dumps(result, ensure_ascii=False))
        elif "error" in result:
            click.echo(f"k3code: error: {result['message']}", err=True)
        else:
            click.echo(result["text"])
        sys.exit(1 if "error" in result else 0)
    if not config.providers and (prompt or not _is_interactive()):
        from k3code.setup.onboard import NO_CONFIG_HINT

        click.echo(NO_CONFIG_HINT, err=True)
        sys.exit(78)  # EX_CONFIG: never prompt in headless or piped runs

    # The flag wins; then headless_permission (-p only); then the config's permission_mode. The flag used to default
    # to "ask", which silently ignored a configured permission_mode in -p and REPL runs.
    if permission:
        permission_mode = PermissionMode(permission)  # --permission is a click.Choice, so this cannot fail
    elif prompt and config.headless_permission:
        permission_mode = _permission_from_config("headless_permission", config.headless_permission)
    else:
        permission_mode = _permission_from_config("permission_mode", config.permission_mode)

    if prompt:
        result = asyncio.run(
            _run_headless(
                prompt,
                model=model,
                permission_mode=permission_mode,
                config=config,
                json_output=json_output,
                session=session,
                resume=resume,
                continue_session=continue_session,
                project_dir=project_dir,
                max_wait=max_wait,
                max_turns=max_turns,
                max_tool_repetitions=max_tool_repetitions,
            )
        )
        _exit_headless(result, json_output)
    elif repl or not _is_interactive():
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(_run_repl(model=model, permission_mode=permission_mode, config=config, project_dir=project_dir))
    else:
        if model and (err := _use_model_key(config, model)):
            raise click.ClickException(err)
        _launch_tui(
            model=model,
            permission_mode=permission_mode if permission else None,
            project_dir=project_dir,
            explicit_project_dir=config_dir is not None,
        )


def _is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _offer_project_trust(project_dir: Path) -> None:
    """Show what the project config changes and remember the answer; asked once per version of the file."""
    from k3code import trust

    if trust.decision(project_dir) != trust.UNDECIDED:
        return
    if (why := trust.problem(project_dir)) is not None:
        click.echo(f"{trust.config_path(project_dir)} is ignored: {why}.", err=True)
        return
    click.echo(f"{trust.subject(project_dir)} changes how k3code runs in this project:", err=True)
    for line in trust.summary(project_dir) or []:
        click.echo(f"  - {line}", err=True)
    answer = click.confirm("Trust this project config?", default=False, err=True)
    trust.record(project_dir, trusted=answer)


def _configure_service_logging() -> None:
    """The gateway and the daemon log at INFO on stderr. httpx logs one INFO line per request, and an idle daemon
    makes one per probe (#109): its logger stays at WARNING, as ``k3code doctor`` keeps it."""
    logging.basicConfig(
        stream=sys.stderr,
        level=os.environ.get("K3CODE_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,  # the import-time basicConfig above already installed a handler
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _run_gateway() -> None:
    """Serve the JSON-RPC gateway on stdio (stdout = frames, stderr = logs)."""
    import asyncio

    _configure_service_logging()
    from k3code.config import default_project_dir
    from k3code.gateway.server import GatewayServer

    config = _load_config_or_exit(default_project_dir())

    async def _serve() -> None:
        server = GatewayServer(config=config)
        try:
            await server.serve()
        finally:
            await server.close()

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_serve())


# The TUI's own reset (tui/src/lib/terminalModes.ts TERMINAL_MODE_RESET, kept equal by a test), minus the default
# colours it only restores when it painted them: mouse and locator reporting, focus events, bracketed paste, the
# alternate screen, the kitty keyboard and modifyOtherKeys modes, attributes, and last the cursor.
_TERMINAL_RESET = (
    "\x1b[0'z\x1b[0'{"
    "\x1b[?2029l\x1b[?1016l\x1b[?1015l\x1b[?1006l\x1b[?1005l\x1b[?1003l\x1b[?1002l\x1b[?1001l\x1b[?1000l\x1b[?9l"
    "\x1b[?1004l\x1b[?2004l\x1b[?1049l\x1b[<u\x1b[>4m\x1b[0m\x1b[?25h"
)


#: The process the launcher becomes once the TUI is found (#164). The launcher has imported most of the gateway by
#: then, and waiting for the TUI kept that Python process resident (about 47 MB) for the whole session. This ``sh``
#: waiter runs the TUI (``"$@"``), puts the terminal back when the TUI did not exit cleanly (an OOM kill, a crash: the
#: shell would otherwise stay in the alternate screen with mouse tracking and bracketed paste on and the cursor hidden,
#: #153) when stdout is a terminal, and exits with the TUI's status (a signal death as 128 + signo, as a shell reports
#: it). ``$1`` is the reset. The no-op INT/QUIT trap keeps the waiter alive through a Ctrl+C that reaches the whole
#: process group before the TUI has its terminal in raw mode; the TUI itself gets those signals as usual.
_TUI_WAITER = (
    'trap : INT QUIT; reset=$1; shift; "$@"; rc=$?; '
    'if [ "$rc" -ne 0 ] && [ -t 1 ]; then printf "%s" "$reset" 2>/dev/null; fi; exit "$rc"'
)


#: The shell the waiter runs in, by absolute path (see :func:`_waiter_shell`).
_WAITER_SH = "/bin/sh"


def _waiter_shell(path: str | None) -> str:
    """The ``sh`` for the TUI's waiter: :data:`_WAITER_SH`, or where it does not exist the first ``sh`` in an absolute
    entry of ``path`` (the PATH). Never one found through a relative entry: an empty entry or ``.`` in PATH is the
    current directory, the project, whose ``./sh`` would then run with the TUI's environment and as its parent."""
    if os.path.isfile(_WAITER_SH) and os.access(_WAITER_SH, os.X_OK):
        return _WAITER_SH
    import shutil

    for entry in (path if path is not None else os.defpath).split(os.pathsep):
        if os.path.isabs(entry) and (found := shutil.which("sh", path=entry)):
            return found
    return _WAITER_SH  # nothing better: execve then fails as it would have


def _exec_tui(argv: list[str], env: dict[str, str]) -> NoReturn:
    """Replace this process with the TUI's waiter (:data:`_TUI_WAITER`) running ``argv``."""
    sh = _waiter_shell(env.get("PATH"))
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(OSError, ValueError):
            stream.flush()
    logging.shutdown()  # exec runs no atexit handlers: flush the log file now
    os.execve(sh, [sh, "-c", _TUI_WAITER, "k3code", _TERMINAL_RESET, *argv], env)


def _tui_entry() -> tuple[str | None, Path | None]:
    """The node binary and the built TUI, each None when it is missing."""
    from k3code.paths import find_node

    repo_root = _find_repo_root()
    entry = repo_root / "tui" / "dist" / "entry.js" if repo_root else None
    return find_node(), entry if entry is not None and entry.is_file() else None


def _launch_menu(name: str) -> None:
    """Open the TUI on the daemon with the menu of ``/name`` showing; Esc there ends the TUI. Returns only when the TUI
    cannot start."""
    if None in _tui_entry():
        return
    _launch_tui(
        env_extra={
            "K3CODE_GATEWAY_CMD": f"{sys.executable} -m k3code.cli gateway --attach",
            "K3CODE_TUI_RESUME": "",
            "K3CODE_TUI_VIEW": f"menu:{name}",
            "K3CODE_TUI_CWD": os.getcwd(),
        },
        require=True,
    )


def _bare_menu(ctx: click.Context, name: str, no_ui: bool) -> None:
    """The bare form of a command group: the menu of ``/name``, or the group's help and exit code 2 without a UI."""
    from k3code.commands.menu import NO_UI_FLAG, shell_args

    _, ui = shell_args([NO_UI_FLAG] if no_ui else [])
    if ui:
        _launch_menu(name)
    click.echo(ctx.get_help(), err=True)
    ctx.exit(2)


def _launch_tui(
    *,
    model: str | None = None,
    permission_mode: PermissionMode | None = None,
    project_dir: Path | None = None,
    explicit_project_dir: bool = False,
    env_extra: dict[str, str] | None = None,
    require: bool = False,
) -> None:
    """Spawn the built TUI (tui/dist/entry.js) with this process as its gateway.

    ``permission_mode`` (the --permission flag) and ``project_dir`` (--config-dir, else the cwd: the directory whose
    project config the user was asked to trust) reach the spawned gateway through K3CODE_PERMISSION_MODE and
    K3CODE_PROJECT_DIR. ``explicit_project_dir`` says ``project_dir`` came from --config-dir rather than from the cwd:
    then the launch keeps a private gateway (a daemon runs on its own config).
    """
    from k3code.paths import node_problem

    node, entry = _tui_entry()
    if node is None or entry is None:
        why = node_problem() if node is None else "need tui/dist/entry.js"
        if require:
            click.echo(f"The TUI is not available ({why}).", err=True)
            sys.exit(1)
        logger.warning("TUI not available (%s); falling back to REPL", why)
        import asyncio

        config = _load_config_or_exit(project_dir or Path.cwd())
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(
                _run_repl(
                    model=model,
                    permission_mode=permission_mode
                    or _permission_from_config("permission_mode", config.permission_mode),
                    config=config,
                    project_dir=project_dir,
                )
            )
        return

    env = os.environ.copy()
    # The TUI spawns `K3CODE_GATEWAY_CMD` as its Python gateway. When a daemon already serves this home, the new window
    # attaches to it instead of spawning its own: one gateway then owns every live session, so the agent view in this
    # window shows the sessions the other windows run (as running) and can enter them. Per-launch flags (--model,
    # --permission, --config-dir) reach the spawned gateway through the env below, not the daemon, so they keep a
    # private gateway; K3CODE_NO_DAEMON=1 always does. A broken or unauthenticated daemon degrades silently to stdio.
    if env_extra is None or "K3CODE_GATEWAY_CMD" not in env_extra:
        # `project_dir` defaults to the cwd, so it cannot tell an explicit --config-dir from a plain launch: the caller
        # marks that one through ``explicit_project_dir``.
        cmd, socket = _daemon_gateway_cmd(model, permission_mode, explicit_project_dir)
        env["K3CODE_GATEWAY_CMD"] = cmd
        if socket is not None:
            env["K3CODE_TUI_CWD"] = str((explicit_project_dir or Path.cwd()).resolve())
            env.setdefault("K3CODE_TUI_RESUME", "")  # an inherited resume id would open that session, not a new one
    env.update(env_extra or {})
    env.setdefault("K3CODE_LOG_LEVEL", "INFO")
    if model:
        env["K3CODE_DEFAULT_MODEL"] = model  # load_config maps it to default_model in the spawned gateway
    if permission_mode is not None:
        env["K3CODE_PERMISSION_MODE"] = permission_mode.value  # flag > config in the gateway's load_config
    if project_dir is not None:
        env["K3CODE_PROJECT_DIR"] = str(project_dir.resolve())  # config.default_project_dir() in the gateway
    logger.info("launching TUI: %s %s", node, entry)
    _exec_tui([node, str(entry)], env)


def _daemon_gateway_cmd(
    model: str | None,
    permission_mode: Any,
    explicit_project_dir: bool,
) -> tuple[str, Path | None]:
    """The ``K3CODE_GATEWAY_CMD`` for a plain ``k3code`` launch: ``gateway --attach`` when a daemon of this home
    answers, otherwise the private ``gateway --stdio``. ``socket`` is the daemon's socket when attaching."""
    stdio = f"{sys.executable} -m k3code.cli gateway --stdio"
    if os.environ.get("K3CODE_NO_DAEMON", "").strip() not in ("", "0", "false"):
        return stdio, None
    # These configure the gateway process itself; a daemon started long ago runs on its own config and ignores them.
    if model is not None or permission_mode is not None or explicit_project_dir:
        return stdio, None
    from k3code.daemon import socket_path
    from k3code.gateway.auth import daemon_answers

    sock = socket_path()
    if daemon_answers(sock):
        return f"{sys.executable} -m k3code.cli gateway --attach", sock
    return stdio, None


def _find_repo_root() -> Path | None:
    """The k3code root holding tui/dist/entry.js: our own source tree or install, never the cwd (see install_roots)."""
    from k3code.paths import install_roots

    for candidate in install_roots():
        if (candidate / "tui" / "dist" / "entry.js").is_file():
            return candidate
    return None


def _print_version(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    """``--version`` names the build (``0.1.0-src.<sha>``), so two installs of 0.1.0 can be told apart."""
    if not value or ctx.resilient_parsing:
        return
    from k3code._version import build_version

    click.echo(f"k3code, version {build_version()}")
    ctx.exit()


@click.group(invoke_without_command=True)
@click.option(
    "--version",
    is_flag=True,
    expose_value=False,
    is_eager=True,
    callback=_print_version,
    help="Show the version and exit.",
)
@click.pass_context
@click.option(
    "-p",
    "--prompt",
    help="Headless prompt; omit for TUI/REPL. '-' reads it from stdin; piped stdin text is added after it",
)
@click.option("-m", "--model", help="Model override (e.g., 'default', 'cheap')")
@click.option(
    "--permission",
    type=click.Choice(PERMISSION_CHOICES),
    default=None,
    help=PERMISSION_HELP,
)
@click.option("--no-sandbox", "no_sandbox", is_flag=True, help=NO_SANDBOX_HELP)
@click.option("--json", "json_output", is_flag=True, help="Output final result as JSON (headless only)")
@click.option("--session", "session", default=None, help="Session id (journal + transcript name; default: headless)")
@click.option("--resume", is_flag=True, help="Resume the session's saved transcript after a crash (headless)")
@click.option("--config-dir", type=click.Path(path_type=Path), help="Project directory for config")
@click.option("--repl", is_flag=True, help="Force the legacy line REPL instead of the TUI")
@click.option(
    "--max-wait",
    "max_wait",
    type=click.FloatRange(min=0),
    default=None,
    help="Headless: seconds to wait for a provider (offline, or every provider down) before giving up with exit "
    "code 75; 0 waits for ever. Default: reliability.max_wait from the config, else 300",
)
@_max_turns_option
@_max_tool_repetitions_option
def cli(
    ctx: click.Context,
    prompt: str | None,
    model: str | None,
    permission: str | None,
    no_sandbox: bool,
    json_output: bool,
    session: str | None,
    resume: bool,
    config_dir: Path | None,
    repl: bool,
    max_wait: float | None,
    max_turns: int | None,
    max_tool_repetitions: int,
) -> None:
    """k3code — terminal coding agent."""
    from k3code.paths import tighten_home

    _no_sandbox(no_sandbox)
    # Every entry point passes here (the systemd unit runs `k3code daemon`): a $K3CODE_HOME that an older version made
    # 0755 under the usual umask is made 0700 once, before anything reads or writes in it (issue #163).
    if tighten_home():
        logger.info("made %s owner-only (0700)", os.environ.get("K3CODE_HOME") or "~/.k3code")
    if ctx.invoked_subcommand is None:
        if prompt is None and _is_interactive():
            from k3code.setup.onboard import first_run
            from k3code.setup.prompter import InteractivePrompter

            try:
                first_run(InteractivePrompter())  # asks fast/full once while no config exists; never starts the wizard
            except (KeyboardInterrupt, EOFError):
                click.echo("\nSetup interrupted. Run `k3code onboard` any time to set up.")
                raise SystemExit(130) from None
        ctx.invoke(
            main,
            prompt=prompt,
            model=model,
            permission=permission,
            no_sandbox=no_sandbox,
            json_output=json_output,
            session=session,
            resume=resume,
            max_wait=max_wait,
            max_turns=max_turns,
            max_tool_repetitions=max_tool_repetitions,
            config_dir=config_dir,
            repl=repl,
            stdio_flag=False,
        )


@cli.group("prompt")
def prompt_group() -> None:
    """Inspect the system prompt k3code sends."""


@prompt_group.command("dump")
@click.option("--mode", default="interactive", show_default=True, help="interactive|headless|plan|subagent:<type>")
@click.option("--sections", "sections_only", is_flag=True, help="Print the per-section size table instead of the text")
@click.option("--tools", "with_tools", is_flag=True, help="Also print the tool schemas and count them in the table")
@click.option("--hash", "hash_only", is_flag=True, help="Print only the SHA-256 of the prompt")
@click.option("--config-dir", type=click.Path(path_type=Path), help="Project directory for config")
def prompt_dump(mode: str, sections_only: bool, with_tools: bool, hash_only: bool, config_dir: Path | None) -> None:
    """Print the assembled system prompt of a mode, as this project would start it (MCP tool names excluded)."""
    from k3code.prompting import assemble_mode, prompt_hash, section_table, tool_schemas_json

    project_dir = config_dir or Path.cwd()
    try:
        text, sections = assemble_mode(mode, cwd=project_dir, config=_load_config_or_exit(project_dir))
    except ValueError as e:
        raise click.UsageError(str(e)) from None
    tools = tool_schemas_json() if with_tools else ""
    if hash_only:
        click.echo(prompt_hash(text))
        return
    if sections_only:
        click.echo(section_table(sections, tools))
        click.echo(f"sha256 {prompt_hash(text)}")
        return
    click.echo(text, nl=False)
    if tools:
        click.echo(f"\n--- tool schemas ---\n{tools}")


@cli.command("gateway")
@click.option("--stdio", "stdio_flag", is_flag=True, default=True, help="Serve JSON-RPC 2.0 on stdin/stdout")
@click.option("--attach", is_flag=True, help="Bridge stdin/stdout to a running daemon's socket")
@click.option("--socket", "socket_opt", type=click.Path(path_type=Path), help="Daemon socket path")
@click.option("--readonly", is_flag=True, help="With --attach: refuse every request that would change the session")
def gateway(stdio_flag: bool, attach: bool, socket_opt: Path | None, readonly: bool) -> None:
    """Run the JSON-RPC gateway (what the TUI spawns), or attach to the daemon with --attach."""
    if attach:
        import asyncio

        from k3code.daemon import attach_bridge

        sys.exit(asyncio.run(attach_bridge(socket_opt, readonly=readonly)))
    _run_gateway()


@cli.command("acp")
@click.option("-m", "--model", help="Model override (e.g., 'default', 'cheap')")
@click.option("--permission", type=click.Choice(PERMISSION_CHOICES), default=None, help=PERMISSION_HELP)
@click.option("--no-sandbox", "no_sandbox", is_flag=True, help=NO_SANDBOX_HELP)
@click.option("--config-dir", type=click.Path(path_type=Path), help="Project directory for config")
def acp(model: str | None, permission: str | None, no_sandbox: bool, config_dir: Path | None) -> None:
    """Serve the Agent Client Protocol (ACP) on stdin/stdout, for editors and apps that host ACP agents.

    Tool calls the permission mode asks about are put to the client (session/request_permission); none run unanswered.
    To drive another ACP agent from k3code instead, see `k3code acp-run` and the agent_run tool (acp.agents).
    """
    from k3code.acp import run_stdio
    from k3code.permissions import PermissionMode

    _no_sandbox(no_sandbox)
    config = _load_config_or_exit(config_dir or Path.cwd())
    if not config.providers:
        from k3code.setup.onboard import NO_CONFIG_HINT

        click.echo(NO_CONFIG_HINT, err=True)
        sys.exit(78)  # EX_CONFIG
    if model and (err := _use_model_key(config, model)):
        raise click.ClickException(err)
    if permission:
        mode = PermissionMode(permission)
    else:
        mode = _permission_from_config("permission_mode", config.permission_mode)
    run_stdio(config, mode, model)


@cli.command("classify")
@click.option(
    "--timeout",
    type=click.FloatRange(min=0, min_open=True, max=300),
    default=None,
    help="Seconds to wait for the verdict (default: permissions.classifier.timeout_s of your config).",
)
def classify_cmd(timeout: float | None) -> None:
    """Judge one tool call with auto mode's permission classifier, for another program.

    Reads one JSON object from stdin: {"tool": str, "arguments": object, "cwd": str, "user_messages": [str]}. Writes
    one JSON line: {"verdict": "allow"|"block"|"none", "reason": str}; "none" means no verdict (a timeout, an
    unreadable reply, no usable provider, a call too long to judge). Exit status 2: invalid input. Only your own config
    is read, not the project's.
    """
    from k3code.permissions.classify_cmd import run

    sys.exit(run(_load_config_or_exit, timeout))


@cli.command("acp-run")
@click.argument("agent")
@click.argument("prompt")
@click.option("--config-dir", type=click.Path(path_type=Path), help="Project directory for config")
def acp_run(agent: str, prompt: str, config_dir: Path | None) -> None:
    """Run PROMPT on AGENT (an ACP agent from acp.agents in the user config) and print its answer.

    The agent runs sandboxed, without provider keys. Its permission requests follow k3code's permission rules; one
    they would ask about is rejected (nobody is asked).
    """
    import asyncio

    from k3code.acp_bridge import agent_workdir, enabled_agents, permission_handler, render, run_agent
    from k3code.permissions.state import PermissionState

    project_dir = config_dir or Path.cwd()
    config = _load_config_or_exit(project_dir)
    cfg = enabled_agents(config).get(agent)
    if cfg is None:
        raise click.ClickException(f"no enabled ACP agent {agent!r} in acp.agents of the user config")
    mode = _permission_from_config("permission_mode", config.headless_permission or config.permission_mode)
    perms = PermissionState(mode=mode, cwd=Path.cwd(), project_dir=project_dir)
    workdir = agent_workdir(cfg, Path.cwd())
    permission = permission_handler(perms, None, headless=True, agent=agent, workdir=workdir)
    try:
        result = asyncio.run(run_agent(cfg, prompt, cwd=Path.cwd(), permission=permission))
    except Exception as e:  # noqa: BLE001 - AcpError, RpcError, SandboxRefused, an unresolved secret
        raise click.ClickException(f"ACP agent {agent}: {e}") from None
    click.echo(render(result))


@cli.command("attach")
@click.argument("session_id")
@click.option("--readonly", is_flag=True, help="Watch only: prompts and approvals from this window are refused")
@click.option("--socket", "socket_opt", type=click.Path(path_type=Path), help="Daemon socket path")
def attach_cmd(session_id: str, readonly: bool, socket_opt: Path | None) -> None:
    """Open the TUI on a session that runs in the daemon (what /bg --pane and /fork --pane start in a pane)."""
    cmd = f"{sys.executable} -m k3code.cli gateway --attach" + (" --readonly" if readonly else "")
    if socket_opt:
        cmd += f" --socket {shlex.quote(str(socket_opt))}"
    # K3CODE_TUI_CWD, as `k3code agents` sends it: only sessions this TUI creates use it (/new, the fresh session when
    # <session_id> is unknown); session.resume carries no cwd and /bg prefers the attached session's own cwd, so the
    # resumed session and where it runs stay as they are. Set explicitly: an inherited value would name another shell.
    _launch_tui(
        env_extra={"K3CODE_GATEWAY_CMD": cmd, "K3CODE_TUI_RESUME": session_id, "K3CODE_TUI_CWD": os.getcwd()},
        require=True,
    )


@cli.group("agents", invoke_without_command=True)
@click.option("--readonly", is_flag=True, help="Watch only: prompts and approvals from this window are refused")
@click.option("--socket", "socket_opt", type=click.Path(path_type=Path), help="Daemon socket path")
@click.pass_context
def agents_cmd(ctx: click.Context, readonly: bool, socket_opt: Path | None) -> None:
    """Open the TUI on the daemon with the agent view showing (every session by state)."""
    if ctx.invoked_subcommand is not None:
        return
    cmd = f"{sys.executable} -m k3code.cli gateway --attach" + (" --readonly" if readonly else "")
    if socket_opt:
        cmd += f" --socket {shlex.quote(str(socket_opt))}"
    # An empty K3CODE_TUI_RESUME: an inherited one would resume that session instead of starting fresh.
    # K3CODE_TUI_CWD: the session the TUI forges is this shell's project, not the daemon's launch directory.
    _launch_tui(
        env_extra={
            "K3CODE_GATEWAY_CMD": cmd,
            "K3CODE_TUI_RESUME": "",
            "K3CODE_TUI_VIEW": "agents",
            "K3CODE_TUI_CWD": os.getcwd(),
        },
        require=True,
    )


@agents_cmd.command("export")
@click.option("--target", default="claude-code", help="Harness to write agent files for: claude-code or opencode")
@click.option("--scope", type=click.Choice(["project", "user"]), default="project", help="This project or your home")
@click.option("--dry-run", is_flag=True, help="Print what would happen; change nothing")
@click.option("--force", is_flag=True, help="Also overwrite k3-*.md files that k3code did not write")
@click.option(
    "--model",
    "model_specs",
    multiple=True,
    metavar="TIER=PROVIDER/MODEL",
    help="OpenCode only: model for agents of TIER (repeatable); unset tiers inherit the session's model",
)
def agents_export_cmd(target: str, scope: str, dry_run: bool, force: bool, model_specs: tuple[str, ...]) -> None:
    """Write the agent roster as Claude Code or OpenCode agent files (<agents dir>/k3-<name>.md)."""
    from k3code.commands.agents_export import export_failed, export_lines
    from k3code.subagents.export_opencode import parse_models

    try:
        models = parse_models(model_specs)
        lines = export_lines(Path.cwd(), target=target, scope=scope, dry_run=dry_run, force=force, models=models)
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    click.echo("\n".join(lines))
    if export_failed(lines):
        sys.exit(1)


@cli.group("recipe")
def recipe_group() -> None:
    """Recipe files: a prompt with typed parameters, run headless (see README, Recipe files)."""


def _recipe(ref: str, project_dir: Path | None = None) -> Any:
    from k3code.recipes_file import RecipeError, resolve

    try:
        return resolve(ref, project_dir or Path.cwd())
    except RecipeError as e:
        raise click.ClickException(str(e)) from None


def _recipe_prompt(ref: str, params: tuple[str, ...], project_dir: Path | None) -> tuple[Any, str]:
    from k3code.recipes_file import RecipeError, bind, parse_param_args, render

    recipe = _recipe(ref, project_dir)
    ask = (lambda p: click.prompt(f"{p.key} ({p.description or p.input_type})")) if _is_interactive() else None
    try:
        return recipe, render(recipe, bind(recipe, parse_param_args(params), ask=ask))
    except RecipeError as e:
        raise click.ClickException(str(e)) from None


@recipe_group.command("list")
@click.option("--config-dir", type=click.Path(path_type=Path), help="Project directory for config")
def recipe_list(config_dir: Path | None) -> None:
    """Every recipe found: name, title, source."""
    from k3code.recipes_file import RecipeError, discover, load

    for name, (path, source) in sorted(discover(config_dir or Path.cwd()).items()):
        try:
            title = load(path, source).title
        except RecipeError:
            title = "(invalid: `k3code recipe validate` says why)"
        click.echo(f"{name}\t{title}\t{source}")


@recipe_group.command("validate")
@click.option("--config-dir", type=click.Path(path_type=Path), help="Project directory for config")
@click.argument("ref")
def recipe_validate(ref: str, config_dir: Path | None) -> None:
    """Check a recipe (NAME or PATH); every problem is listed, exit 1 when there is one."""
    from k3code.recipes_file import RecipeError, resolve

    try:
        recipe = resolve(ref, config_dir or Path.cwd())
    except RecipeError as e:
        click.echo("\n".join(f"error: {p}" for p in e.problems), err=True)
        sys.exit(1)
    click.echo(f"ok: {recipe.name} ({recipe.source})")


@recipe_group.command("explain")
@click.option("--config-dir", type=click.Path(path_type=Path), help="Project directory for config")
@click.argument("ref")
def recipe_explain(ref: str, config_dir: Path | None) -> None:
    """Title, description and the parameters of a recipe."""
    from k3code.recipes_file import explain_lines

    click.echo("\n".join(explain_lines(_recipe(ref, config_dir))))


@recipe_group.command("render")
@click.argument("ref")
@click.option("--param", "params", multiple=True, metavar="KEY=VALUE", help="A parameter value (repeatable)")
@click.option("--config-dir", type=click.Path(path_type=Path), help="Project directory for config")
def recipe_render(ref: str, params: tuple[str, ...], config_dir: Path | None) -> None:
    """Print the final prompt; runs nothing."""
    click.echo(_recipe_prompt(ref, params, config_dir)[1])


@recipe_group.command("run")
@click.argument("ref")
@click.option("--param", "params", multiple=True, metavar="KEY=VALUE", help="A parameter value (repeatable)")
@click.option("-m", "--model", help="Model override (wins over the recipe's tier)")
@click.option("--json", "json_output", is_flag=True, help="Output final result as JSON")
@click.option("--session", "session", default=None, help="Session id (journal + transcript name)")
@click.option("--config-dir", type=click.Path(path_type=Path), help="Project directory for config")
@_max_turns_option
@_max_tool_repetitions_option
def recipe_run(
    ref: str,
    params: tuple[str, ...],
    model: str | None,
    json_output: bool,
    session: str | None,
    config_dir: Path | None,
    max_turns: int | None,
    max_tool_repetitions: int,
) -> None:
    """Render a recipe and run it as `k3code -p` does, with the same exit codes."""
    import asyncio

    from k3code import trust

    recipe, prompt = _recipe_prompt(ref, params, config_dir)
    project_dir = config_dir or Path.cwd()
    config = _load_config_or_exit(project_dir)
    if trust.decision(project_dir) in (trust.UNDECIDED, trust.DECLINED):
        click.echo(f"k3code: ignoring {trust.subject(project_dir)} (not trusted; `k3code trust` applies it)", err=True)
    if not config.providers:
        from k3code.setup.onboard import NO_CONFIG_HINT

        click.echo(NO_CONFIG_HINT, err=True)
        sys.exit(78)
    if max_turns is not None:
        config.max_turns = max_turns
    if (
        recipe.max_turns is not None
    ):  # a recipe can only lower the limit (flag or config; 0 = unlimited), never raise it
        config.max_turns = min(recipe.max_turns, config.max_turns) if config.max_turns > 0 else recipe.max_turns
    if config.headless_permission:
        permission_mode = _permission_from_config("headless_permission", config.headless_permission)
    else:
        permission_mode = _permission_from_config("permission_mode", config.permission_mode)
    result = asyncio.run(
        _run_headless(
            prompt,
            model=model,
            tier=recipe.tier,
            permission_mode=permission_mode,
            config=config,
            json_output=json_output,
            session=session,
            project_dir=project_dir,
            max_tool_repetitions=max_tool_repetitions,
        )
    )
    _exit_headless(result, json_output)


def _exit_headless(result: dict[str, Any] | None, json_output: bool) -> NoReturn:
    """Print a headless run's result and exit: 0 done, 75 gave up waiting for a provider, else 1."""
    if json_output and result:
        print(json.dumps(result, ensure_ascii=False))
    elif result:
        if result.get("text") and not result["text"].endswith("\n"):
            sys.stdout.write("\n")  # the streamed answer: end it so the shell prompt starts on its own line
        if "error" in result:
            click.echo(f"k3code: error: {result.get('message') or result['error']}", err=True)
    if result and "error" not in result:
        sys.exit(0)
    sys.exit(75 if result and result.get("error") == "gave_up" else 1)  # EX_TEMPFAIL: a scheduler tries again


@cli.command("tail")
@click.argument("subagent_id")
@click.option("--socket", "socket_opt", type=click.Path(path_type=Path), help="Daemon socket path")
def tail_cmd(subagent_id: str, socket_opt: Path | None) -> None:
    """Follow a sub-agent of the daemon, read-only (what fan-out opens per child with autonomy.fanout.panes)."""
    import asyncio

    from k3code.daemon import tail_subagent

    sys.exit(asyncio.run(tail_subagent(subagent_id, socket_opt)))


@cli.command("daemon")
def daemon_cmd() -> None:
    """Run the long-lived host: sessions keep running while no TUI is attached (systemd: Type=notify)."""
    import asyncio

    from k3code.config import default_project_dir
    from k3code.daemon import DaemonAlreadyRunning, run_daemon

    _configure_service_logging()
    _load_config_or_exit(default_project_dir())  # before the lock and the restart count; run_daemon loads its own
    try:
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(run_daemon())
    except DaemonAlreadyRunning as e:
        click.echo(f"k3code daemon: {e}. Use `k3code attach`, or `k3code service restart` to restart it.", err=True)
        raise SystemExit(75) from e  # EX_TEMPFAIL


@cli.group("service")
def service_group() -> None:
    """Manage the systemd user unit for the daemon."""


@service_group.command("install")
@click.option("--dry-run", is_flag=True, help="Print what would happen; change nothing")
def service_install(dry_run: bool) -> None:
    from k3code import service

    try:
        click.echo("\n".join(service.install(dry_run=dry_run)))
    except service.ServiceError as e:
        raise click.ClickException(str(e)) from e


@service_group.command("uninstall")
@click.option("--dry-run", is_flag=True, help="Print what would happen; change nothing")
def service_uninstall(dry_run: bool) -> None:
    from k3code import service

    click.echo("\n".join(service.uninstall(dry_run=dry_run)))


@service_group.command("status")
def service_status() -> None:
    from k3code import service

    click.echo("\n".join(service.status()))


@service_group.command("restart")
def service_restart() -> None:
    """Restart the daemon unit. Also clears the start limit a crash loop hit."""
    from k3code import service

    try:
        service.restart()
    except service.ServiceError as e:
        raise click.ClickException(str(e)) from e
    click.echo(f"restarted {service.UNIT_NAME}")


@cli.command("doctor")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
@click.option("--no-probe", is_flag=True, help="Skip network probes")
@click.option("--install", "install_subset", is_flag=True, help="Install-time subset: warnings only, always exit 0")
def doctor_cmd(as_json: bool, no_probe: bool, install_subset: bool) -> None:
    """Health checks with fix hints. Exit status 1 when any check fails."""
    import asyncio

    from k3code import doctor

    if install_subset:
        checks = doctor.install_subset()
        click.echo(doctor.to_json(checks) if as_json else doctor.format_report(checks))
        return
    logging.getLogger("httpx").setLevel(logging.WARNING)
    checks = asyncio.run(doctor.run_checks(_load_config_or_exit(Path.cwd()), probe=not no_probe))
    click.echo(doctor.to_json(checks) if as_json else doctor.format_report(checks))
    sys.exit(1 if doctor.summary(checks)[doctor.FAIL] else 0)


@cli.command("stats")
@click.option("--by", type=click.Choice(["day", "session", "turn"]), default="day")
@click.option("--days", type=int, default=None, help="Only the last N days")
@click.option("--json", "as_json", is_flag=True)
def stats_cmd(by: str, days: int | None, as_json: bool) -> None:
    """Usage per day or session from $K3CODE_HOME/usage.db."""
    from k3code.daemon import k3_home
    from k3code.usage import UsageDB, format_stats

    rows = UsageDB(k3_home() / "usage.db").aggregate(by, days=days)
    click.echo(json.dumps(rows, indent=2) if as_json else format_stats(rows, by))


def _session_export_options(fn: Any) -> Any:
    for opt in reversed(
        (
            click.argument("path", required=False, type=click.Path(path_type=Path)),
            click.option("--all", "all_sessions", is_flag=True, help="Export every session"),
            click.option("--session", "session_id", help="Export one session by id"),
            click.option("--settings-only", is_flag=True),
            click.option("--session-only", is_flag=True),
        )
    ):
        fn = opt(fn)
    return fn


def _session_export(
    path: Path | None, all_sessions: bool, session_id: str | None, settings_only: bool, session_only: bool
) -> None:
    from k3code.bundle import BundleError
    from k3code.commands.session_export import run_session_export
    from k3code.gateway.sessions import SessionStore
    from k3code.paths import home

    store = SessionStore(home() / "sessions.db")
    try:
        recent = store.most_recent()
        out, manifest = run_session_export(
            store,
            Path.cwd(),
            path=str(path) if path else None,
            all_sessions=all_sessions,
            session=session_id,
            current=recent.session_id if recent else None,
            settings_only=settings_only,
            session_only=session_only,
        )
    except BundleError as e:
        raise click.ClickException(str(e)) from e
    finally:
        store.close()
    c = manifest["contents"]
    click.echo(
        f"Exported {len(c['sessions'])} session(s), {len(c['settings'])} settings file(s) to {out} (secrets redacted)."
    )


@cli.command("session-export")
@_session_export_options
def session_export_cmd(
    path: Path | None, all_sessions: bool, session_id: str | None, settings_only: bool, session_only: bool
) -> None:
    """Write a .k3bundle (settings with secrets redacted + sessions)."""
    _session_export(path, all_sessions, session_id, settings_only, session_only)


@cli.command("database-export")
@_session_export_options
def database_export_cmd(
    path: Path | None, all_sessions: bool, session_id: str | None, settings_only: bool, session_only: bool
) -> None:
    """Same as session-export."""
    _session_export(path, all_sessions, session_id, settings_only, session_only)


@cli.command("export")
@_session_export_options
def export_cmd(
    path: Path | None, all_sessions: bool, session_id: str | None, settings_only: bool, session_only: bool
) -> None:
    """Deprecated name of session-export (kept so scripts keep working)."""
    click.echo("k3code export moved to k3code session-export; this name will go away.", err=True)
    _session_export(path, all_sessions, session_id, settings_only, session_only)


@cli.command("import")
@click.argument("path", type=click.Path(path_type=Path))
@click.option("--yes", "-y", is_flag=True, help="Do not ask for confirmation (headless)")
@click.option("--settings-only", is_flag=True)
@click.option("--session-only", is_flag=True)
@click.option(
    "--trust-bundle",
    is_flag=True,
    help="Also apply MCP servers, permission rules, provider endpoints and hooks without asking (--yes does not)",
)
def import_cmd(path: Path, yes: bool, settings_only: bool, session_only: bool, trust_bundle: bool) -> None:
    """Import a .k3bundle: merge settings (existing config backed up) and sessions.

    MCP servers, permission rules, provider endpoints and hooks are asked for one by one in a terminal; without one
    (and without --trust-bundle) they are skipped with a warning.
    """
    from k3code.bundle import BundleError, apply_bundle, read_bundle
    from k3code.gateway.sessions import SessionStore
    from k3code.paths import home

    try:
        bundle = read_bundle(path)
    except BundleError as e:
        raise click.ClickException(str(e)) from e
    click.echo(bundle.describe())
    if not yes:
        click.confirm("Import this bundle? Existing config is backed up first.", abort=True)
    store = SessionStore(home() / "sessions.db")
    try:
        rep = apply_bundle(
            bundle,
            store=store,
            cwd=Path.cwd(),
            settings=not session_only,
            sessions=not settings_only,
            accept=_confirm_item if _is_interactive() else None,
            trust_bundle=trust_bundle,
        )
    except (BundleError, ValueError) as e:
        raise click.ClickException(str(e)) from e
    finally:
        store.close()
    click.echo("Imported.\n" + rep.describe())


def _confirm_item(item: Any) -> bool:
    click.echo(item.text())
    return click.confirm(f"Apply {item.key}?", default=False)


def _answers_prompter(path: Path) -> Any:
    """The prompter for an answers file; a file that is not valid is a usage error naming it, not a traceback."""
    from k3code.setup.prompter import AnswerPrompter, AnswersError

    try:
        return AnswerPrompter.from_file(path)
    except AnswersError as e:
        raise click.UsageError(f"{path}: {e}") from None


@cli.command("setup")
@click.option("--step", "step", help="Re-run a single step (welcome, about, system, usage, providers, tiers, ...)")
@click.option("--non-interactive", is_flag=True, help="Take every answer from --answers")
@click.option("--answers", type=click.Path(path_type=Path, exists=True, dir_okay=False), help="YAML answers file")
@click.option("--restart", is_flag=True, help="Ignore saved progress and start over")
@click.option("--no-probe", is_flag=True, help="Skip live provider/integration tests")
def setup_cmd(step: str | None, non_interactive: bool, answers: Path | None, restart: bool, no_probe: bool) -> None:
    """Guided, resumable first-run setup."""
    from k3code.setup.prompter import AnswersError, InteractivePrompter
    from k3code.setup.wizard import run_setup

    if non_interactive:
        if answers is None:
            raise click.UsageError("--non-interactive needs --answers FILE")
        p: Any = _answers_prompter(answers)
    elif answers is None and not _is_interactive():
        raise click.UsageError("`k3code setup` needs a terminal; pass --answers FILE to run it without prompts")
    else:
        p = _answers_prompter(answers) if answers else InteractivePrompter()
    try:
        run_setup(p, only_step=step, restart=restart, do_probe=not no_probe)
    except AnswersError as e:
        raise click.UsageError(f"{answers}: {e}") from None
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    except (KeyboardInterrupt, EOFError):
        click.echo("\nInterrupted; progress saved. Re-run `k3code setup` to resume.")
        raise SystemExit(130) from None


@cli.command("onboard")
@click.option(
    "--answers", type=click.Path(path_type=Path, exists=True, dir_okay=False), help="YAML answers file (no prompts)"
)
@click.option("--no-probe", is_flag=True, help="Skip the live models call")
def onboard_cmd(answers: Path | None, no_probe: bool) -> None:
    """Guided first-run setup: fast (API endpoint + key) or full. Run it any time."""
    from k3code.setup.onboard import run_onboarding
    from k3code.setup.prompter import AnswersError, InteractivePrompter, Prompter

    if answers is None and not _is_interactive():
        raise click.UsageError("`k3code onboard` needs a terminal; pass --answers FILE to run it without prompts")
    p: Prompter = _answers_prompter(answers) if answers else InteractivePrompter()
    try:
        run_onboarding(p, do_probe=not no_probe)
    except AnswersError as e:
        raise click.UsageError(f"{answers}: {e}") from None
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    except (KeyboardInterrupt, EOFError):
        click.echo("\nInterrupted. Run `k3code onboard` again to finish.")
        raise SystemExit(130) from None


def _unusable_source(src: Path) -> str:
    """Why the recorded source checkout cannot be updated from: the path, and what is wrong with it."""
    why = "does not exist (moved or deleted?)" if not src.exists() else "is not a git checkout (it has no .git)"
    return (
        f"this install is built from {src}, which {why}. Put the checkout back there, or set update.source in "
        "config.yaml to where it is now"
    )


@cli.command("update")
@click.option("--check", is_flag=True, help="Only report current and latest version")
@click.option("--yes", "-y", is_flag=True, help="Do not ask for confirmation")
@click.option("--channel", type=click.Choice(["stable", "dev"]), help="Release channel (default: update.channel)")
@click.option("--from-source", is_flag=True, help="git pull the source checkout and rebuild")
@click.option("--no-pull", is_flag=True, help="With --from-source: rebuild without git pull (you pulled the clone)")
@click.option("--rollback", "do_rollback", is_flag=True, help="Switch back to the previous version")
@click.option(
    "--allow-unpinned",
    is_flag=True,
    help="Install a release that ships no locked requirements file (its dependencies resolve from PyPI)",
)
def update_cmd(
    check: bool,
    yes: bool,
    channel: str | None,
    from_source: bool,
    no_pull: bool,
    do_rollback: bool,
    allow_unpinned: bool,
) -> None:
    """Update to the latest release (smoke-tested, auto-rollback) or roll back.

    Whenever there is no release to fetch (none published yet, or a private repository and no token), an install
    built from a checkout (`install.sh --from-source`) updates from that checkout, and an install made with
    `install.sh --from-git` (the default) rebuilds from the newest commit of the branch or tag it was made from
    (`update.url`, default: the GitHub repository `update.repo`)."""
    import httpx

    from k3code import update as upd

    if do_rollback:
        res = upd.rollback()
        click.echo(res.message)
        raise SystemExit(0 if res.ok else 1)
    cfg = upd.update_settings()
    cur = upd.current_version()
    daemon_behind = upd.stale_daemon_build()
    block = upd.current_lines(cur, daemon_behind, "daemon:  ")  # `current:`, and the daemon's build if it is behind
    rel = None
    git_ref = None
    if not from_source:
        denied = ""
        try:
            rel = upd.fetch_latest(channel or cfg["channel"], cfg["repo"], upd.github_token(), cfg["api"])
        except Exception as e:  # noqa: BLE001  # any API failure: the checkout or the git ref below still works
            denied = str(e)
        if rel is None:
            src = upd.source_checkout()
            if src is not None and (src / ".git").exists():
                click.echo(
                    f"{denied or 'No release has been published yet'}.\nThis install is built from {src}: using it."
                )
                from_source = True
            elif (git_ref := upd.git_ref()) is not None:
                click.echo(
                    f"{denied or 'No release has been published yet'}.\n"
                    f"This install was made from git ({git_ref} of {cfg['url']}): checking it."
                )
            elif src is not None:  # recorded, but gone: say where it was expected, not only why no release came
                raise click.ClickException(f"{_unusable_source(src)}{f' ({denied})' if denied else ''}")
            else:
                raise click.ClickException(
                    denied
                    or "no releases found on this channel, and this install keeps no checkout or git ref to update "
                    f"from. Reinstall with {upd.installer_command('--from-git')} (it can update itself from then on), "
                    "or set update.source in config.yaml to a k3code checkout"
                )
    if git_ref is not None:
        try:
            head = upd.remote_head(cfg["url"], git_ref)
        except upd.SourceUpdateError as e:
            raise click.ClickException(str(e)) from e
        retry_k3d = upd.k3d_retry_due()  # the installer builds a missing k3d into the version it reuses
        if upd.is_commit_sha(git_ref) and not retry_k3d:
            click.echo(
                f"{block}\nThis install is pinned to commit {git_ref[:12]}: there is nothing to update. "
                f"Reinstall with {upd.installer_command('--from-git --ref Main')} to follow a branch."
            )
            return
        click.echo(f"{block}\nlatest:  {head[:7]} ({git_ref})")
        if check:
            return
        have = upd.installed_sha()
        same = bool(have and head.startswith(have))
        if same and not retry_k3d:
            click.echo(upd.up_to_date(daemon_behind, "Already up to date."))
            return
        if same:
            click.echo("The k3d sidecar of this version is not built: running the installer again to build it.")
        if not yes:
            click.confirm(f"{'Rebuild' if same else 'Update to'} {head[:7]} ({git_ref})?", abort=True)
        try:
            ver = upd.update_from_git(cfg["url"], git_ref)
        except upd.SourceUpdateError as e:
            raise click.ClickException(str(e)) from e
        if ver == cur and same:  # the installer reused the active version and built k3d into it (no switch)
            click.echo(upd.up_to_date(daemon_behind, f"Already up to date ({ver})."))
            built = not upd.k3d_retry_due()
            click.echo("The k3d sidecar is built." if built else "The k3d sidecar still did not build (see above).")
            return
        if ver == cur:  # the installer's own fetch failed and it fell back to the installed build of the ref
            raise click.ClickException(
                f"the installer could not fetch {git_ref} and kept the installed {ver}: nothing was changed. "
                "Try again later."
            )
    elif from_source:
        src = upd.source_checkout()
        if src is None:
            raise click.ClickException("no source checkout known; set update.source in config.yaml")
        if not (src / ".git").exists():
            raise click.ClickException(_unusable_source(src))
        click.echo(f"{block}\nsource: {src}")
        if check:
            return
        if not yes:
            click.confirm("rebuild from the checkout?" if no_pull else "git pull and rebuild?", abort=True)
        try:
            ver = upd.update_from_source(src, pull=not no_pull)
        except upd.SourceUpdateError as e:
            raise click.ClickException(str(e)) from e
        if ver == cur:  # the checkout builds the version that is already active
            click.echo(upd.up_to_date(daemon_behind, f"Already up to date ({ver})."))
            return
    else:
        assert rel is not None
        click.echo(f"{block}\nlatest:  {rel.version}\n\n{rel.body.strip()[:2000]}")
        if check or not upd.is_newer(rel.version, cur):
            if not check:
                click.echo(upd.up_to_date(daemon_behind, "Already up to date."))
            return
        if not yes:
            click.confirm(f"Update to {rel.version}?", abort=True)
        try:
            upd.install_release(rel, upd.github_token(), allow_unpinned=allow_unpinned)
        except upd.IntegrityError as e:
            raise click.ClickException(f"update refused: {e}. Nothing was installed.") from e
        except upd.ReleaseBuildError as e:
            raise click.ClickException(f"update failed: {e}\nNothing was activated.") from e
        except (OSError, ValueError, httpx.HTTPError) as e:
            raise click.ClickException(f"update failed: {e}. Nothing was activated.") from e
        ver = rel.version
    try:
        warnings = upd.vet_staged(ver)  # refuses a version that lost the TUI; nothing is switched or pruned then
    except upd.SourceUpdateError as e:
        raise click.ClickException(str(e)) from e
    res = upd.activate(ver)
    click.echo(res.message)
    if res.ok:
        for line in warnings:
            click.echo(line)
        upd.prune()
    raise SystemExit(0 if res.ok else 1)


@cli.command("trust")
@click.argument("path", required=False, type=click.Path(path_type=Path, file_okay=False))
@click.option("--revoke", is_flag=True, help="Forget the answer: the project config is ignored again until trusted")
def trust_cmd(path: Path | None, revoke: bool) -> None:
    """Trust a project's .k3code/config.yaml (PATH, default: the current directory).

    Its MCP servers, permission rules and providers apply from the next start. Headless and piped runs ignore a
    project config that is not trusted; an interactive open asks again when the file changes.
    """
    from k3code import trust

    project_dir = path or Path.cwd()
    where = trust.subject(project_dir)
    if revoke:
        if trust.revoke(project_dir):
            click.echo(f"trust revoked for {where}: it is ignored until you trust it again")
        else:
            click.echo(f"no trust answer is recorded for {where}")
        return
    if (why := trust.problem(project_dir)) is not None:
        click.echo(f"{where} cannot be trusted: {why}. Fix it first.", err=True)
        raise SystemExit(1)
    lines = trust.summary(project_dir)
    if lines is None:
        click.echo(f"no project settings in {where}; nothing to trust")
        return
    click.echo(f"{where} changes how k3code runs in this project:")
    for line in lines:
        click.echo(f"  - {line}")
    trust.record(project_dir, trusted=True)
    click.echo("trusted: the project config applies from the next start")


@cli.group("term")
def term_group() -> None:
    """Shell integration: ask k3code from your shell with @k3; one session per terminal window."""


@term_group.command("init")
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
@click.option("--name", default=None, help="One named session shared by every window (1-64 of A-Z a-z 0-9 . _ -)")
@click.option("--prefix", default="@k3", show_default=True, help="Name of the shell function")
def term_init(shell: str, name: str | None, prefix: str) -> None:
    """Print the shell code that defines @k3: eval "$(k3code term init bash)" (fish: k3code term init fish | source).

    Without --name every window gets its own session, resumed on each @k3 call. Shell history is never sent.
    """
    from k3code import term

    try:
        click.echo(term.snippet(shell, name=name, prefix=prefix), nl=False)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from None


@term_group.command("run")
@click.option("--name", default=None, help="Use the named session")
@click.option("--key", default=None, help="Terminal window key (default: $K3_TERM_SESSION, set by the snippet)")
@click.option("--json", "json_output", is_flag=True, help="Output the final result as JSON")
@click.argument("words", nargs=-1)
@click.pass_context
def term_run(ctx: click.Context, name: str | None, key: str | None, json_output: bool, words: tuple[str, ...]) -> None:
    """Send PROMPT to this terminal's session (created on first use, continued afterwards); piped stdin is the prompt
    when no words are given. Exits with the headless run's code."""
    from k3code import term

    try:
        sid, _existed = term.resolve(term.map_key(name=name, key=key or os.environ.get(term.KEY_ENV)))
    except ValueError as exc:
        raise click.UsageError(str(exc)) from None
    prompt = " ".join(words).strip()
    if not words:  # stdin is the prompt only when no words are given; a lone "-" is the text "-"
        if sys.stdin is None or sys.stdin.isatty() or not (prompt := _read_stdin(wait=None).strip()):
            raise click.UsageError("no prompt: give one as arguments or pipe it on stdin")
    elif not prompt:
        raise click.UsageError("no prompt: give one as arguments or pipe it on stdin")
    try:
        with term.session_locked(sid):  # two calls on one session at once would interleave its transcript
            ctx.invoke(
                main,
                prompt=prompt,
                model=None,
                permission=None,
                no_sandbox=False,
                json_output=json_output,
                session=sid,
                resume=False,
                max_wait=None,
                config_dir=None,
                repl=False,
                stdio_flag=False,
                continue_session=True,  # every call continues this terminal's conversation (a new one starts empty)
            )
    except term.SessionBusy:
        click.echo("session busy: another `@k3` call is still running in this session", err=True)
        ctx.exit(75)


@term_group.command("info")
@click.option("--name", default=None, help="Show the named session")
def term_info(name: str | None) -> None:
    """One line for a shell prompt: the session and its message count. Prints nothing when there is no session."""
    from k3code import term

    try:
        sid = term.lookup(term.map_key(name=name, key=os.environ.get(term.KEY_ENV)))
    except ValueError:
        return
    if sid:
        click.echo(f"k3:{name or sid.removeprefix('term-')[:6]} ({term.message_count(sid)} msgs)")


@cli.command("config-edit")
@click.option("--project", is_flag=True, help="Edit the project config instead of the user config")
def config_edit_cmd(project: bool) -> None:
    """Open the user (or project) config in $EDITOR."""
    from k3code.commands.config_cmd import open_editor, target_path

    raise SystemExit(open_editor(target_path(Path.cwd(), project)))


@cli.command("memory")
@click.argument("action", type=click.Choice(["edit", "list"]), default="list")
@click.option("--user", is_flag=True, help="User memory instead of project memory")
def memory_cmd(action: str, user: bool) -> None:
    """List the memory files the prompt reads here (the same listing as /memory), or open one in $EDITOR."""
    from k3code.commands.config_cmd import open_editor
    from k3code.commands.memory_cmd import memory_listing
    from k3code.memory import project_memory_path, user_memory_path

    target = user_memory_path() if user else project_memory_path(Path.cwd())
    if action == "edit":
        raise SystemExit(open_editor(target))
    click.echo(memory_listing(Path.cwd(), _load_config_or_exit(Path.cwd()))[0])


@cli.group("learned")
def learned_group() -> None:
    """See and forget what k3code learned (the same as /learned)."""


@learned_group.command("list")
def learned_list() -> None:
    """List learned gotchas, notes, preferences and overlays with an id each."""
    from k3code.commands.learned_cmd import list_text

    click.echo(list_text(Path.cwd()))


@learned_group.command("forget")
@click.argument("item_id")
def learned_forget(item_id: str) -> None:
    """Forget one learned item by the id `k3code learned list` shows."""
    from k3code.commands.learned_cmd import _experiments, forget_text

    click.echo(forget_text(Path.cwd(), item_id, _experiments(None)))


# ── schedule (cron jobs) ──────────────────────────────────────────────


def _scheduler_db() -> Any:
    from k3code.automation.clock import SystemClock
    from k3code.automation.scheduler import JobScheduler
    from k3code.automation.store import AutomationDB
    from k3code.daemon import k3_home

    db = AutomationDB(k3_home() / "automation.db")
    return db, JobScheduler(db, None, SystemClock())  # type: ignore[arg-type]  # CRUD only; the daemon runs jobs


@cli.group("schedule", invoke_without_command=True)
@click.option("--no-ui", is_flag=True, help="Never open the menu")
@click.pass_context
def schedule_group(ctx: click.Context, no_ui: bool) -> None:
    """Manage cron jobs (the daemon runs them; changes are picked up within seconds). Alone it opens a menu."""
    if ctx.invoked_subcommand is None:
        _bare_menu(ctx, "schedule", no_ui)


@schedule_group.command("add")
@click.argument("expr")
@click.argument("prompt", nargs=-1, required=True)
@click.option("--cwd", type=click.Path(path_type=Path), default=None, help="Working directory for the run")
@click.option("--model", default="", help="Model key / tier for the run")
@click.option("--name", default="", help="Job name")
@click.option("--yolo", is_flag=True, help="Run without permission prompts (hardline and path guards still apply)")
@click.option("--fresh", is_flag=True, help="A new session every run (default: every run continues one session)")
def schedule_add(
    expr: str, prompt: tuple[str, ...], cwd: Path | None, model: str, name: str, yolo: bool, fresh: bool
) -> None:
    """Add a job: EXPR is a cron expression, an interval (30m) or `daily 09:00`."""
    from k3code.automation.cronexpr import ScheduleError
    from k3code.commands.schedule import schedule_added

    db, sched = _scheduler_db()
    workdir = str((cwd or Path.cwd()).expanduser().resolve())
    try:
        job = sched.add(
            prompt=" ".join(prompt),
            schedule=expr,
            name=name,
            model=model,
            cwd=workdir,
            permission_mode="yolo" if yolo else "auto",
            yolo_ok=yolo,
            fresh=fresh,
        )
    except ScheduleError as e:
        hint = "For natural language ('every weekday at 9') use /schedule add inside k3code."
        raise click.ClickException(f"{e}\n{hint}") from e
    click.echo(schedule_added(job, expr, workdir))
    db.close()


@schedule_group.command("list")
def schedule_list() -> None:
    """Show jobs with their recent run history."""
    import time

    from k3code.automation.scheduler import format_jobs

    db, _ = _scheduler_db()
    click.echo(format_jobs(db, time.time()))
    db.close()


def _schedule_action(name: str, ref: str) -> None:
    db, sched = _scheduler_db()
    fn = {"rm": sched.remove, "pause": sched.pause, "resume": sched.resume, "run": sched.run_now}[name]
    ok = fn(ref)
    db.close()
    if not ok:
        raise click.ClickException(f"No such job: {ref}")
    done = {"rm": "Removed", "pause": "Paused", "resume": "Resumed", "run": "Queued (the daemon picks it up shortly)"}
    click.echo(done[name])


for _name in ("rm", "pause", "resume", "run"):
    schedule_group.command(_name, help=f"{_name} a job by id or name")(
        click.argument("ref")(lambda ref, _n=_name: _schedule_action(_n, ref))
    )


@cli.command("slash")
@click.argument("command", nargs=-1, required=True)
@click.option("--socket", "socket_opt", type=click.Path(path_type=Path), help="Daemon socket path")
def slash_cmd(command: tuple[str, ...], socket_opt: Path | None) -> None:
    """Run a slash command against the running daemon, e.g. `k3code slash /automations list`."""
    import asyncio

    from k3code.daemon import slash_via_daemon

    try:
        out = asyncio.run(slash_via_daemon(" ".join(command), cwd=str(Path.cwd()), sock=socket_opt))
    except TimeoutError as e:
        raise click.ClickException("the daemon did not answer within 60 s") from e
    except (FileNotFoundError, ConnectionRefusedError) as e:  # no socket, or a stale one
        raise click.ClickException(
            "the daemon is not running; start it with `k3code daemon`, or run one command without it: "
            f'`k3code -p "{" ".join(command)}"`'
        ) from e
    except OSError as e:
        raise click.ClickException(f"cannot reach the daemon ({e}); start it with `k3code daemon`") from e
    click.echo(out)


# ── jobs (k3jobs spec import) ─────────────────────────────────────────


@cli.group("jobs", invoke_without_command=True)
@click.option("--no-ui", is_flag=True, help="Never open the menu")
@click.pass_context
def jobs_group(ctx: click.Context, no_ui: bool) -> None:
    """Manage /jobs: create one in the daemon, import old k3jobs specs. Alone it opens a menu of all /jobs actions."""
    if ctx.invoked_subcommand is None:
        _bare_menu(ctx, "jobs", no_ui)


@jobs_group.command("import")
@click.argument("paths", nargs=-1, required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--dry-run/--apply",
    "dry_run",
    default=True,
    help="Show the mapped rows (default); --apply stores them as paused jobs (never started)",
)
@click.option(
    "--dialect",
    type=click.Choice(["auto", "prompt", "engine"]),
    default="auto",
    help="Spec dialect: prompt (prompt/cwd) or engine (goal/tasks/gate/...); auto detects it per spec",
)
@click.option(
    "--accept",
    "accept",
    multiple=True,
    metavar="[NAME:]GUARD",
    help="Accept a downgrade the report refuses (only host-exec): for every spec, or NAME:host-exec for one",
)
def jobs_import(paths: tuple[Path, ...], dry_run: bool, dialect: str, accept: tuple[str, ...]) -> None:
    """Read old k3jobs YAML specs and show the /jobs rows they map to; --apply stores them paused.

    An engine spec (goal/tasks/precheck/gate/...) becomes a guarded job: the report rates every guard, a spec with a
    guard that cannot be represented is refused (unless --accept lets it through) and never stored. A guarded job is
    stored paused and does not start in this build."""
    import json

    from k3code.automation.clock import SystemClock
    from k3code.automation.jobs import JobManager
    from k3code.automation.jobs_import import (
        ENGINE_DIALECT,
        SpecError,
        apply_engine_spec,
        apply_spec,
        default_work_root,
        detect_dialect,
        engine_report,
        existing_job_names,
        load_spec_data,
        parse_accept,
        parse_engine_spec,
        parse_k3jobs_spec,
        to_job_row,
    )
    from k3code.automation.store import AutomationDB
    from k3code.daemon import k3_home

    try:
        accepted = parse_accept(accept)
    except ValueError as e:
        raise click.BadParameter(str(e), param_hint="--accept") from e
    # before the first write: a broken config must not end the import in the middle of the batch
    jobs_config = None if dialect == "prompt" else _load_config_or_exit().jobs
    manager = None
    taken: set[str] = set()
    if dry_run:
        click.echo("Dry run: no jobs are stored.")
        taken = existing_job_names(k3_home() / "automation.db")
    else:
        # CRUD only, like `k3code schedule`: the daemon ticks jobs, and these are stored paused
        manager = JobManager(AutomationDB(k3_home() / "automation.db"), None, SystemClock())  # type: ignore[arg-type]
    work_root: Path | None = None
    deny_workdirs: list[Path] = []
    failed = False
    imported = skipped = refused = 0
    for path in paths:
        try:
            kind = dialect if dialect != "auto" else detect_dialect(load_spec_data(path)[0])
            if kind == ENGINE_DIALECT:
                if work_root is None and jobs_config is not None:
                    configured = jobs_config.work_root
                    work_root = Path(configured).expanduser() if configured else default_work_root()
                    deny_workdirs = [Path(d) for d in jobs_config.deny_workdirs]
                engine = parse_engine_spec(path, work_root=work_root, accept=accepted, deny_workdirs=deny_workdirs)
                click.echo(f"{path}:")
                click.echo("\n".join(engine_report(engine, name_taken=engine.name in taken)))
                if engine.refusals:
                    failed, refused = True, refused + 1
                elif manager is not None:
                    done, message = apply_engine_spec(manager, engine)
                    click.echo(f"  {message}")
                    imported, skipped = imported + done, skipped + (not done)
                continue
            spec = parse_k3jobs_spec(path)
            if manager is not None:
                done, message = apply_spec(manager, spec)
        except (SpecError, ValueError) as e:
            failed = True
            click.echo(f"{path}: error: {e}")
            continue
        except Exception as e:  # one unreadable spec never stops the batch
            failed = True
            click.echo(f"{path}: error: {type(e).__name__}: {e}")
            continue
        click.echo(f"{path}:")
        if manager is None:
            click.echo(json.dumps(to_job_row(spec), indent=2))
            if spec.name in taken:
                click.echo(f"  --apply skips it: a job named {spec.name} already exists")
        else:
            click.echo(f"  {message}")
            imported, skipped = imported + done, skipped + (not done)
        for warning in spec.warnings:
            click.echo(f"  warning: {warning}")
    if manager is not None:
        click.echo(f"imported {imported}, skipped {skipped}" + (f", refused {refused}" if refused else ""))
    if failed:
        raise click.exceptions.Exit(1)


class _VerbatimArgs(click.Command):
    """Keeps the arguments as typed in ``ctx.meta["verbatim_args"]``: click drops a ``--``, which ends the flags."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        ctx.meta["verbatim_args"] = list(args)
        return super().parse_args(ctx, args)


@jobs_group.command(
    "create", cls=_VerbatimArgs, context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False}
)
@click.argument("args", nargs=-1, required=True, type=click.UNPROCESSED)
@click.pass_context
def jobs_create(ctx: click.Context, args: tuple[str, ...]) -> None:
    """Create a job in the running daemon: the flags and prompt of /jobs create (`k3code jobs create --yolo fix it`)."""
    import asyncio

    from k3code.daemon import slash_via_daemon

    typed = ctx.meta["verbatim_args"]  # not ``args``: click dropped a leading ``--`` from it
    command = "jobs create " + shlex.join(["--cwd", os.path.realpath("."), *typed])  # a --cwd of your own wins
    try:
        out = asyncio.run(slash_via_daemon(command, cwd=os.path.realpath(".")))
    except TimeoutError as e:
        raise click.ClickException("the daemon did not answer within 60 s") from e
    except OSError as e:
        raise click.ClickException(f"cannot reach the daemon ({e}); start it with `k3code daemon`") from e
    click.echo(out)
    if out.startswith(("/jobs create:", "error:")):  # refused: nothing was created
        raise click.exceptions.Exit(1)


@cli.command(
    "task", cls=_VerbatimArgs, context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False}
)
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
@click.pass_context
def task_cmd(ctx: click.Context, args: tuple[str, ...]) -> None:
    """Give the daemon a task and let it work: `k3code task "text"` keeps going until `k3code task stop`.

    `--once` runs one turn; `--until-done` goes on until a judge says the task is done. `k3code task list` and
    `k3code task stop [id]` manage the tasks. `k3code task` alone opens a menu; `--no-ui` or K3CODE_NO_UI=1 prevents it.
    Other flags (before the text): --provider, --model, --effort, --mode, --name, --cwd, --budget-usd, --max-tokens,
    --budget-per, --allow, --deny, --yolo.
    """
    import asyncio

    from k3code.commands.jobs import JobsUsageError
    from k3code.commands.menu import shell_args
    from k3code.commands.task import MissingText, cli_command
    from k3code.daemon import slash_via_daemon

    cwd = os.path.realpath(".")
    args_given, ui = shell_args(ctx.meta["verbatim_args"])
    if ui and not args_given:
        _launch_menu("task")
    try:
        command = cli_command(args_given, cwd, interactive=ui)
    except MissingText as e:
        raise click.UsageError(str(e), ctx) from e  # usage, exit code 2
    except JobsUsageError as e:
        raise click.ClickException(str(e)) from e
    except (KeyboardInterrupt, EOFError) as e:
        raise click.Abort() from e
    try:
        out = asyncio.run(slash_via_daemon(command, cwd=cwd))
    except TimeoutError as e:
        raise click.ClickException("the daemon did not answer within 60 s") from e
    except OSError as e:
        raise click.ClickException(f"cannot reach the daemon ({e}); start it with `k3code daemon`") from e
    click.echo(out)
    if out.startswith(("/task ", "error:")):  # refused: nothing changed
        raise click.exceptions.Exit(1)


# Keep the guard last: every @cli.command / @cli.group above must be registered before cli() runs.
if __name__ == "__main__":
    cli()
