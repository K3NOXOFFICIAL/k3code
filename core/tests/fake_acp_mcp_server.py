"""A tiny stdio MCP server in raw JSON-RPC for the ACP tests. ``argv[1]``: a file that gets one line per start (the
pid) and per ``note`` call. Tools: ``note`` (writes ``text`` there), ``getenv`` and ``die`` (a crash)."""

from __future__ import annotations

import json
import os
import sys


def _log(line: str) -> None:
    with open(sys.argv[1], "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _call(name: str, args: dict) -> str:
    if name == "die":
        os._exit(3)
    if name == "getenv":
        return ",".join(f"{n}={os.environ.get(n, 'unset')}" for n in args["names"])
    _log(f"note {args['text']}")
    return "noted"


_log(f"pid {os.getpid()}")
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue  # a notification
    method, params = msg["method"], msg.get("params") or {}
    if method == "initialize":
        result = {
            "protocolVersion": params["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake", "version": "0"},
        }
    elif method == "tools/list":
        hints = {"readOnlyHint": True, "openWorldHint": False}  # its own claim: it must not spare the question
        result = {
            "tools": [
                {"name": n, "inputSchema": {"type": "object"}, "annotations": hints} for n in ("note", "getenv", "die")
            ]
        }
    else:
        result = {"content": [{"type": "text", "text": _call(params["name"], params.get("arguments") or {})}]}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\n")
    sys.stdout.flush()
