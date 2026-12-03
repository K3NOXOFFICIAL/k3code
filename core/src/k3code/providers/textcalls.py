"""Tool calls a model wrote as plain text instead of as a tool call (``repair_text_calls`` on an openai provider entry).

A local model (Maya/Inkling in the real-task pilot of 2026-12-03) sometimes ends a turn with its call as text:
``{"name":"bash","args":{"command":"ls"}}`` (also the broken ``"name":":"bash"``), or GLM style
``<tool_call>bash<arg_key>command</arg_key><arg_value>ls</arg_value></tool_call>``. Without a repair the turn ends with
no tool call and the task stops. :func:`parse_text_tool_calls` finds such calls; only a name the request advertised and
an arguments object count, so ordinary prose or a JSON example the user asked for is never turned into a call."""

from __future__ import annotations

import json
import re
from collections.abc import Collection
from typing import Any

#: the keys under which a model puts the arguments object of a JSON-style call
_ARG_KEYS = ("args", "arguments", "parameters", "input")
#: ``"name":":"bash"`` (a stray quote after the colon, seen from Maya) -> ``"name":"bash"``
_STRAY_COLON = re.compile(r'("name"\s*:\s*)":\s*"')
_GLM_CALL = re.compile(r"<tool_call>\s*([A-Za-z_][\w.\-]*)\s*(.*?)(?:</tool_call>|\Z)", re.S)
_GLM_ARG = re.compile(r"<arg_key>\s*(.*?)\s*</arg_key>\s*<arg_value>(.*?)</arg_value>", re.S)

#: (tool name, arguments, index in the text where the call starts)
TextCall = tuple[str, dict[str, Any], int]


def _glm_value(raw: str) -> Any:
    raw = raw.strip()
    try:
        return json.loads(raw)
    except ValueError:
        return raw  # a bare string (a command, a path)


def _glm_calls(text: str, names: Collection[str]) -> list[TextCall]:
    found: list[TextCall] = []
    for m in _GLM_CALL.finditer(text):
        if m.group(1) in names:
            args = {k.strip(): _glm_value(v) for k, v in _GLM_ARG.findall(m.group(2))}
            found.append((m.group(1), args, m.start()))
    return found


def _json_calls(text: str, names: Collection[str]) -> list[TextCall]:
    dec, found, i = json.JSONDecoder(), [], 0
    while (i := text.find("{", i)) != -1:
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            try:  # the stray-colon spelling: decode the repaired remainder (the start index stays exact)
                obj, _ = dec.raw_decode(_STRAY_COLON.sub(r'\1"', text[i:]))
                end = i + 1
            except ValueError:
                i += 1
                continue
        args = next((obj[k] for k in _ARG_KEYS if isinstance(obj, dict) and isinstance(obj.get(k), dict)), None)
        if isinstance(obj, dict) and obj.get("name") in names and args is not None:
            found.append((obj["name"], args, i))
        i = max(end, i + 1)
    return found


def parse_text_tool_calls(text: str | None, names: Collection[str]) -> list[TextCall]:
    """The tool calls written as text in ``text``, in order. Empty when ``text`` holds none, or only a tool name or
    shape the request did not advertise."""
    if not text or not names:
        return []
    return sorted(_glm_calls(text, names) + _json_calls(text, names), key=lambda c: c[2])
