"""Tests for the per-session ring of permission asks."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from k3code.gateway.asks import ARG_STR_CAP, ARGS_JSON_CAP, AskRing
from k3code.redact import REDACTED


def _clock() -> Callable[[], float]:
    ticks = iter(range(100, 1000))
    return lambda: float(next(ticks))


def test_add_is_pending_with_injected_clock() -> None:
    ring = AskRing(clock=_clock())
    rec = ring.add("bash", {"command": "ls"}, command="ls", pattern="ls *", rules={"bash": {"ls *": "allow"}})
    assert rec.status == "pending"
    assert rec.choice == "ask"
    assert rec.ts == 100.0
    assert rec.command == "ls"
    assert ring.get(rec.rid) == rec


def test_resolve_updates_record() -> None:
    ring = AskRing(clock=_clock())
    rec = ring.add("bash", {"command": "ls"})
    done = ring.resolve(rec.rid, status="allowed", choice="session", reason="user")
    assert (done.status, done.choice, done.reason) == ("allowed", "session", "user")
    assert ring.get(rec.rid) == done
    assert rec.status == "pending"  # the earlier record is not mutated


def test_recent_is_newest_first_and_limited() -> None:
    ring = AskRing(clock=_clock())
    rids = [ring.add("bash", {"n": i}).rid for i in range(3)]
    assert len(set(rids)) == 3
    assert [r["rid"] for r in ring.recent()] == rids[::-1]
    assert [r["rid"] for r in ring.recent(limit=2)] == rids[:0:-1]


def test_overflow_drops_oldest() -> None:
    ring = AskRing(maxlen=2, clock=_clock())
    first = ring.add("a", {})
    second = ring.add("b", {})
    third = ring.add("c", {})
    assert ring.get(first.rid) is None
    assert [r["rid"] for r in ring.recent()] == [third.rid, second.rid]
    with pytest.raises(KeyError):
        ring.resolve(first.rid, status="denied", choice="deny")


def test_resolve_unknown_rid_raises() -> None:
    with pytest.raises(KeyError):
        AskRing().resolve("nope", status="allowed", choice="once")


def test_secret_looking_args_are_redacted() -> None:
    ring = AskRing()
    args = {"api_key": "plain", "headers": {"Authorization": "x"}, "password": "p", "user_token": "t", "path": "/tmp"}
    rec = ring.add("web_fetch", args)
    assert rec.arguments["api_key"] == REDACTED
    assert rec.arguments["password"] == REDACTED
    assert rec.arguments["user_token"] == REDACTED
    assert rec.arguments["headers"]["Authorization"] == REDACTED
    assert rec.arguments["path"] == "/tmp"
    assert args["password"] == "p"  # the caller's dict is untouched


def test_long_string_is_capped_with_marker() -> None:
    rec = AskRing().add("write", {"content": "x" * (ARG_STR_CAP + 500)})
    content = rec.arguments["content"]
    assert content.startswith("x" * ARG_STR_CAP)
    assert len(content) < ARG_STR_CAP + 50
    assert "500 more chars" in content


def test_whole_arguments_json_is_capped() -> None:
    args = {f"k{i}": "y" * (ARG_STR_CAP - 10) for i in range(10)}
    rec = AskRing().add("write", args)
    assert rec.arguments["truncated"] is True
    assert len(json.dumps(rec.arguments)) < ARGS_JSON_CAP + 200


def test_recent_is_json_serialisable_with_dataclass_keys() -> None:
    ring = AskRing(clock=_clock())
    rec = ring.add("bash", {"command": "rm -rf build"}, command="rm -rf build", decision_message="Allow?")
    ring.resolve(rec.rid, status="denied", choice="deny")
    out = json.loads(json.dumps(ring.recent()))
    assert set(out[0]) == {
        "rid",
        "tool",
        "arguments",
        "command",
        "pattern",
        "rules",
        "decision_message",
        "status",
        "choice",
        "reason",
        "ts",
    }
    assert out[0]["status"] == "denied"
    assert out[0]["rules"] == {}


def test_clear_empties_ring() -> None:
    ring = AskRing()
    rec = ring.add("bash", {})
    ring.clear()
    assert ring.recent() == []
    assert ring.get(rec.rid) is None
