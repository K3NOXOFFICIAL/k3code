"""M1 efficiency: one token definition across providers, per-turn totals, tokens in /stats and collect()."""

from __future__ import annotations

import ast
import asyncio
import re
from pathlib import Path

import httpx
import pytest

from k3code.learning import optimizer
from k3code.learning.decisions import DecisionLog
from k3code.providers.anthropic import AnthropicProvider
from k3code.providers.claude_cli import _usage
from k3code.providers.types import Message
from k3code.usage import KINDS, UsageDB, format_stats

SRC = Path(__file__).resolve().parents[1] / "src" / "k3code"

ANTHROPIC_BODY = (
    'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":3,'
    '"cache_read_input_tokens":100,"cache_creation_input_tokens":50,"output_tokens":1}}}\n\n'
    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta",'
    '"text":"Hi"}}\n\n'
    'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":7}}\n\n'
    'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)


async def test_anthropic_and_claude_cli_count_the_same_turn_equally():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=ANTHROPIC_BODY.encode())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = AnthropicProvider(name="a", base_url="https://a.test", api_key="k", client=client)
    events = [e async for e in provider.stream([Message(role="user", content="hi")], [], "m")]
    api = events[-1].usage
    cli = _usage(
        {
            "usage": {
                "input_tokens": 3,
                "cache_read_input_tokens": 100,
                "cache_creation_input_tokens": 50,
                "output_tokens": 7,
            }
        }
    )
    assert (api.prompt_tokens, api.completion_tokens) == (cli.prompt_tokens, cli.completion_tokens) == (153, 7)


def test_per_turn_totals_add_up_to_the_session_total(tmp_path):
    db = UsageDB(tmp_path / "usage.db")
    for turn, tin, tout in (("t1", 100, 10), ("t1", 120, 12), ("t2", 300, 30)):
        db.record(
            "call", session="s1", tokens_in=tin, tokens_out=tout, tier="main", task_kind="interactive_turn", turn=turn
        )
    db.record("call", session="s1", tokens_in=5, tokens_out=1, tier="cheap", task_kind="title")  # side call, no turn
    (session,) = db.aggregate("session")
    turns = {g["key"]: g for g in db.aggregate("turn")}
    assert turns["t1"]["tokens_in"] == 220 and turns["t2"]["tokens_out"] == 30
    assert sum(g["tokens_in"] for g in turns.values()) == session["tokens_in"] == 525
    assert sum(g["tokens_out"] for g in turns.values()) == session["tokens_out"] == 53
    assert session["tokens_by_kind"]["interactive_turn"] == {"calls": 3, "tokens_in": 520, "tokens_out": 52}
    assert session["by_tier"]["cheap"]["tokens_in"] == 5


def test_stats_and_collect_report_tokens_per_tier_kind_and_turn(tmp_path):
    db = UsageDB(tmp_path / "usage.db")
    db.record(
        "call", session="s1", tokens_in=1000, tokens_out=100, tier="main", task_kind="interactive_turn", turn="t1"
    )
    db.record("call", session="s1", tokens_in=200, tokens_out=20, tier="cheap", task_kind="title", turn="t2")
    text = format_stats(db.aggregate("session"), "session")
    assert "1000/100" in text and "kinds: interactive_turn 1 calls (1000/100 tok)" in text
    m = optimizer.collect(db.rows(0), DecisionLog(tmp_path), [], since=0)
    assert m["tokens"] == 1320 and m["turns"] == 2 and m["tokens_per_turn"] == 660.0
    assert m["tokens_by_tier"] == {"main": 1100, "cheap": 220}
    assert m["tokens_by_kind"] == {"interactive_turn": 1100, "title": 220}


