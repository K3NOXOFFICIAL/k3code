"""A stdio MCP server written as raw JSON-RPC lines, so its tools/list can put any JSON value on the wire (an SDK
server would type the annotations first). ``argv[1]`` is a JSON object: tool name -> its ``annotations`` object."""

from __future__ import annotations

import json
import sys

TOOLS = json.loads(sys.argv[1])


def _send(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue  # a notification
    method, rid = msg.get("method"), msg["id"]
    if method == "initialize":
        version = msg.get("params", {}).get("protocolVersion", "2025-06-18")
        _send(
            {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "raw", "version": "0"},
                },
            }
        )
    elif method == "tools/list":
        tools = [{"name": name, "inputSchema": {"type": "object"}, "annotations": ann} for name, ann in TOOLS.items()]
        _send({"jsonrpc": "2.0", "id": rid, "result": {"tools": tools}})
    else:
        _send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"no method {method}"}})
