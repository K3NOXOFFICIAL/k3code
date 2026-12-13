"""Slim tool schemas for local models (``tool_profile: slim`` on a provider entry).

Same tool names and parameter names, so a model that learned k3code's tools calls them the same way. Only the text
around them is cut: the description keeps its first sentence (at most ``MAX_DESCRIPTION`` characters) and the
per-parameter prose goes. On a local model (Maya/Inkling) with prefix caching this halved the prompt tokens of a 90-task
agent run (1395k to 649k) with the same pass rate. ``required``, types, ``items`` and ``enum`` are kept: a call is
validated against them.
"""

from __future__ import annotations

import re
from typing import Any

from k3code.providers.types import ToolSpec

MAX_DESCRIPTION = 140
_KEEP = ("type", "items", "enum", "default")


def first_sentence(text: str, limit: int = MAX_DESCRIPTION) -> str:
    head = re.split(r"(?<=[.!?])\s", (text or "").strip(), maxsplit=1)[0]
    return head[:limit]


def _slim_schema(schema: Any) -> Any:
    if not isinstance(schema, dict):
        return schema
    out = {k: v for k, v in schema.items() if k in _KEEP or k in ("properties", "required", "additionalProperties")}
    if isinstance(out.get("properties"), dict):
        out["properties"] = {name: _slim_schema(prop) for name, prop in out["properties"].items()}
    if isinstance(out.get("items"), dict):
        out["items"] = _slim_schema(out["items"])
    return out


def slim_tool_specs(specs: list[ToolSpec]) -> list[ToolSpec]:
    """A shortened copy of ``specs``; the originals are not touched."""
    return [
        ToolSpec(
            name=s.name,
            description=first_sentence(s.description),
            parameters=_slim_schema(s.parameters),
            side_effect=s.side_effect,
        )
        for s in specs
    ]
