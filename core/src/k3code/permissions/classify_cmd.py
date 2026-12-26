"""``k3code classify``: auto mode's permission classifier for another program, one tool call per run.

Reads one JSON object from stdin, ``{"tool": str, "arguments": object, "cwd": str, "user_messages": [str]}``, and
writes one JSON line to stdout, ``{"verdict": "allow"|"block"|"none", "reason": str}``. "none": the model gave no
verdict, the caller must decide by other means. Only the user's own config is read: a project must not choose the
model, the timeout or anything else of the check that judges its calls.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sys
from typing import Any, BinaryIO

logger = logging.getLogger(__name__)

MAX_INPUT_BYTES = 1_000_000
#: Characters of ``tool`` and ``cwd``: both reach the model whole, unlike the arguments and the messages
MAX_TOOL_CHARS = 256
MAX_CWD_CHARS = 4096


class InputError(ValueError):
    """The input is not a request. The message names the field, never what is in it."""


def read_request(stream: BinaryIO) -> dict[str, Any]:
    raw = stream.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise InputError(f"more than {MAX_INPUT_BYTES} bytes")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise InputError("not valid JSON") from None
    if not isinstance(data, dict):
        raise InputError("not a JSON object")
    for name, limit in (("tool", MAX_TOOL_CHARS), ("cwd", MAX_CWD_CHARS)):
        value = data.get(name)
        # one printable line: a line break could add a line of its own to what the model reads
        if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
            raise InputError(f"{name}: want one line of text, at most {limit} characters")
    if not isinstance(data.get("arguments"), dict):
        raise InputError("arguments: want an object")
    said = data.get("user_messages")
    if not isinstance(said, list) or not all(isinstance(m, str) for m in said):
        raise InputError("user_messages: want a list of strings")
    return data


async def judge(config: Any, request: dict[str, Any], timeout_s: float | None = None) -> dict[str, str]:
    """The verdict on ``request``. ``permissions.classifier`` being off does not matter: the caller asked for one."""
    from k3code.cli import _close_providers, _cooldown_path
    from k3code.permissions.classifier import cheap_tier_configured, classifier_settings, classify
    from k3code.providers import make_providers
    from k3code.providers.types import Message, ToolCall
    from k3code.router import CooldownStore
    from k3code.routing.caller import ModelCaller
    from k3code.routing.tiers import Tier, TierRouters

    try:
        providers = make_providers(config.providers)
    except Exception as e:  # noqa: BLE001 - e.g. a key that cannot be resolved; its text may name the secret
        logger.info("classify: no provider: %s", type(e).__name__)
        providers = []
    if not providers:
        return {"verdict": "none", "reason": "no usable provider"}

    def routers(_session_id: str) -> TierRouters:
        cooldowns = CooldownStore(path=_cooldown_path())
        tiers = TierRouters(providers, config, cooldowns=cooldowns)
        if cheap_tier_configured(config):
            return tiers
        # without a cheap tier the model the user works with, not whatever each provider calls "default"
        return TierRouters(providers, config, cooldowns=cooldowns, fallback_router=tiers.get(Tier.MAIN))

    try:
        verdict = await classify(
            ModelCaller(routers, config, None),
            ToolCall(id="classify", name=request["tool"], arguments=request["arguments"]),
            [Message(role="user", content=text) for text in request["user_messages"]],
            cwd=request["cwd"],
            timeout_s=timeout_s or classifier_settings(config).timeout_s,
        )
    finally:
        await _close_providers(providers)
    if verdict.failed:
        return {"verdict": "none", "reason": verdict.reason}
    return {"verdict": "allow" if verdict.action == "allow" else "block", "reason": verdict.reason}


def run(load_config: Any, timeout_s: float | None = None) -> int:
    """The command: its exit status, 2 for invalid input. ``load_config``: called once the input is valid."""
    import asyncio

    try:
        request = read_request(sys.stdin.buffer)
    except InputError as e:
        print(f"k3code classify: invalid input: {e}", file=sys.stderr)
        return 2
    with contextlib.redirect_stdout(sys.stderr):  # stdout carries the verdict only
        result = asyncio.run(judge(load_config(), request, timeout_s))
    print(json.dumps(result), flush=True)
    return 0
