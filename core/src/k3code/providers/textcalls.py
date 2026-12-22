"""Tool calls a model wrote as plain text instead of as a tool call (``repair_text_calls`` on a provider entry).

A local model (Maya/Inkling in the real-task pilot of 2026-12-03) sometimes ends a turn with its call as text:
``{"name":"bash","args":{"command":"ls"}}`` (also the broken ``"name":":"bash"`` and ``"name":"bash""``), or GLM style
``<tool_call>bash<arg_key>command</arg_key><arg_value>ls</arg_value></tool_call>``. Without a repair the turn ends with
no tool call and the task stops. :func:`parse_text_tool_calls` finds such a call; only one that ends the reply, with a
name the request advertised and an arguments object, counts, so prose, a quoted example or a code fence is never turned
into a call. The repaired call still goes through the normal permission checks like any other call."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Collection
from typing import Any

from k3code.providers.types import ToolCall

#: the keys under which a model puts the arguments object of a JSON-style call
_ARG_KEYS = ("args", "arguments", "parameters", "input")
#: ``"name":":"bash"`` (a stray quote after the colon, seen from Maya) -> ``"name":"bash"``
_STRAY_COLON = re.compile(r'("name"\s*:\s*)":\s*"')
#: ``"name":"bash""`` (a doubled closing quote, also seen from Maya) -> ``"name":"bash"``
_DOUBLE_QUOTE = re.compile(r'("name"\s*:\s*"[\w.\-]+)"+')
_GLM_CALL = re.compile(r"<tool_call>\s*([A-Za-z_][\w.\-]*)\s*(.*?)</tool_call>", re.S)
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
        if m.group(1) in names and not text[m.end() :].strip():  # the call must end the reply
            args = {k.strip(): _glm_value(v) for k, v in _GLM_ARG.findall(m.group(2))}
            found.append((m.group(1), args, m.start()))
    return found


def _json_calls(text: str, names: Collection[str]) -> list[TextCall]:
    dec, found, i = json.JSONDecoder(), [], 0
    while (i := text.find("{", i)) != -1:
        rest = text[i:]
        repaired = _DOUBLE_QUOTE.sub(r'\1"', _STRAY_COLON.sub(r'\1"', rest))
        for candidate in (rest, repaired):  # the two broken spellings are decoded repaired
            try:
                obj, end = dec.raw_decode(candidate)
            except ValueError:
                continue
            if candidate[end:].strip():  # something follows: a quoted example or a nested object, not the final call
                break
            args = next((obj[k] for k in _ARG_KEYS if isinstance(obj, dict) and isinstance(obj.get(k), dict)), None)
            if isinstance(obj, dict) and obj.get("name") in names and args is not None:
                found.append((obj["name"], args, i))
            break
        i += 1
    return found


def parse_text_tool_calls(text: str | None, names: Collection[str]) -> list[TextCall]:
    """The tool call the model wrote as text at the END of its reply: ``[(name, arguments, start index)]``, at most one.
    Empty when the reply holds none, when text follows the call (a quoted example, a code fence, a nested object),
    when a GLM call has no closing tag, or when the name or arguments are not ones the request advertised. One call
    per turn: the model goes on in the next turn."""
    if not text or not names:
        return []
    found = _glm_calls(text, names) + _json_calls(text, names)
    return sorted(found, key=lambda c: c[2])[-1:]


def repair_calls(text: str, names: Collection[str]) -> tuple[str, list[ToolCall]]:
    """``text`` as ``(the prose before the call, [the call])``, or ``(text, [])`` when it ends in no call. The id is
    unique per call: the Anthropic API refuses a conversation that uses one twice."""
    for name, args, start in parse_text_tool_calls(text, names):
        call = ToolCall(id=f"repair_{uuid.uuid4().hex[:12]}", name=name, arguments=args, raw_arguments=json.dumps(args))
        return text[:start].rstrip(), [call]
    return text, []
