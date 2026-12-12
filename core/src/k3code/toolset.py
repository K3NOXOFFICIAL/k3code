"""The curated toolset (defaults/toolset.toml): which MCP servers, skills and plugins k3code seeds or offers."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TOOLSET_PATH = Path(__file__).parent / "defaults" / "toolset.toml"

KINDS = ("mcp", "skill", "plugin")
TIERS = (1, 2, 3)
AUTHS = ("none", "key", "oauth")

_KNOWN_KEYS = frozenset(
    {
        "id", "kind", "tier", "description", "auth", "secret_ref", "command", "args",
        "url", "bearer_env", "ask", "unverified", "path", "entry", "excluded", "note",
    }
)  # fmt: skip
#: an env var name (MEM0_API_KEY) or a short Bitwarden item name (github-k3nox)
_NAME_RE = re.compile(r"^(?:[A-Z0-9_]+|[a-z0-9][a-z0-9._-]{0,47})$")
_SECRET_RES = (
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{16,}"),
    re.compile(r"^[A-Za-z0-9_+/=-]{32,}$"),
)


@dataclass(frozen=True)
class ToolEntry:
    id: str
    kind: str
    tier: int
    description: str
    auth: str = "none"
    secret_ref: str = ""
    command: str = ""
    args: tuple[str, ...] = ()
    url: str = ""
    bearer_env: str = ""
    #: the setting the setup wizard collects for a tier 2 entry whose URL is user-specific
    ask: str = ""
    unverified: bool = False
    path: str = ""
    entry: str = ""
    #: kept in the file for the record (with the reason in ``note``), never seeded or offered
    excluded: bool = False
    note: str = ""


def _strings(raw: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for v in raw.values():
        out.extend(v if isinstance(v, list) else [v] if isinstance(v, str) else [])
    return out


def looks_like_secret(value: str) -> bool:
    """An API key or token pasted where only its NAME belongs."""
    return any(p.search(value) for p in _SECRET_RES)


def _validate(raw: dict[str, Any]) -> ToolEntry:
    tid = raw.get("id") or "<missing id>"
    if unknown := set(raw) - _KNOWN_KEYS:
        raise ValueError(f"toolset entry {tid}: unknown key(s) {sorted(unknown)}")
    if raw.get("kind") not in KINDS:
        raise ValueError(f"toolset entry {tid}: unknown kind {raw.get('kind')!r}")
    if raw.get("tier") not in TIERS:
        raise ValueError(f"toolset entry {tid}: unknown tier {raw.get('tier')!r}")
    if raw.get("auth", "none") not in AUTHS:
        raise ValueError(f"toolset entry {tid}: unknown auth {raw.get('auth')!r}")
    for s in _strings(raw):
        if looks_like_secret(s):
            raise ValueError(f"toolset entry {tid}: a value looks like a secret; store only its NAME")
    for key in ("secret_ref", "bearer_env"):
        if (name := raw.get(key, "")) and not _NAME_RE.match(name):
            raise ValueError(f"toolset entry {tid}: {key} must be an env var or item NAME, got {name!r}")
    if raw["kind"] == "mcp" and not (raw.get("command") or raw.get("url") or (raw["tier"] == 2 and raw.get("ask"))):
        raise ValueError(f"toolset entry {tid}: an mcp entry needs a command or a url")
    return ToolEntry(**{**raw, "args": tuple(raw.get("args", ()))})


def load_toolset(path: Path | None = None) -> list[ToolEntry]:
    """Every entry of the toolset file, validated; raises ValueError naming the bad entry."""
    data = tomllib.loads((path or TOOLSET_PATH).read_text(encoding="utf-8"))
    entries = [_validate(raw) for raw in data.get("tool", [])]
    ids = [e.id for e in entries]
    if dupes := sorted({i for i in ids if ids.count(i) > 1}):
        raise ValueError(f"toolset entry {dupes[0]}: duplicate id")
    return entries


def _server_config(e: ToolEntry) -> dict[str, Any]:
    if e.command:
        return {"command": e.command, "args": list(e.args)}
    return {"url": e.url, **({"bearer_env": e.bearer_env} if e.bearer_env else {})}


def default_seed(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """``mcp.servers`` entries (McpServerConfig-shaped) for the verified, auth-free tier 1 MCP servers."""
    return {
        e.id: _server_config(e)
        for e in load_toolset(path)
        if e.kind == "mcp" and e.tier == 1 and e.auth == "none" and not e.unverified and not e.excluded
    }


def wizard_entries(path: Path | None = None) -> list[ToolEntry]:
    """The tier 2 entries the setup wizard offers."""
    return [e for e in load_toolset(path) if e.tier == 2 and not e.excluded]
