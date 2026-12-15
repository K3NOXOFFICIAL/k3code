"""Usage accounting: one SQLite event table at ``$K3CODE_HOME/usage.db`` plus aggregation for ``/stats``.

Rows are appended from router/loop events (model calls with token counts,
failovers, retries, pauses with the time they lasted, tool calls, approval
prompts). ``cost_usd`` stays NULL unless the provider reports a cost (the claude-cli provider passes on
Claude Code's own list-price figure, which is not what a Claude plan bills); stats then report cost as
unknown instead of inventing a number.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

from k3code import sqlstore
from k3code.paths import ensure_private_dir

logger = logging.getLogger("k3code.usage")

#: A failing usage write is logged at most this often (seconds).
_WARN_INTERVAL = 60.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    ts REAL NOT NULL,
    day TEXT NOT NULL,
    session TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    seconds REAL NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '',
    tier TEXT NOT NULL DEFAULT '',
    task_kind TEXT NOT NULL DEFAULT '',
    turn TEXT NOT NULL DEFAULT '',
    cache_read INTEGER NOT NULL DEFAULT 0,
    cache_write INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS events_day ON events(day);
CREATE INDEX IF NOT EXISTS events_session ON events(session);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
"""

#: Event kinds written to the table (every ``record`` call uses one of these; a test greps the sources for it).
#: ``escalated`` = a quality escalation (the attempt stalled); ``outage`` = a tier moved on because its providers
#: were all unreachable (not a quality signal); ``loop_guard`` = the loop guard fired on any tier.
KINDS = (
    "call",
    "failover",
    "retry",
    "pause",
    "tool",
    "approval",
    "escalated",
    "outage",
    "loop_guard",
    "subagent",
    "cache_regression",
)


_GROUP_COLUMNS = {"day": "day", "session": "session", "turn": "turn"}

_TOTALS_COLUMNS = (
    "MAX(ts), SUM(tokens_in), SUM(tokens_out), SUM(cache_read), SUM(cache_write), SUM(cost_usd),"
    " SUM(kind = 'call'), SUM(kind = 'failover'), SUM(kind = 'retry'), SUM(kind = 'pause'),"
    " SUM(CASE WHEN kind = 'pause' THEN seconds ELSE 0 END), SUM(kind = 'tool'), SUM(kind = 'approval'),"
    " SUM(kind = 'escalated'), SUM(kind = 'outage'), SUM(kind = 'loop_guard')"
)


def _aggregate(db: sqlite3.Connection, by: str, session: str | None, days: int | None) -> list[dict[str, Any]]:
    """The aggregation behind :meth:`UsageDB.aggregate`, as four grouped queries instead of one Python pass."""
    if by not in _GROUP_COLUMNS:
        raise ValueError("by must be 'session', 'day' or 'turn'")
    col = _GROUP_COLUMNS[by]  # from the fixed dict, never the argument string
    where: list[str] = []
    args: list[Any] = []
    if session:
        where.append("session = ?")
        args.append(session)
    if days:
        where.append("ts >= ?")
        args.append(time.time() - days * 86400)
    # Without a session filter the planner walks events_session in index order and looks up every row; a plain
    # scan with a temporary b-tree is about twice as fast.
    src = "events" if session else "events NOT INDEXED"

    def clause(extra: str = "") -> str:
        conds = where + ([extra] if extra else [])
        return " WHERE " + " AND ".join(conds) if conds else ""

    groups: dict[str, dict[str, Any]] = {}
    for key, *t in db.execute(
        f"SELECT {col}, {_TOTALS_COLUMNS} FROM {src}{clause()} GROUP BY {col} ORDER BY MAX(ts) DESC, {col}", args
    ):
        groups[key] = {
            "key": key,
            "session": None,
            "tokens_in": int(t[1]),
            "tokens_out": int(t[2]),
            "cache_read": int(t[3]),
            "cache_write": int(t[4]),
            "cost_usd": t[5],
            "calls": int(t[6]),
            "failovers": int(t[7]),
            "retries": int(t[8]),
            "pauses": int(t[9]),
            "paused_seconds": float(t[10]),
            "tool_calls": int(t[11]),
            "approvals": int(t[12]),
            "escalations": int(t[13]),
            "outages": int(t[14]),
            "loop_guards": int(t[15]),
            "last_ts": float(t[0]),
            "by_model": {},
            "by_tier": {},
            "by_kind": {},
            "tokens_by_kind": {},
        }
    if not groups:
        return []
    if by == "turn":  # the session of the group's earliest row (a bare column beside a lone MIN comes from that row)
        for key, sess, _ in db.execute(f"SELECT turn, session, MIN(ts) FROM {src}{clause()} GROUP BY turn", args):
            groups[key]["session"] = sess
    calls = clause("kind = 'call'")
    call_tier = "kind = 'call' AND tier <> ''"
    call_task_kind = "kind = 'call' AND task_kind <> ''"
    for key, provider, model, n in db.execute(
        f"SELECT {col}, provider, model, COUNT(*) FROM {src}{calls} GROUP BY {col}, provider, model"
        " ORDER BY provider, model",
        args,
    ):
        groups[key]["by_model"][f"{provider}/{model}"] = int(n)
    for key, tier, n, t_in, t_out, cost in db.execute(
        f"SELECT {col}, tier, COUNT(*), SUM(tokens_in), SUM(tokens_out), SUM(cost_usd) FROM {src}"
        f"{clause(call_tier)}"
        f" GROUP BY {col}, tier ORDER BY tier",
        args,
    ):
        entry = {"calls": int(n), "tokens_in": int(t_in), "tokens_out": int(t_out)}
        if cost is not None:  # only providers that report a cost (claude-cli) add this key
            entry["cost_usd"] = cost
        groups[key]["by_tier"][tier] = entry
    for key, task_kind, n, t_in, t_out in db.execute(
        f"SELECT {col}, task_kind, COUNT(*), SUM(tokens_in), SUM(tokens_out) FROM {src}"
        f"{clause(call_task_kind)}"
        f" GROUP BY {col}, task_kind ORDER BY task_kind",
        args,
    ):
        groups[key]["by_kind"][task_kind] = int(n)
        groups[key]["tokens_by_kind"][task_kind] = {"calls": int(n), "tokens_in": int(t_in), "tokens_out": int(t_out)}
    return list(groups.values())