def _usage_record_kind(node: ast.AST) -> str | None:
    """The literal kind of a ``<...>.usage.record("kind", ...)`` call, else None."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "record"):
        return None
    target = node.func.value
    name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
    if name != "usage" or not node.args or not isinstance(node.args[0], ast.Constant):
        return None
    return node.args[0].value


def test_record_rejects_unknown_kinds_and_every_written_kind_is_listed(tmp_path):
    db = UsageDB(tmp_path / "usage.db")
    with pytest.raises(ValueError):
        db.record("made_up_kind")
    written = {
        kind
        for path in SRC.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (kind := _usage_record_kind(node)) is not None
    }
    assert written and written <= set(KINDS), written - set(KINDS)
    assert re.search(r"usage\.record\(", (SRC / "routing" / "caller.py").read_text())


async def test_gateway_call_rows_carry_the_turn_id(tmp_path, monkeypatch):
    from test_permissions_gateway import call, make_server, run_turn

    server, _ = make_server(tmp_path, ["one", "two"], monkeypatch)
    await call(server, "session.create", {"cwd": str(tmp_path)})
    await run_turn(server, "first task", [])
    await run_turn(server, "second task", [])
    rows = [r for r in server.usage.rows(0) if r["kind"] == "call"]
    turns = {r["turn"] for r in rows}
    assert len(turns) == 2 and "" not in turns
    assert {g["key"] for g in server.usage.aggregate("turn")} == turns


# --- aggregate(): SQL version against the original Python loop (issue #544) ---------------------------------------


def _reference_aggregate(db, by, session=None, days=None):
    """The aggregation as it was before it moved into SQL: one pass over every row."""
    import time as _time
    from collections import defaultdict

    where, args = [], []
    if session:
        where.append("session = ?")
        args.append(session)
    if days:
        where.append("ts >= ?")
        args.append(_time.time() - days * 86400)
    sql = (
        "SELECT ts, day, session, kind, provider, model, tokens_in, tokens_out, cost_usd, seconds, tier,"
        " task_kind, turn, cache_read, cache_write FROM events"
    )
    if where:
        sql += " WHERE " + " AND ".join(where)
    groups, calls = {}, defaultdict(lambda: defaultdict(int))
    for (
        ts,
        day,
        sess,
        kind,
        provider,
        model,
        t_in,
        t_out,
        cost,
        secs,
        tier,
        task_kind,
        turn,
        c_read,
        c_write,
    ) in db._db.execute(sql + " ORDER BY ts", args):
        key = {"day": day, "session": sess, "turn": turn}[by]
        g = groups.setdefault(
            key,
            {
                "key": key, "session": sess if by == "turn" else None, "tokens_in": 0, "tokens_out": 0,
                "cache_read": 0, "cache_write": 0, "cost_usd": None, "calls": 0, "failovers": 0, "retries": 0,
                "pauses": 0, "paused_seconds": 0.0, "tool_calls": 0, "approvals": 0, "escalations": 0,
                "outages": 0, "loop_guards": 0, "last_ts": 0.0, "by_model": {}, "by_tier": {}, "by_kind": {},
                "tokens_by_kind": {},
            },
        )  # fmt: skip
        g["last_ts"] = max(g["last_ts"], ts)
        g["tokens_in"] += t_in
        g["tokens_out"] += t_out
        g["cache_read"] += c_read
        g["cache_write"] += c_write
        if cost is not None:
            g["cost_usd"] = (g["cost_usd"] or 0.0) + cost
        if kind == "call":
            g["calls"] += 1
            calls[key][f"{provider}/{model}"] += 1
            if tier:
                t = g["by_tier"].setdefault(tier, {"calls": 0, "tokens_in": 0, "tokens_out": 0})
                t["calls"] += 1
                t["tokens_in"] += t_in
                t["tokens_out"] += t_out
                if cost is not None:
                    t["cost_usd"] = t.get("cost_usd", 0.0) + cost
            if task_kind:
                g["by_kind"][task_kind] = g["by_kind"].get(task_kind, 0) + 1
                k = g["tokens_by_kind"].setdefault(task_kind, {"calls": 0, "tokens_in": 0, "tokens_out": 0})
                k["calls"] += 1
                k["tokens_in"] += t_in
                k["tokens_out"] += t_out
        else:
            field = {
                "failover": "failovers", "retry": "retries", "pause": "pauses", "tool": "tool_calls",
                "approval": "approvals", "escalated": "escalations", "outage": "outages",
                "loop_guard": "loop_guards",
            }.get(kind)  # fmt: skip
            if field:
                g[field] += 1
            if kind == "pause":
                g["paused_seconds"] += secs
    for key, g in groups.items():
        g["by_model"] = dict(calls[key])
    return sorted(groups.values(), key=lambda g: g["last_ts"], reverse=True)


def _canon(rows):
    """Order-insensitive within equal ``last_ts`` (the tie order differs on purpose)."""
    return sorted(rows, key=lambda g: (-g["last_ts"], g["key"]))


def _approx_equal(a, b):
    assert len(a) == len(b)
    for x, y in zip(_canon(a), _canon(b), strict=True):
        assert x.keys() == y.keys()
        for k, v in x.items():
            if k == "by_tier":
                assert v.keys() == y[k].keys()
                for tier, entry in v.items():
                    assert entry == pytest.approx(y[k][tier])
                    assert entry.keys() == y[k][tier].keys()
            elif isinstance(v, float) or v is None:
                assert v == pytest.approx(y[k]) if v is not None else y[k] is None
            else:
                assert v == y[k], k


def _fixture_db(tmp_path):
    import time as _time

    db = UsageDB(tmp_path / "usage.db")
    now = _time.time()
    n = 0
    for s, sess in enumerate(("s1", "s2", "")):
        for d in range(4):
            ts = now - d * 86400 * 3 - s
            for kind in KINDS:
                n += 1
                db.record(
                    kind,
                    session=sess,
                    provider="p" + str(n % 2),
                    model="m" + str(n % 3),
                    tokens_in=n,
                    tokens_out=n * 2,
                    cost_usd=0.01 * n if n % 4 == 0 else None,
                    seconds=0.5 * n,
                    tier=("fast", "deep", "")[n % 3],
                    task_kind=("code", "", "chat")[n % 3],
                    turn=("t1", "t2", "")[(n + s) % 3],
                    cache_read=n % 5,
                    cache_write=n % 7,
                    ts=ts,
                )
    db.record("call", session="s1", ts=now - 1000, turn="same", tokens_in=1)  # two groups sharing a last_ts
    db.record("call", session="s2", ts=now - 1000, turn="same2", tokens_in=1)
    return db


@pytest.mark.parametrize("by", ["session", "day", "turn"])
@pytest.mark.parametrize("session", [None, "s1", ""])
@pytest.mark.parametrize("days", [None, 5])
def test_sql_aggregate_matches_the_python_loop(tmp_path, by, session, days):
    db = _fixture_db(tmp_path)
    _approx_equal(db.aggregate(by, session=session, days=days), _reference_aggregate(db, by, session, days))


def test_aggregate_rejects_unknown_grouping(tmp_path):
    with pytest.raises(ValueError):
        UsageDB(tmp_path / "u.db").aggregate("detail; DROP TABLE events")


def test_unknown_cost_stays_none_and_tier_has_no_cost_key(tmp_path):
    db = UsageDB(tmp_path / "u.db")
    db.record("call", session="a", tier="fast", tokens_in=3)
    db.record("call", session="b", tier="fast", tokens_in=3, cost_usd=0.5)
    by = {g["key"]: g for g in db.aggregate("session")}
    assert by["a"]["cost_usd"] is None and "cost_usd" not in by["a"]["by_tier"]["fast"]
    assert by["b"]["cost_usd"] == 0.5 and by["b"]["by_tier"]["fast"]["cost_usd"] == 0.5


def test_unfiltered_totals_skip_the_session_index(tmp_path):
    db = UsageDB(tmp_path / "u.db")
    plan = lambda sql, *a: " ".join(r[3] for r in db._db.execute("EXPLAIN QUERY PLAN " + sql, a))  # noqa: E731
    assert "events_session" not in plan("SELECT session, MAX(ts) FROM events NOT INDEXED GROUP BY session")
    assert "events_session" in plan("SELECT session, MAX(ts) FROM events WHERE session = ? GROUP BY session", "x")


async def test_aggregate_async_matches_and_tolerates_concurrent_writes(tmp_path):
    db = _fixture_db(tmp_path)
    task = asyncio.ensure_future(db.aggregate_async("session"))
    db.record("call", session="late", tokens_in=1)  # a write on the loop while the reader thread runs
    rows = await task
    assert {g["key"] for g in rows} >= {"s1", "s2", ""}
    assert {g["key"] for g in await db.aggregate_async("session")} == {g["key"] for g in db.aggregate("session")}
