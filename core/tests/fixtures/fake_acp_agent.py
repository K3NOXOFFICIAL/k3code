"""A scripted ACP agent on stdio for the AcpClient tests. FAKE_ACP_SCRIPT picks what it does on a prompt:

echo            reports one tool call and answers "echo: <text>"
ask-permission  puts one permission request to the client and reports the result it got as JSON text;
                FAKE_ACP_OPTIONS lists the option kinds it offers (default: all four, allow_always first)
hang            sends one chunk, then never answers; ignores session/cancel and SIGTERM
crash           sends one chunk, then exits mid-turn
garbage         sends a line that is not JSON, a JSON array and an over-long line, then answers normally
env             reports FAKE_ACP_VALUE and its working directory as JSON text
probe           asks the client for fs/read_text_file; reports the error code, the client capabilities it got and
                whether authenticate was called, as JSON text
mute            writes to stderr (FAKE_ACP_VALUE too) and never answers initialize
nosession       answers initialize, never session/new
flood           sends FAKE_ACP_FLOOD chunks and tool calls of 1000 bytes each
version         answers initialize with a protocol version no client speaks
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time

SCRIPT = os.environ.get("FAKE_ACP_SCRIPT", "echo")
state: dict = {"caps": None, "authenticated": False, "next": 1000}


def send(msg: dict) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
    sys.stdout.flush()


def update(sid: str, upd: dict) -> None:
    send({"method": "session/update", "params": {"sessionId": sid, "update": upd}})


def chunk(sid: str, text: str) -> None:
    update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})


def ask(method: str, params: dict) -> dict:
    """A request to the client; waits for its answer."""
    state["next"] += 1
    rid = state["next"]
    send({"id": rid, "method": method, "params": params})
    while line := sys.stdin.readline():
        msg = json.loads(line)
        if msg.get("id") == rid and "method" not in msg:
            return msg
    sys.exit(0)


def prompt(sid: str, text: str) -> str:
    if SCRIPT == "echo":
        update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "read: README.md", "status": "pending"})
        chunk(sid, "echo: ")
        chunk(sid, text)
    elif SCRIPT == "ask-permission":
        kinds = os.environ.get("FAKE_ACP_OPTIONS", "allow_always,allow_once,reject_once,reject_always").split(",")
        options = [{"optionId": f"opt-{kind}", "name": kind, "kind": kind} for kind in kinds]
        tool = {"toolCallId": "t1", "title": "bash: ls", "kind": "execute", "status": "pending"}
        answer = ask("session/request_permission", {"sessionId": sid, "toolCall": tool, "options": options})
        chunk(sid, json.dumps(answer.get("result")))
    elif SCRIPT == "hang":
        chunk(sid, "thinking")
        while True:
            time.sleep(1)
    elif SCRIPT == "crash":
        chunk(sid, "partial")
        os._exit(3)
    elif SCRIPT == "garbage":
        sys.stdout.write("this is not json\n[1, 2]\n")
        chunk(sid, "x" * 100_000)
        chunk(sid, "fine")
    elif SCRIPT == "flood":
        for i in range(int(os.environ.get("FAKE_ACP_FLOOD", "100"))):
            update(sid, {"sessionUpdate": "tool_call", "toolCallId": f"t{i}", "title": "t" * 1000})
            chunk(sid, "x" * 1000)
    elif SCRIPT == "env":
        chunk(sid, json.dumps({"value": os.environ.get("FAKE_ACP_VALUE"), "cwd": os.getcwd()}))
    elif SCRIPT == "probe":
        answer = ask("fs/read_text_file", {"sessionId": sid, "path": os.path.join(os.getcwd(), "README.md")})
        report = {
            "error": (answer.get("error") or {}).get("code"),
            "caps": state["caps"],
            "authenticated": state["authenticated"],
        }
        chunk(sid, json.dumps(report))
    return "end_turn"


def main() -> None:
    if SCRIPT == "mute":
        sys.stderr.write(f"agent starting\nDB_PASSWORD=hunter2hunter2\nvalue {os.environ.get('FAKE_ACP_VALUE')}\n")
        sys.stderr.flush()
        while sys.stdin.readline():
            pass
        return
    if SCRIPT == "hang":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while line := sys.stdin.readline():
        msg = json.loads(line)
        method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method == "initialize":
            state["caps"] = params.get("clientCapabilities")
            version = 99 if SCRIPT == "version" else params.get("protocolVersion")
            send({"id": rid, "result": {"protocolVersion": version, "agentCapabilities": {}, "authMethods": []}})
        elif method == "authenticate":
            state["authenticated"] = True
            send({"id": rid, "result": {}})
        elif method == "session/new" and SCRIPT == "nosession":
            continue
        elif method == "session/new":
            send({"id": rid, "result": {"sessionId": "fake-1"}})
        elif method == "session/prompt":
            text = "".join(block.get("text", "") for block in params.get("prompt") or [])
            send({"id": rid, "result": {"stopReason": prompt(params["sessionId"], text)}})
        elif method is not None and rid is not None:
            send({"id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}})


if __name__ == "__main__":
    main()