class UsageDB:
    """Append-only usage events with ``by`` = ``session`` | ``day`` aggregation."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        ensure_private_dir(self.path.parent)  # $K3CODE_HOME: 0700 whatever the umask (issue #163)
        self._last_warn: float | None = None  # monotonic time of the last "write failed" warning
        self._db = sqlstore.connect(self.path)
        self._db.executescript(_SCHEMA)
        cols = {row[1] for row in self._db.execute("PRAGMA table_info(events)")}
        for col in ("tier", "task_kind", "turn"):  # M4a: databases from M2 lack these; M1: turn ids
            if col not in cols:
                self._db.execute(f"ALTER TABLE events ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        for col in ("cache_read", "cache_write"):  # prompt-cache tokens (part of tokens_in); older databases lack them
            if col not in cols:
                self._db.execute(f"ALTER TABLE events ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
        self._db.commit()

    def record(
        self,
        kind: str,
        *,
        session: str = "",
        provider: str = "",
        model: str = "",
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: float | None = None,
        seconds: float = 0.0,
        detail: str = "",
        ts: float | None = None,
        tier: str = "",
        task_kind: str = "",
        turn: str = "",
        cache_read: int = 0,
        cache_write: int = 0,
    ) -> None:
        if kind not in KINDS:
            raise ValueError(f"unknown usage event kind {kind!r}")
        ts = time.time() if ts is None else ts
        # Best effort: statistics must never fail a turn or abort a failover (disk full, locked, read-only, closed).
        try:
            self._db.execute(
                "INSERT INTO events (ts, day, session, kind, provider, model, tokens_in, tokens_out, cost_usd,"
                " seconds, detail, tier, task_kind, turn, cache_read, cache_write)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ts,
                    time.strftime("%Y-%m-%d", time.localtime(ts)),
                    session,
                    kind,
                    provider,
                    model,
                    tokens_in,
                    tokens_out,
                    cost_usd,
                    seconds,
                    detail[:500],
                    tier,
                    task_kind,
                    turn,
                    cache_read,
                    cache_write,
                ),
            )
            self._db.commit()
        except (sqlite3.Error, OSError) as exc:
            with contextlib.suppress(sqlite3.Error):
                self._db.rollback()  # do not leave a half-open transaction holding the write lock
            self._warn_write_failed(kind, exc)

    def _warn_write_failed(self, kind: str, exc: Exception) -> None:
        now = time.monotonic()
        if self._last_warn is not None and now - self._last_warn < _WARN_INTERVAL:
            return
        self._last_warn = now
        logger.warning("usage.db write failed (%s event dropped): %s: %s", kind, type(exc).__name__, exc)

    def prune(self, older_than_days: float, *, now: float | None = None) -> int:
        """Delete events older than ``older_than_days`` (the daemon calls it at start); returns rows deleted."""
        cutoff = (time.time() if now is None else now) - older_than_days * 86400
        with self._db:
            cur = self._db.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
        return cur.rowcount

    def compact(self) -> int:
        """Return the pages of pruned events to the filesystem; bytes freed (see :func:`sqlstore.compact`)."""
        return sqlstore.compact(self._db)

    def rows(self, since: float = 0.0) -> list[dict[str, Any]]:
        """Raw events with ``ts >= since`` as dicts (for the self-optimizer)."""
        cur = self._db.execute(
            "SELECT ts, session, kind, provider, model, detail, tier, task_kind, turn, tokens_in, tokens_out,"
            " cost_usd FROM events WHERE ts >= ? ORDER BY ts",
            (since,),
        )
        names = [c[0] for c in cur.description]
        return [dict(zip(names, r, strict=True)) for r in cur]

    def aggregate(
        self, by: str = "day", *, session: str | None = None, days: int | None = None
    ) -> list[dict[str, Any]]:
        """One dict per session, day or turn (newest first) with counters, tokens and per-model call counts.

        ``by="turn"`` groups by turn id (rows written without one are grouped under ``""``); the turn totals of a
        session add up to that session's totals.
        """
        return _aggregate(self._db, by, session, days)

    async def aggregate_async(
        self, by: str = "day", *, session: str | None = None, days: int | None = None
    ) -> list[dict[str, Any]]:
        """:meth:`aggregate` in a worker thread on its own read connection, so a large table does not stall the loop."""
        if by not in _GROUP_COLUMNS:
            raise ValueError("by must be 'session', 'day' or 'turn'")

        def run() -> list[dict[str, Any]]:
            db = sqlstore.connect(self.path)
            try:
                return _aggregate(db, by, session, days)
            finally:
                db.close()

        return await asyncio.to_thread(run)

    def turn_tokens(self, turn: str) -> tuple[int, int]:
        """(tokens in, tokens out) of every model call written for one turn id."""
        row = self._db.execute(
            "SELECT COALESCE(SUM(tokens_in), 0), COALESCE(SUM(tokens_out), 0) FROM events"
            " WHERE kind = 'call' AND turn = ?",
            (turn,),
        ).fetchone()
        return int(row[0]), int(row[1])

    def close(self) -> None:
        self._db.close()


def format_stats(rows: list[dict[str, Any]], by: str) -> str:
    """Plain-text table for the CLI / chat: totals per session, day or turn, then tokens per tier and task kind."""
    if not rows:
        return "No usage recorded yet."
    out = [f"Usage per {by}:"]
    for g in rows:
        cost = "unknown" if g["cost_usd"] is None else f"${g['cost_usd']:.4f}"
        models = ", ".join(f"{m}×{n}" for m, n in sorted(g["by_model"].items())) or "-"
        head = f"- {g['key'] or '(none)'}"
        if by == "turn" and g.get("session"):
            head += f" (session {g['session']})"
        out.append(
            f"{head}: tokens {g['tokens_in']}/{g['tokens_out']} in/out, cost {cost}, "
            f"calls {g['calls']} [{models}], failovers {g['failovers']}, retries {g['retries']}, "
            f"pauses {g['pauses']} ({g['paused_seconds']:.0f}s paused), tools {g['tool_calls']}, "
            f"approvals {g['approvals']}, escalations {g['escalations']}, outages {g['outages']}, "
            f"loop guards {g['loop_guards']}"
            + (
                f", prompt cache read/write {g['cache_read']}/{g['cache_write']} tok"
                if g["cache_read"] or g["cache_write"]
                else ""
            )
        )
        tiers = ", ".join(
            f"{t} {v['calls']} calls ({v['tokens_in']}/{v['tokens_out']} tok)" for t, v in sorted(g["by_tier"].items())
        )
        if tiers:
            out.append(f"    tiers: {tiers}")
        if g["tokens_by_kind"]:
            out.append(
                "    kinds: "
                + ", ".join(
                    f"{k} {v['calls']} calls ({v['tokens_in']}/{v['tokens_out']} tok)"
                    for k, v in sorted(g["tokens_by_kind"].items())
                )
            )
    return "\n".join(out)
