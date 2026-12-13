"""Import of old k3jobs YAML specs: parse, map, and (on request) store as paused jobs.

The old engine (~/k3jobs on k3server) ran one `k3code -p` worker per job from a spec file. This module reads such a
spec and maps it onto the row shape of the new /jobs store. Anything that has no direct equivalent (per-job guards,
path rules, gates, git work branch, KILL file ...) becomes a note in `JobSpec.warnings`: it is never applied or
dropped silently.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from k3code.automation.jobs import JobManager

_PATH_HINT_MAX = 4096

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
    "allowed_paths": "allowed_paths is not applied; the new engine uses path rules, set them by hand",
    "precheck": "precheck command is not applied (no precheck hook in /jobs yet)",
    "gate": "gate command is not applied (no gate hook in /jobs yet)",
    "idle_backoff": "idle_backoff is not applied (the new engine uses error backoff and the loop-guard)",
    "paused": "spec was paused; the imported row is not (pause it after applying)",
}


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
        return text_or_path.read_text(encoding="utf-8"), text_or_path.stem
    if "\n" not in text_or_path and len(text_or_path) < _PATH_HINT_MAX:
        path = Path(text_or_path).expanduser()
        if path.is_file():
            return path.read_text(encoding="utf-8"), path.stem
    return text_or_path, None


def _string_list(value: Any, key: str, warnings: list[str]) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list):
        return tuple(str(v) for v in value)
    warnings.append(f"{key}: expected a list of strings, ignored")
    return ()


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
    except (TypeError, ValueError):
        warnings.append(f"{key}: {value!r} is not a number, ignored")
        return None


def parse_k3jobs_spec(text_or_path: str | Path) -> JobSpec:
    """Parse one old-engine YAML job spec. Raises SpecError when it cannot become a job."""
    text, stem = _read(text_or_path)
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise SpecError(f"invalid YAML: {e}") from e
    if not isinstance(data, dict):
        raise SpecError("spec must be a YAML mapping")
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
