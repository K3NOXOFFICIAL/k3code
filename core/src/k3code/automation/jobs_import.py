"""Import of old k3jobs YAML specs: parse, map, and (on request) store as paused jobs.

The old engine (~/k3jobs on k3server) ran one `k3code -p` worker per job from a spec file. This module reads such a
spec and maps it onto the row shape of the new /jobs store. Anything that has no direct equivalent (per-job guards,
path rules, gates, git work branch, KILL file ...) becomes a note in `JobSpec.warnings`: it is never applied or
dropped silently.

Two dialects. The ``prompt`` dialect (``prompt``/``cwd``) maps onto a plain job (``parse_k3jobs_spec``). The
``engine`` dialect (``goal``/``tasks``/``precheck``/``gate``/``allowed_paths``/``workdir``/``branch_base`` ..., what
the engine's job.yaml files hold) maps onto a guarded job (``parse_engine_spec``): every guard is rated EXACT,
APPROXIMATE or NOT REPRESENTABLE, a guard that cannot be represented refuses the spec unless it is accepted, and the
guards are stored with the row. Such a job is inert in this build: it is never started (``jobs.guards_refusal``).
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from k3code.automation.cronexpr import ScheduleError, parse_schedule
from k3code.automation.job_limits import CYCLE_TIMEOUT_RANGE_S
from k3code.automation.jobs import GUARDS_UNAVAILABLE
from k3code.paths import home as k3code_home

if TYPE_CHECKING:
    from k3code.automation.jobs import JobManager

_PATH_HINT_MAX = 4096
SPEC_MAX_BYTES = 256 * 1024  # a job spec is a few KiB; a bigger file is refused before it is parsed

# Keys mapped onto the row.
_MAPPED_KEYS = frozenset(
    {
        "name",
        "prompt",
        "interval",
        "cwd",
        "model",
        "models",
        "allow",
        "permission_mode",
        "forever",
        "max_cycles_per_day",
        "budget_usd",
        "max_tokens",
    }
)
# Old-engine concepts with no row field: kept as notes.
_NOTE_KEYS: dict[str, str] = {
    "guards": "per-job guards are not applied; the global hardline stays on, map rules to allow/deny by hand",
    "hardline": "per-job hardline regexes are not applied; the global hardline stays on, map rules by hand",
    "idle_backoff": "idle_backoff is not applied (the new engine uses error backoff and the loop-guard)",
    "paused": "spec was paused; the imported row is not (pause it after applying)",
}
# Engine guards a prompt-dialect spec cannot carry: such a spec would become a plain job that runs without them.
_ENGINE_ONLY_KEYS = ("allowed_paths", "branch_base", "gate", "goal", "precheck", "workdir")


class SpecError(ValueError):
    """A spec that cannot be imported (bad YAML, not a mapping, missing name or prompt)."""


@dataclass(frozen=True)
class JobSpec:
    name: str
    prompt: str
    interval: str | None = None
    cwd: str | None = None
    model: str | None = None
    forever: bool = True
    permission_mode: str = "auto"
    allow: tuple[str, ...] = ()
    max_cycles_per_day: int | None = None
    budget_usd: float | None = None
    max_tokens: int | None = None
    warnings: tuple[str, ...] = ()


def _read(text_or_path: str | Path) -> tuple[str, str | None]:
    """Return (yaml text, file stem or None)."""
    if isinstance(text_or_path, Path):
        return _read_file(text_or_path), text_or_path.stem
    if "\n" not in text_or_path and len(text_or_path) < _PATH_HINT_MAX:
        path = Path(text_or_path).expanduser()
        if path.is_file():
            return _read_file(path), path.stem
    if len(text_or_path.encode("utf-8")) > SPEC_MAX_BYTES:
        raise SpecError(f"spec is larger than {SPEC_MAX_BYTES // 1024} KiB")
    return text_or_path, None


def _read_file(path: Path) -> str:
    if path.stat().st_size > SPEC_MAX_BYTES:
        raise SpecError(f"spec is larger than {SPEC_MAX_BYTES // 1024} KiB")
    return path.read_text(encoding="utf-8")


def _string_list(value: Any, key: str, warnings: list[str]) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list):
        items = tuple(str(v) for v in value if _is_scalar(v))
        if len(items) < len(value):
            warnings.append(f"{key}: {len(value) - len(items)} item(s) that are not strings ignored")
        return items
    warnings.append(f"{key}: expected a list of strings, ignored")
    return ()


def _is_scalar(value: Any) -> bool:
    """A string or a finite number (never a container, a date or bytes, which ``str`` would turn into a repr)."""
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, (str, int)) and not isinstance(value, bool)


def _interval(value: Any, warnings: list[str]) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        warnings.append("interval: boolean ignored")
        return None
    if isinstance(value, (int, float)):
        warnings.append(f"interval: bare number {value} read as seconds")
        return f"{value:g}s"
    return str(value).strip()


def _number(value: Any, key: str, kind: type, warnings: list[str]) -> Any:
    if value is None:
        return None
    try:
        return kind(value)
    except (TypeError, ValueError, OverflowError):
        warnings.append(f"{key}: {value!r} is not a number, ignored")
        return None


def parse_k3jobs_spec(text_or_path: str | Path) -> JobSpec:
    """Parse one old-engine YAML job spec. Raises SpecError when it cannot become a job."""
    data, stem = load_spec_data(text_or_path)
    engine_keys = [k for k in _ENGINE_ONLY_KEYS if k in data]
    if engine_keys:
        raise SpecError(
            f"prompt spec with engine field(s) {', '.join(engine_keys)}: a plain job would run without them; "
            "drop prompt to import it as a guarded engine spec"
        )
    prompt = data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise SpecError("missing prompt")
    raw_name = data.get("name") or stem
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise SpecError("missing name (and no file name to fall back on)")
    name = raw_name.strip()

    warnings: list[str] = []
    for key in data:
        if key in _NOTE_KEYS:
            warnings.append(f"{key}: {_NOTE_KEYS[key]}")
        elif key not in _MAPPED_KEYS:
            warnings.append(f"unknown key {key!r} ignored")

    models = _string_list(data.get("models"), "models", warnings)
    model = data.get("model") or (models[0] if models else None)
    if len(models) > 1:
        warnings.append(f"models: only {models[0]!r} is used; rotation entries not mapped: {', '.join(models[1:])}")
    warnings.append(f"work branch k3jobs/{name} and its git history stay on the old engine; not recreated")
    warnings.append("KILL file is not honoured per job; stop with /jobs stop or /daemon pause")

    cwd = data.get("cwd")
    return JobSpec(
        name=name,
        prompt=prompt,
        interval=_interval(data.get("interval"), warnings),
        cwd=str(cwd) if cwd else None,
        model=str(model) if model else None,
        forever=bool(data.get("forever", True)),
        permission_mode=str(data.get("permission_mode") or "auto"),
        allow=_string_list(data.get("allow"), "allow", warnings),
        max_cycles_per_day=_number(data.get("max_cycles_per_day"), "max_cycles_per_day", int, warnings),
        budget_usd=_number(data.get("budget_usd"), "budget_usd", float, warnings),
        max_tokens=_number(data.get("max_tokens"), "max_tokens", int, warnings),
        warnings=tuple(warnings),
    )


def to_job_row(spec: JobSpec) -> dict[str, Any]:
    """Map a parsed spec onto the /jobs row shape. Budget fields appear only when the spec set them."""
    row: dict[str, Any] = {
        "name": spec.name,
        "prompt": spec.prompt,
        "interval": spec.interval,
        "mode": "interval" if spec.interval else "continuous",
        "forever": spec.forever,
        "cwd": spec.cwd,
        "model": spec.model,
        "permission_mode": spec.permission_mode,
        "allow": list(spec.allow),
    }
    for key in ("max_cycles_per_day", "budget_usd", "max_tokens"):
        value = getattr(spec, key)
        if value is not None:
            row[key] = value
    return row


def apply_spec(jobs: JobManager, spec: JobSpec) -> tuple[bool, str]:
    """Store one spec as a paused job through ``JobManager.create`` (never started, no session yet).

    Returns (imported, message). A name already in use is skipped, never overwritten. The spec's warnings, and the
    mapped fields the store has no column for, are kept as the job's notes (``last_result`` and its log).
    """
    if any(row["name"] == spec.name for row in jobs.list()):
        return False, f"skipped {spec.name}: a job with that name already exists"
    row = to_job_row(spec)
    notes = list(spec.warnings)
    if "max_cycles_per_day" in row:
        notes.append(
            f"max_cycles_per_day: {row.pop('max_cycles_per_day')} is not applied (/jobs has no per-day cycle cap)"
        )
    row["cwd"] = row["cwd"] or ""
    row["model"] = row["model"] or ""
    row.pop("mode")  # derived from the interval by create
    created = jobs.create(session_id="", imported_notes=notes, **row)
    return True, f"imported {spec.name} ({created['id']}): paused, session is created on /jobs resume"


# ── engine dialect: one guarded, inert job per spec ──────────────────

PROMPT_DIALECT, ENGINE_DIALECT = "prompt", "engine"
EXACT, APPROXIMATE, NOT_REPRESENTABLE = "EXACT", "APPROXIMATE", "NOT REPRESENTABLE"
CONVERT, WARN, REFUSE = "convert", "convert with warning", "refuse"
ACCEPTABLE = ("host-exec",)  # downgrades an `--accept` may let through in this build (network never is)
SESSION_POLICY = "fresh"  # imported engine jobs: a new session per cycle, as the engine ran them
DESCRIPTION_MAX = 300
DEFAULT_CYCLE_TIMEOUT_S = 1500  # the engine's defaults (cyclelib parse_duration / max cycles)
DEFAULT_MAX_CYCLES = 48

# A spec without ``prompt`` but with one of these is an engine spec.
# An engine job's name is a path segment (``<work_root>/<name>/work``) and a branch name (``k3jobs/<name>``).
_ENGINE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_ENGINE_MARKERS = frozenset({"workdir", "goal", "gate", "allowed_paths", "branch_base"})
_ENGINE_KEYS = frozenset(
    {
        *("name", "description", "workdir", "branch_base", "goal", "tasks", "precheck", "gate", "models"),
        *("interval", "cycle_timeout", "max_cycles_per_day", "allowed_paths", "idle_backoff", "provider"),
    }
)
# Never taken from an engine spec: an imported job runs in auto mode with yolo off, whatever the spec says.
_IGNORED_ENGINE_KEYS = frozenset({"permission", "permission_mode", "yolo", "yolo_ok", "allow", "deny"})
_REFUSED_PROVIDERS = frozenset({"claude-cli", "pool", "free", "pool/free"})
# A source workdir here (or the user's home itself, or k3code's own home) is never cloned for a job.
_SYSTEM_DIRS = ("/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/root", "/proc", "/sys", "/dev", "/var")

# A precheck/gate word that reaches outside the clone: an absolute path, ~, $HOME or a parent dir.
_OUTSIDE = re.compile(
    r"""(?:^|(?<=[\s=:'"(;&|}]))(/[^\s'";&|)]+|~[^\s'";&|)]*|\$\{?HOME\}?[^\s'";&|)]*|\.\.(?=[/\s;&|)]|$))"""
)
# A precheck/gate that handles a credential (an upper-case variable named like a key, token or password).
_CREDENTIAL = re.compile(r"\b([A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD)[A-Z0-9_]*)\b")
# Network use anywhere in the spec's text (heuristic): URLs, network tools, package installs, remote file services.
# Not the agent's own web search: that runs in the daemon, not in the job's sandbox.
_NETWORK = re.compile(
    r"(?i)\b(?:https?|ftp|s3|ssh)://|\b(?:curl|wget|ssh|scp|sftp|rsync|rclone|ncat|telnet)\b"
    r"|\bgit\s+(?:clone|fetch|pull|push|ls-remote)\b|\b(?:pip3?|npm|pnpm|yarn|uv)\s+(?:install|add|sync)\b"
    r"|\b(?:nextcloud|owncloud|webdav|caldav|carddav)\b"
)
_DURATION = re.compile(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)", re.IGNORECASE)
_UNIT_S = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


@dataclass(frozen=True)
class GuardRating:
    """One row of the import report: how one spec field maps, and what the importer does with it."""

    guard: str
    fidelity: str  # EXACT | APPROXIMATE | NOT REPRESENTABLE
    action: str  # convert | convert with warning | refuse
    detail: str = ""
    accept: str = ""  # the --accept value that lets a refusal through ("" = nothing can)
    accepted: bool = False  # a refusal let through by --accept


@dataclass(frozen=True)
class EngineSpec:
    name: str
    prompt: str
    interval: str | None
    model: str
    description: str
    guards: dict[str, Any]
    ratings: tuple[GuardRating, ...]
    warnings: tuple[str, ...] = ()
    snippets: tuple[str, ...] = field(default=())

    @property
    def refusals(self) -> tuple[GuardRating, ...]:
        return tuple(r for r in self.ratings if r.action == REFUSE)

    def verdict(self, *, name_taken: bool = False) -> str:
        if not self.refusals and name_taken:
            return f"SKIPPED on --apply: a job named {self.name} already exists"
        if not self.refusals:
            return "OK: stored paused on --apply (it does not start: " + GUARDS_UNAVAILABLE + ")"
        reasons = []
        for r in self.refusals:
            how = (
                f"accept with --accept {r.accept} or --accept {self.name}:{r.accept}"
                if r.accept
                else "no --accept for this"
            )
            reasons.append(f"{r.guard}: {r.detail} ({how})")
        return "REFUSED, not stored: " + "; ".join(reasons)


def detect_dialect(data: dict[str, Any]) -> str:
    """``engine`` for a spec without ``prompt`` that has an engine field, else ``prompt`` (whose parser then says
    what is missing)."""
    if "prompt" not in data and _ENGINE_MARKERS & data.keys():
        return ENGINE_DIALECT
    return PROMPT_DIALECT


def load_spec_data(text_or_path: str | Path) -> tuple[dict[str, Any], str | None]:
    """The spec as a mapping and its file stem. Raises SpecError for bad YAML, a non-mapping, a YAML alias (an alias
    is shared when loaded but expanded by every ``str``/``json`` of the value: nested ones blow up), a file over
    ``SPEC_MAX_BYTES`` or nesting too deep to load."""
    text, stem = _read(text_or_path)
    try:
        if any(isinstance(event, yaml.AliasEvent) for event in yaml.parse(text)):
            raise SpecError("YAML aliases (*name) are not supported in a job spec; write the value out")
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise SpecError(f"invalid YAML: {e}") from e
    except RecursionError as e:
        raise SpecError("YAML nested too deeply") from e
    if not isinstance(data, dict):
        raise SpecError("spec must be a YAML mapping")
    return data, stem


def parse_accept(values: Iterable[str]) -> dict[str, set[str]]:
    """``--accept`` values (repeatable, comma separated): ``GUARD`` for every spec of the run, ``NAME:GUARD`` for the
    spec named NAME only. Returns {name or "*": {guard, ...}}. Raises ValueError for a guard that cannot be accepted."""
    out: dict[str, set[str]] = {}
    for value in values:
        for item in filter(None, (v.strip() for v in value.split(","))):
            name, _, guard = item.rpartition(":")
            if guard not in ACCEPTABLE:
                raise ValueError(f"--accept {item!r}: only {', '.join(ACCEPTABLE)} can be accepted in this build")
            out.setdefault(name or "*", set()).add(guard)
    return out


def accepted_for(name: str, accept: dict[str, set[str]]) -> set[str]:
    return accept.get("*", set()) | accept.get(name, set())


def existing_job_names(db_path: Path) -> set[str]:
    """The job names in the store, read-only (the dry run never creates or migrates it). Empty if there is none."""
    if not db_path.is_file():
        return set()
    try:
        db = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            return {row[0] for row in db.execute("SELECT name FROM agent_jobs")}
        finally:
            db.close()
    except sqlite3.Error:
        return set()


def default_work_root() -> Path:
    """``jobs.work_root`` when it is not set: ``$XDG_DATA_HOME/k3code-job-work`` (the containment policy's default, not
    under k3code's install root, where the edit tools never write)."""
    from k3code.permissions.containment import default_work_root as containment_default

    return containment_default()


def parse_engine_spec(
    text_or_path: str | Path,
    *,
    accept: dict[str, set[str]] | None = None,
    work_root: Path | None = None,
    deny_workdirs: Sequence[Path] = (),
) -> EngineSpec:
    """Parse one engine-dialect spec, rate every guard and build the guarded row. ``accept`` is ``parse_accept``'s
    result: the downgrades accepted for every spec ("*") or by job name; ``deny_workdirs`` (``jobs.deny_workdirs``)
    are source dirs never cloned for a job. Raises SpecError when it cannot be read at all or its name is not a safe
    path segment; a spec whose guards cannot be represented comes back with refusals (see ``EngineSpec.refusals``)."""
    data, stem = load_spec_data(text_or_path)
    raw_name = data.get("name") or stem
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise SpecError("missing name (and no file name to fall back on)")
    name = raw_name.strip()
    if not _ENGINE_NAME.fullmatch(name):
        raise SpecError(f"name {name[:70]!r}: use 1-64 of a-z, 0-9, - and _ (it names a directory and a branch)")
    allowed_downgrades = accepted_for(name, accept or {})
    goal = data.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        raise SpecError("missing goal (an engine spec needs one; a prompt-dialect spec needs a prompt)")
    warnings: list[str] = []
    for key in data:
        if key in _IGNORED_ENGINE_KEYS:
            warnings.append(f"{key}: ignored; an imported job runs in auto mode with yolo_ok off")
        elif key == "paused":
            warnings.append("paused: every imported job is stored paused")
        elif key not in _ENGINE_KEYS:
            warnings.append(f"unknown key {key!r} ignored")
    interval = _interval(data.get("interval"), warnings)
    if interval:
        try:
            parse_schedule(interval)
        except ScheduleError as e:
            raise SpecError(f"interval {interval!r}: {e}") from e
    tasks = _string_list(data.get("tasks"), "tasks", warnings)
    allowed = _string_list(data.get("allowed_paths"), "allowed_paths", warnings)
    models = _string_list(data.get("models"), "models", warnings)
    description = data.get("description") or ""
    if not isinstance(description, str):
        warnings.append("description: not a string, ignored")
        description = ""
    description = " ".join(description.split())
    timeout_s, timeout_note = _cycle_timeout(data.get("cycle_timeout"))
    max_cycles, cycles_note = _max_cycles(data.get("max_cycles_per_day"))
    commands = {key: data.get(key) or "" for key in ("precheck", "gate")}
    texts = {
        "goal": goal,
        "tasks": "\n".join(tasks),
        "description": description,
        **{key: value if isinstance(value, str) else "" for key, value in commands.items()},
    }
    branch_base = data.get("branch_base") or ""
    ratings = [
        GuardRating("name", EXACT, CONVERT, "agent_jobs.name"),
        _rate_workdir(data.get("workdir"), name, deny_workdirs),
        GuardRating("branch_base", NOT_REPRESENTABLE, REFUSE, "not a string: a branch name expected")
        if not isinstance(branch_base, str)
        else GuardRating(
            "branch_base",
            EXACT,
            CONVERT,
            f"clone -b {branch_base}, work branch k3jobs/{name}"
            if branch_base
            else f"the repository's default branch, work branch k3jobs/{name}",
        ),
    ]
    if description:
        cut = len(description) > DESCRIPTION_MAX
        ratings.append(
            GuardRating(
                "description",
                APPROXIMATE if cut else EXACT,
                WARN if cut else CONVERT,
                f"cut to {DESCRIPTION_MAX} characters" if cut else "description column",
            )
        )
        description = description[:DESCRIPTION_MAX]
    ratings += [
        GuardRating("goal", EXACT, CONVERT, "rendered into the prompt"),
        GuardRating(
            "tasks",
            APPROXIMATE,
            WARN,
            f"{len(tasks)} task(s) rendered into the prompt text only; the TASKS.md queue and discover mode come later"
            if tasks
            else "none: the engine's discover mode comes later; the prompt asks for a read-only audit",
        ),
    ]
    for key, command in commands.items():
        if command and not isinstance(command, str):
            ratings.append(GuardRating(key, NOT_REPRESENTABLE, REFUSE, "not a string: one shell command expected"))
        elif command:
            ratings.append(_rate_command(key, command, allowed_downgrades))
    ratings += [
        _rate_models(models),
        GuardRating(
            "interval",
            EXACT if interval else APPROXIMATE,
            CONVERT if interval else WARN,
            f"{interval}, counted from the end of each tick" if interval else "none: the job runs continuously",
        ),
        GuardRating("cycle_timeout", NOT_REPRESENTABLE, CONVERT, timeout_note),
        GuardRating("max_cycles_per_day", NOT_REPRESENTABLE, CONVERT, cycles_note),
        GuardRating(
            "allowed_paths",
            APPROXIMATE,
            CONVERT,
            f"{len(allowed)} glob(s): path rules for the file tools (coarse) and an exact check after each cycle; "
            "bash writes are confined only where bwrap works on the daemon host",
        ),
    ]
    idle_backoff = _idle_backoff(data.get("idle_backoff"), warnings)
    if idle_backoff is not None:
        ratings.append(GuardRating("idle_backoff", EXACT, CONVERT, "stored; applied once idle backoff lands"))
    if data.get("provider"):
        ratings.append(_rate_provider(data["provider"]))
    ratings.append(_rate_network(texts))
    host_exec = any(r.accepted and r.accept == "host-exec" for r in ratings)
    guards = {
        "dialect": ENGINE_DIALECT,
        "source": str(text_or_path) if isinstance(text_or_path, Path) or stem else "",
        "workdir": data.get("workdir") if isinstance(data.get("workdir"), str) else "",
        "branch_base": branch_base if isinstance(branch_base, str) else "",
        "goal": goal,
        "tasks": list(tasks),
        "precheck": texts["precheck"] or None,
        "gate": texts["gate"] or None,
        "allowed_paths": list(allowed),
        "models": list(models),
        "cycle_timeout_s": timeout_s,
        "max_cycles_per_day": max_cycles,
        "idle_backoff": idle_backoff,
        "network": False,
        "host_exec": host_exec,
        "accepted": sorted({r.accept for r in ratings if r.accepted}),
        "fidelity": [{"guard": r.guard, "fidelity": r.fidelity, "action": r.action} for r in ratings],
    }
    root = work_root or default_work_root()
    snippets = [f"jobs.work_root: {root} (private clone {root / name / 'work'}, made when cycles land)"]
    if models:
        snippets.append(
            f"provider models key, add it by hand to the gateway provider's models (never written for you): "
            f"job-{name}: [{', '.join(models)}]"
        )
    return EngineSpec(
        name=name,
        prompt=render_prompt(goal, tasks, allowed),
        interval=interval,
        model=models[0] if models else "",
        description=description,
        guards=guards,
        ratings=tuple(ratings),
        warnings=tuple(warnings),
        snippets=tuple(snippets),
    )


def render_prompt(goal: str, tasks: Sequence[str], allowed: Sequence[str]) -> str:
    """The job's prompt: the engine's cycle prompt (cyclelib ``build_prompt``) with the spec's goal, allowed paths
    and tasks, fixed at import (the per-cycle task queue comes later)."""
    paths = "\n".join(f"  - {_clean(p)}" for p in allowed) or "  (none: nothing may be changed)"
    parts = [
        "You are an autonomous maintenance agent working on one repository.",
        "",
        "GOAL: " + _clean(goal),
        "",
        "RULES:",
        "- Edit files only inside the repository (your current directory). File tools are confined to it.",
        "- You may change only files matching these allowed paths; any other change is reverted:",
        paths,
        "- Never run sudo, systemctl, docker, ssh, git commit or git push.",
        "- Do not touch TASKS.md or any file outside the repository.",
        "- Keep the change small and finish in one session.",
        "",
    ]
    if len(tasks) == 1:
        parts += ["YOUR TASK:", _clean(tasks[0])]
    elif tasks:
        parts += ["YOUR TASKS (take the first one that is not done yet):", *(f"- {_clean(t)}" for t in tasks)]
    else:
        parts += [
            "No task is queued: audit the repository against the goal by READING code only and change no files. "
            "REPLY with up to 5 lines, each starting with '- [ ] ' followed by one small, concrete task."
        ]
    return "\n".join(parts) + "\n"


def engine_report(spec: EngineSpec, *, name_taken: bool = False) -> list[str]:
    """The dry-run block of one engine spec: the row, one line per guard, the config snippets and the verdict."""
    tasks = len(spec.guards["tasks"])
    lines = [
        f"  engine spec {spec.name}: {spec.interval or 'continuous'}, model {spec.model or '(daemon default)'}, "
        f"permission auto, yolo_ok 0, session {SESSION_POLICY}, stored paused",
        f"  prompt: goal + {tasks} task(s), {len(spec.prompt)} characters",
        f"  {'guard':<19} {'fidelity':<18} {'action':<21} detail",
    ]
    for r in spec.ratings:
        action = f"{CONVERT} (accepted)" if r.accepted else r.action
        lines.append(f"  {r.guard:<19} {r.fidelity:<18} {action:<21} {r.detail}")
    lines += [f"  warning: {w}" for w in spec.warnings]
    lines += [f"  config: {s}" for s in spec.snippets]
    lines.append(f"  verdict: {spec.verdict(name_taken=name_taken)}")
    return lines


def guard_lines(row: dict[str, Any]) -> list[str]:
    """The guards of a stored job, for the job detail (``/jobs status``). Empty for a job without guards."""
    g = row.get("guards") or {}
    if not g:
        return []
    models = g.get("models") or []
    head = ", ".join(models[:3]) + (f" (+{len(models) - 3} more)" if len(models) > 3 else "")
    return [
        f"  session {row.get('session_policy', 'continue')}; guards stored, not enforced: {GUARDS_UNAVAILABLE}",
        f"    source {g.get('workdir') or '-'} (branch {g.get('branch_base') or 'default'}), "
        f"imported from {g.get('source') or '-'}",
        f"    precheck: {g.get('precheck') or '-'}",
        f"    gate: {g.get('gate') or '-'}",
        f"    allowed paths: {', '.join(g.get('allowed_paths') or []) or '(none)'}",
        f"    models: {head or '-'}",
        f"    cycle timeout {g.get('cycle_timeout_s')} s, max {g.get('max_cycles_per_day')} cycles/day, "
        f"network {'on' if g.get('network') else 'off'}, host exec {'accepted' if g.get('host_exec') else 'no'}",
        f"    accepted downgrades: {', '.join(g.get('accepted') or []) or 'none'}",
        "    fidelity: " + ", ".join(f"{f['guard']} {f['fidelity']}" for f in g.get("fidelity") or []),
    ]


def apply_engine_spec(jobs: JobManager, spec: EngineSpec) -> tuple[bool, str]:
    """Store one accepted engine spec as a paused, session-less, guarded job (auto mode, yolo_ok off). The report
    lines go to the job's notes. A refused spec, or a name already in use, is never stored."""
    if spec.refusals:
        return False, f"refused {spec.name}: not stored"
    if any(row["name"] == spec.name for row in jobs.list()):
        return False, f"skipped {spec.name}: a job with that name already exists"
    notes = [
        *(
            f"{r.guard}: {r.fidelity}, {r.action}{' (accepted)' if r.accepted else ''}: {r.detail}"
            for r in spec.ratings
        ),
        *spec.warnings,
    ]
    created = jobs.create(
        session_id="",
        prompt=spec.prompt,
        name=spec.name,
        interval=spec.interval,
        forever=True,
        model=spec.model,
        permission_mode="auto",
        yolo_ok=False,
        imported_notes=notes,
        description=spec.description,
        guards=spec.guards,
        session_policy=SESSION_POLICY,
    )
    return True, f"imported {spec.name} ({created['id']}): paused with guards; it does not start: {GUARDS_UNAVAILABLE}"


def _clean(text: str) -> str:
    return " ".join(str(text).split())


def _rate_workdir(value: Any, name: str, deny: Sequence[Path] = ()) -> GuardRating:
    if not value:
        return GuardRating("workdir", NOT_REPRESENTABLE, REFUSE, "missing: an engine job needs a git repository")
    if not isinstance(value, str):
        return GuardRating("workdir", NOT_REPRESENTABLE, REFUSE, "not a string: a path expected")
    # lexical: the source may live on the daemon host only, so symlinks cannot be resolved here
    path = Path(os.path.normpath(Path(value).expanduser()))
    if not path.is_absolute():
        return GuardRating("workdir", NOT_REPRESENTABLE, REFUSE, f"{value}: not an absolute path")
    forbidden = [Path("/"), Path.home(), k3code_home()]
    if path in forbidden or any(path == Path(d) or Path(d) in path.parents for d in _SYSTEM_DIRS):
        return GuardRating("workdir", NOT_REPRESENTABLE, REFUSE, f"{value}: a system, home or k3code directory")
    if k3code_home() in path.parents:
        return GuardRating("workdir", NOT_REPRESENTABLE, REFUSE, f"{value}: inside the k3code home")
    for d in (Path(os.path.normpath(p.expanduser())) for p in deny):
        if path == d or d in path.parents:
            return GuardRating("workdir", NOT_REPRESENTABLE, REFUSE, f"{value}: in jobs.deny_workdirs ({d})")
    if path.exists() and not (path / ".git").exists():
        return GuardRating("workdir", NOT_REPRESENTABLE, REFUSE, f"{value}: not a git repository")
    where = "" if path.exists() else "; not on this host: the git check runs on the daemon host"
    return GuardRating(
        "workdir", APPROXIMATE, CONVERT, f"{value} is cloned to <work_root>/{name}/work, never touched{where}"
    )


def _rate_command(key: str, command: str, accept: Collection[str]) -> GuardRating:
    secret = _CREDENTIAL.search(command)
    if secret:
        return GuardRating(
            key,
            NOT_REPRESENTABLE,
            REFUSE,
            f"handles a credential ({secret.group(1)}): no secrets in job commands, needs a scoped wrapper tool",
        )
    outside = sorted({m.group(1) for m in _OUTSIDE.finditer(command)})
    if not outside:
        return GuardRating(key, EXACT, CONVERT, "clone-local: runs in the sandbox (exit 0 / 10 / other)")
    reach = ", ".join(outside[:2]) + (" ..." if len(outside) > 2 else "")
    if "host-exec" in accept:
        return GuardRating(
            key,
            NOT_REPRESENTABLE,
            CONVERT,
            f"reaches {reach} outside the clone: runs on the host under env -i (accepted host-exec)",
            accept="host-exec",
            accepted=True,
        )
    return GuardRating(
        key, NOT_REPRESENTABLE, REFUSE, f"reaches {reach} outside the clone: needs host-exec", accept="host-exec"
    )


def _rate_models(models: Sequence[str]) -> GuardRating:
    claude = [m for m in models if "claude" in m.lower()]
    if claude:
        return GuardRating(
            "models", NOT_REPRESENTABLE, REFUSE, f"Claude id(s) not allowed in jobs: {', '.join(claude)}"
        )
    if not models:
        return GuardRating("models", APPROXIMATE, WARN, "none: the daemon's default model")
    return GuardRating(
        "models",
        APPROXIMATE,
        WARN,
        f"{len(models)}: {models[0]} is the job model; rotation, preflight and the key check on the daemon host "
        "come later",
    )


def _rate_provider(provider: Any) -> GuardRating:
    if not isinstance(provider, str):
        return GuardRating("provider", NOT_REPRESENTABLE, REFUSE, "not a string: one provider name expected")
    if provider.lower() in _REFUSED_PROVIDERS:
        return GuardRating("provider", NOT_REPRESENTABLE, REFUSE, f"{provider}: jobs use the gateway provider only")
    return GuardRating("provider", APPROXIMATE, WARN, f"{provider}: ignored; jobs use the daemon home's provider")


def _rate_network(texts: dict[str, str]) -> GuardRating:
    for where, text in texts.items():
        found = _NETWORK.search(text)
        if found:
            return GuardRating(
                "network",
                NOT_REPRESENTABLE,
                REFUSE,
                f"needs network ({found.group(0)!r} in {where}); per-job network is off until scoped wrapper "
                "tools exist",
            )
    return GuardRating("network", EXACT, CONVERT, "off; no network use found in the spec")


def _seconds(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if math.isfinite(value) else None
    if not isinstance(value, str):
        return None
    text, pos, total = value.strip(), 0, 0.0
    if not text:
        return None
    while pos < len(text):
        m = _DURATION.match(text, pos)
        if m is None or m.end() == pos:
            return None
        total += float(m.group(1)) * _UNIT_S[m.group(2).lower()]
        pos = m.end()
    return int(total) if math.isfinite(total) else None


def _idle_backoff(value: Any, warnings: list[str]) -> Any:
    """A scalar or a flat mapping of scalars (what the engine reads), else None with a warning."""
    if value is None or _is_scalar(value):
        return value
    if isinstance(value, dict) and all(isinstance(k, str) and _is_scalar(v) for k, v in value.items()):
        return value
    warnings.append("idle_backoff: not a number, a string or a flat mapping of them, ignored")
    return None


def _cycle_timeout(value: Any) -> tuple[int, str]:
    pending = "no per-cycle timeout yet; the job refuses to start until it lands"
    if value is None:
        return DEFAULT_CYCLE_TIMEOUT_S, f"engine default {DEFAULT_CYCLE_TIMEOUT_S} s stored; {pending}"
    secs = _seconds(value)
    lo, hi = CYCLE_TIMEOUT_RANGE_S
    if secs is None or not lo <= secs <= hi:
        return DEFAULT_CYCLE_TIMEOUT_S, f"{value!r} is not 30 s..24 h: {DEFAULT_CYCLE_TIMEOUT_S} s stored; {pending}"
    return secs, f"{secs} s stored; {pending}"


def _max_cycles(value: Any) -> tuple[int, str]:
    pending = "no day cap yet; the job refuses to start until it lands"
    if value is None:
        return DEFAULT_MAX_CYCLES, f"engine default {DEFAULT_MAX_CYCLES} stored; {pending}"
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return DEFAULT_MAX_CYCLES, f"{value!r} is not a positive count: {DEFAULT_MAX_CYCLES} stored; {pending}"
    return value, f"{value} stored; {pending}"
