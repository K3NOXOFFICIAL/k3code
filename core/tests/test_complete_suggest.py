"""complete.suggest: k3suite pins and suggestions for Tab, through an argv allowlist, masked, never an error."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from k3code.commands import k3suite_cmd
from k3code.commands.k3suite_cmd import clamp_limit, parse_pins, parse_suggest, suggest_items
from k3code.gateway import server as srv

# fake credential, built by concatenation so no scanner takes it for a real one
PREFIXED = "gh" + "p_" + "A1b2" * 9

SUGGEST_OUT = json.dumps(
    [
        {"cmd": "git status", "why": "run often here", "score": 0.92},
        {"cmd": "echo a # b", "why": "used in this repo", "score": 0.5},
        {"why": "no cmd", "score": 0.4},
        "ls",
    ]
)
PIN_OUT = "2026-12-12 10:00 make test\ncargo build --release\n"


class _Proc:
    def __init__(self, out: str, hang: bool = False) -> None:
        self.returncode = 0
        self._out = out.encode()
        self._hang = hang
        self.pid = 4243  # fake: os.killpg is patched wherever a run times out
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        if self._hang:
            await asyncio.sleep(60)
        return self._out, b""

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        return -9


def _fake_k3suite(monkeypatch: pytest.MonkeyPatch, outputs: dict[str, str]) -> list[list[str]]:
    """Fake binary: the output of ``k3suite <first arg>`` (``list`` means pins)."""
    calls: list[list[str]] = []
    monkeypatch.setattr(k3suite_cmd.shutil, "which", lambda name: "/usr/bin/k3suite")

    async def fake_exec(*argv: str, **kw: Any) -> _Proc:
        calls.append(list(argv))
        return _Proc(outputs.get(argv[1], ""))

    monkeypatch.setattr(k3suite_cmd.asyncio, "create_subprocess_exec", fake_exec)
    return calls


def test_parse_suggest_reads_the_json_array_in_rank_order() -> None:
    assert parse_suggest(SUGGEST_OUT) == [("git status", "run often here"), ("echo a # b", "used in this repo")]
    assert parse_suggest('[{"cmd": "ls -la", "score": 1}]\n') == [("ls -la", "")]
    assert [parse_suggest(raw) for raw in ("0.92 git status  # often", "{}", "")] == [[], [], []]


def test_parse_pins_strips_the_time_when_present() -> None:
    assert parse_pins(PIN_OUT) == ["make test", "cargo build --release"]


def test_clamp_limit() -> None:
    assert [clamp_limit(v) for v in (None, "5", True, 0, -3, 3, 20, 99)] == [8, 8, 8, 1, 1, 3, 20, 20]


@pytest.mark.parametrize(
    "args",
    [
        ["vault", "get", "x"],
        ["list", "vault", "-n", "5"],
        ["suggest", "--limit", "5", "--json", "--cwd", "-x"],
        ["suggest", "--limit", "5", "--json", "--last", "x"],
        ["list", "cmd"],
    ],
)
async def test_allowlist_refuses_before_spawning(monkeypatch: pytest.MonkeyPatch, args: list[str]) -> None:
    calls = _fake_k3suite(monkeypatch, {})
    rc, out, err = await k3suite_cmd._k3suite_run("/usr/bin/k3suite", args)
    assert (rc, out) == (-1, "") and "not allowed" in err
    assert calls == []


async def test_pins_first_then_suggestions_with_argv(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    calls = _fake_k3suite(monkeypatch, {"list": PIN_OUT, "suggest": SUGGEST_OUT})
    items = await suggest_items(str(tmp_path), 8, "")
    assert [(i["text"], i["kind"]) for i in items] == [
        ("make test", "pin"),
        ("cargo build --release", "pin"),
        ("git status", "suggest"),
        ("echo a # b", "suggest"),
    ]
    assert sorted(calls) == [
        ["/usr/bin/k3suite", "list", "pin", "-n", "8"],
        ["/usr/bin/k3suite", "suggest", "--limit", "8", "--json", "--cwd", str(tmp_path)],
    ]
    assert len(await suggest_items(str(tmp_path), 3, "")) == 3


async def test_query_filters_case_insensitively_prefix_first(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_k3suite(monkeypatch, {"list": "2026-12-12 10:00 cargo GIT x\n", "suggest": SUGGEST_OUT})
    items = await suggest_items("/tmp", 8, "Git")
    assert [i["text"] for i in items] == ["git status", "cargo GIT x"]
    assert ["/usr/bin/k3suite", "list", "pin", "-n", "20", "--", "Git"] in calls


async def test_secret_looking_items_are_dropped_not_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    out = json.dumps(
        [
            {"cmd": f"curl -H 'Authorization: token {PREFIXED}' x", "why": "often", "score": 0.9},
            {"cmd": "ls", "why": f"after echo {PREFIXED}", "score": 0.8},
        ]
    )
    _fake_k3suite(monkeypatch, {"list": f"2026-12-12 10:00 echo {PREFIXED}\n", "suggest": out})
    items = await suggest_items("/tmp", 8, "")
    assert PREFIXED not in str(items)
    assert [(i["text"], i["kind"]) for i in items] == [("ls", "suggest")]


async def test_suggest_timeout_kills_the_child_and_keeps_pins(monkeypatch: pytest.MonkeyPatch) -> None:
    procs: list[tuple[list[str], _Proc]] = []
    monkeypatch.setattr(k3suite_cmd.shutil, "which", lambda name: "/usr/bin/k3suite")
    monkeypatch.setattr(k3suite_cmd, "TIMEOUT_SECONDS", 0.05)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(k3suite_cmd.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))

    async def fake_exec(*argv: str, **kw: Any) -> _Proc:
        proc = _Proc(PIN_OUT if argv[1] == "list" else SUGGEST_OUT, hang=argv[1] == "suggest")
        procs.append((list(argv), proc))
        return proc

    monkeypatch.setattr(k3suite_cmd.asyncio, "create_subprocess_exec", fake_exec)
    items = await suggest_items("/tmp", 8, "")
    assert [i["kind"] for i in items] == ["pin", "pin"]
    hung = [(argv, proc) for argv, proc in procs if argv[1] == "suggest"]
    assert len(hung) == 1 and "--json" in hung[0][0]
    assert killed == [(hung[0][1].pid, k3suite_cmd.signal.SIGKILL)]


async def test_missing_binary_or_failing_k3suite_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(k3suite_cmd.shutil, "which", lambda name: None)
    assert await suggest_items("/tmp", 8, "") == []

    async def no_binary(*argv: str, **kw: Any) -> _Proc:
        raise AssertionError("no child without a binary")

    monkeypatch.setattr(k3suite_cmd.asyncio, "create_subprocess_exec", no_binary)
    assert await srv._complete_suggest(_FakeServer(), {"cwd": "/tmp"}) == {"items": []}

    async def old_k3suite(binary: str, args: list[str]) -> tuple[int, str, str]:
        return 2, "", "error: unrecognized subcommand 'suggest'"

    monkeypatch.setattr(k3suite_cmd.shutil, "which", lambda name: "/usr/bin/k3suite")
    monkeypatch.setattr(k3suite_cmd, "_k3suite_run", old_k3suite)
    assert await suggest_items("/tmp", 8, "") == []


class _FakeServer:
    live: dict = {}


async def test_rpc_returns_the_contract_shape(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    seen: list[list[str]] = []

    async def fake_run(binary: str, args: list[str]) -> tuple[int, str, str]:
        seen.append(args)
        return 0, (PIN_OUT if args[0] == "list" else SUGGEST_OUT), ""

    monkeypatch.setattr(k3suite_cmd.shutil, "which", lambda name: "/usr/bin/k3suite")
    monkeypatch.setattr(k3suite_cmd, "_k3suite_run", fake_run)
    monkeypatch.chdir(tmp_path)
    got = await srv._complete_suggest(_FakeServer(), {"limit": 99})
    assert set(got) == {"items"} and len(got["items"]) == 4
    assert all(set(i) == {"text", "why", "kind"} and i["kind"] in ("pin", "suggest") for i in got["items"])
    # limit 99 clamped; cwd defaults to the process's
    assert ["suggest", "--limit", "20", "--json", "--cwd", str(tmp_path)] in seen


async def test_rpc_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(cwd: str, limit: int, query: str) -> list[dict[str, str]]:
        raise RuntimeError("k3suite exploded")

    monkeypatch.setattr(k3suite_cmd, "suggest_items", boom)
    assert await srv._complete_suggest(_FakeServer(), {"cwd": "/tmp", "query": 5}) == {"items": []}


def test_rpc_is_registered_and_needs_auth() -> None:
    assert srv._HANDLERS["complete.suggest"] is srv._complete_suggest
    assert srv._requires_auth("complete.suggest", {})
