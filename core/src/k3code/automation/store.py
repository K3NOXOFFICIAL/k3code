"""SQLite persistence for loops, scheduled jobs, run history, automations and suggestions.

One file, ``$K3CODE_HOME/automation.db`` (WAL, so the CLI can edit while the daemon runs). Rows come back as
plain dicts; columns listed in ``JSON_COLS`` are decoded/encoded transparently.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from k3code import sqlstore
from k3code.paths import ensure_private_dir

_SCHEMA = """
CREATE TABLE IF NOT EXISTS loops (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, prompt TEXT NOT NULL, schedule TEXT,
    self_paced INTEGER NOT NULL DEFAULT 0,
    times INTEGER, until_cond TEXT, max_ticks INTEGER NOT NULL DEFAULT 50, ticks INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'active', next_run_at REAL, last_run_at REAL, created_at REAL NOT NULL,
    cwd TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', last_result TEXT NOT NULL DEFAULT '',
    stop_reason TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, prompt TEXT NOT NULL, schedule TEXT NOT NULL, cwd TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'active', next_run_at REAL, created_at REAL NOT NULL,
    retry TEXT, quota_hold_until REAL, grace_s REAL NOT NULL DEFAULT 21600, last_status TEXT NOT NULL DEFAULT '',
    run_requested INTEGER NOT NULL DEFAULT 0, mode TEXT NOT NULL DEFAULT 'auto', run_count INTEGER NOT NULL DEFAULT 0,
    yolo_ok INTEGER NOT NULL DEFAULT 0, session_id TEXT, fresh INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS agent_jobs (
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, session_id TEXT NOT NULL, prompt TEXT NOT NULL, interval TEXT,
    mode TEXT NOT NULL DEFAULT 'interval', forever INTEGER NOT NULL DEFAULT 0, caps TEXT NOT NULL DEFAULT '{}',
    budget TEXT NOT NULL DEFAULT '{}', spent TEXT NOT NULL DEFAULT '{}', state TEXT NOT NULL DEFAULT 'active',
    cwd TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', permission_mode TEXT NOT NULL DEFAULT '',
    allow TEXT NOT NULL DEFAULT '[]', deny TEXT NOT NULL DEFAULT '[]', yolo_ok INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    last_tick_at REAL, next_run_at REAL, ticks INTEGER NOT NULL DEFAULT 0, stop_reason TEXT NOT NULL DEFAULT '',
    last_result TEXT NOT NULL DEFAULT '',
    guard_hash TEXT NOT NULL DEFAULT '', guard_count INTEGER NOT NULL DEFAULT 0,
    error_streak INTEGER NOT NULL DEFAULT 0,
    request_key TEXT NOT NULL DEFAULT '', request_params TEXT NOT NULL DEFAULT '{}',
    description TEXT NOT NULL DEFAULT '', guards TEXT NOT NULL DEFAULT '{}',
    session_policy TEXT NOT NULL DEFAULT 'continue', task TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS job_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, owner_kind TEXT NOT NULL DEFAULT 'job',
    scheduled_for REAL, started_at REAL NOT NULL, finished_at REAL, status TEXT NOT NULL DEFAULT 'running',
    api_calls INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS job_runs_owner ON job_runs(owner, started_at);
CREATE TABLE IF NOT EXISTS automations (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, trigger TEXT NOT NULL, action TEXT NOT NULL,
    policy TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'active', created_at REAL NOT NULL, last_fired_at REAL,
    fire_count INTEGER NOT NULL DEFAULT 0,
    next_run_at REAL, cwd TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS suggestions (
    id TEXT PRIMARY KEY, dedup_key TEXT NOT NULL UNIQUE, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'catalog', spec TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL, resolved_at REAL);
"""

JSON_COLS = {
    "schedule",
    "retry",
    "trigger",
    "action",
    "policy",
    "spec",
    "caps",
    "budget",
    "spent",
    "allow",
    "deny",
    "request_params",
    "guards",
}
TABLES = {"loops", "jobs", "job_runs", "automations", "suggestions", "agent_jobs"}
_COLUMN = re.compile(r"[a-z_][a-z0-9_]*")


def _table(table: str) -> str:
    """``table`` when it is one of ours. An explicit raise, not an ``assert``: ``python -O`` strips asserts, and
    the name is interpolated into SQL."""
    if table not in TABLES:
        raise ValueError(f"unknown automation table: {table!r}")
    return table


def _columns(names: Any) -> list[str]:
    """Column names for an INSERT or UPDATE (they too are interpolated into SQL): plain lowercase identifiers."""
    cols = list(names)
    bad = [c for c in cols if not isinstance(c, str) or not _COLUMN.fullmatch(c)]
    if bad:
        raise ValueError(f"invalid column name: {bad[0]!r}")
    return cols


# Writable columns of agent_jobs (everything but the id); update_agent_job refuses any other name.
_AGENT_JOB_COLS = frozenset(
    {
        *("name", "session_id", "prompt", "interval", "mode", "forever", "caps", "budget", "spent", "state"),
        *(
            "cwd",
            "model",
            "permission_mode",
            "allow",
            "deny",
            "yolo_ok",
            "created_at",
            "last_tick_at",
            "next_run_at",
            "ticks",
        ),
        *("stop_reason", "last_result", "guard_hash", "guard_count", "error_streak"),
        *("request_key", "request_params", "description", "guards", "session_policy", "task"),
    }
)


def new_id() -> str:
    return uuid.uuid4().hex[:8]


class AutomationDB:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        ensure_private_dir(self.path.parent)  # $K3CODE_HOME: 0700 whatever the umask (issue #163)
        self._db = sqlstore.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        self._migrate()
        self._db.commit()

    def _migrate(self) -> None:
        """Additive column changes for databases made by an older version (CREATE TABLE IF NOT EXISTS skips them)."""
        cols = {r["name"] for r in self._db.execute("PRAGMA table_info(agent_jobs)")}
        if "deny" not in cols:
            self._db.execute("ALTER TABLE agent_jobs ADD COLUMN deny TEXT NOT NULL DEFAULT '[]'")
        if "yolo_ok" not in cols:
            self._db.execute("ALTER TABLE agent_jobs ADD COLUMN yolo_ok INTEGER NOT NULL DEFAULT 0")
        if "request_key" not in cols:
            self._db.execute("ALTER TABLE agent_jobs ADD COLUMN request_key TEXT NOT NULL DEFAULT ''")
            self._db.execute("ALTER TABLE agent_jobs ADD COLUMN request_params TEXT NOT NULL DEFAULT '{}'")
        # Guarded jobs (`k3code jobs import` of an engine spec): the spec's guards as JSON ('{}' = none), its one-line
        # description and the session policy (``continue`` = one session for every tick, as before; ``fresh``).
        if "guards" not in cols:
            self._db.execute("ALTER TABLE agent_jobs ADD COLUMN description TEXT NOT NULL DEFAULT ''")
            self._db.execute("ALTER TABLE agent_jobs ADD COLUMN guards TEXT NOT NULL DEFAULT '{}'")
            self._db.execute("ALTER TABLE agent_jobs ADD COLUMN session_policy TEXT NOT NULL DEFAULT 'continue'")
        if "task" not in cols:  # `k3code task`: the text as typed ('' = an ordinary job)
            self._db.execute("ALTER TABLE agent_jobs ADD COLUMN task TEXT NOT NULL DEFAULT ''")
        # Cron jobs: ``mode`` (always there, unused before) is the permission mode; ``session_id`` is the session every
        # fire continues, ``fresh`` a new session per fire as before (what the jobs stored before this keep).
        cols = {r["name"] for r in self._db.execute("PRAGMA table_info(jobs)")}
        if "yolo_ok" not in cols:
            self._db.execute("ALTER TABLE jobs ADD COLUMN yolo_ok INTEGER NOT NULL DEFAULT 0")
        if "session_id" not in cols:
            self._db.execute("ALTER TABLE jobs ADD COLUMN session_id TEXT")
        if "fresh" not in cols:
            self._db.execute("ALTER TABLE jobs ADD COLUMN fresh INTEGER NOT NULL DEFAULT 0")
            self._db.execute("UPDATE jobs SET fresh=1")
        # One live job per request key; jobs made without a key (empty) never collide.
        self._db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS agent_jobs_request_key ON agent_jobs(request_key) "
            "WHERE request_key != ''"
        )

    # ── generic helpers ──────────────────────────────────────────────

    @staticmethod
    def _enc(col: str, val: Any) -> Any:
        return json.dumps(val, ensure_ascii=False) if col in JSON_COLS and val is not None else val

    @staticmethod
    def _dec(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        out = dict(row)
        for k in JSON_COLS & out.keys():
            if isinstance(out[k], str):
                out[k] = json.loads(out[k])
        return out

    def insert(self, table: str, **fields: Any) -> int:
        _table(table)
        cols = _columns(fields)
        cur = self._db.execute(
            f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",  # noqa: S608
            [self._enc(c, fields[c]) for c in cols],
        )
        self._db.commit()
        return cur.lastrowid or 0

    def update(self, table: str, row_id: str | int, **fields: Any) -> None:
        _table(table)
        if not fields:
            return
        sets = ",".join(f"{c}=?" for c in _columns(fields))
        self._db.execute(
            f"UPDATE {table} SET {sets} WHERE id=?",  # noqa: S608
            [*(self._enc(c, v) for c, v in fields.items()), row_id],
        )
        self._db.commit()

    def get(self, table: str, row_id: str | int) -> dict[str, Any] | None:
        _table(table)
        return self._dec(self._db.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone())  # noqa: S608

    def find(self, table: str, prefix: str, *, name_col: str | None = None) -> dict[str, Any] | None:
        """Row by exact id, then (with ``name_col``) exact name, then a unique name ignoring case, then id prefix.

        Ids are random hex, so a name such as ``cafe`` can also be a prefix of another row's id: a ref that equals a
        name (ignoring case) never falls through to an id-prefix hit on a different row. The prefix match is
        case-insensitive and takes ``_`` and ``%`` literally. A name shared by several rows or an ambiguous prefix
        finds nothing. The id prefix must be unique.
        """
        row = self.get(table, prefix)
        if row is not None:
            return row
        if name_col:
            if name_col != "name":
                raise ValueError(f"invalid name column: {name_col!r}")
            named = self._db.execute(f"SELECT * FROM {table} WHERE {name_col}=?", (prefix,)).fetchall()  # noqa: S608
            if named:
                return self._dec(named[0]) if len(named) == 1 else None
            folded = [
                r
                for r in self._db.execute(f"SELECT * FROM {table}").fetchall()  # noqa: S608
                if str(r[name_col]).casefold() == prefix.casefold()
            ]
            if folded:
                return self._dec(folded[0]) if len(folded) == 1 else None
        like = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = self._db.execute(f"SELECT * FROM {table} WHERE id LIKE ? ESCAPE '\\'", (like,)).fetchall()  # noqa: S608
        return self._dec(rows[0]) if len(rows) == 1 else None

    def rows(
        self, table: str, where: str = "", args: tuple[Any, ...] = (), order: str = "rowid", limit: int = 0
    ) -> list[dict[str, Any]]:
        _table(table)
        sql = f"SELECT * FROM {table}" + (f" WHERE {where}" if where else "") + f" ORDER BY {order}"  # noqa: S608
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [self._dec(r) for r in self._db.execute(sql, args).fetchall()]  # type: ignore[misc]

    def delete(self, table: str, row_id: str | int) -> bool:
        _table(table)
        cur = self._db.execute(f"DELETE FROM {table} WHERE id=?", (row_id,))  # noqa: S608
        self._db.commit()
        return cur.rowcount > 0

    def prune_runs(self, now: float, *, max_age_days: float = 30.0, keep_per_owner: int = 200) -> list[str]:
        """Drop run history that nothing can use any more; returns the session ids of the deleted runs.

        job_runs grew without bound (a `* * * * *` job writes 1440 rows a day) and a removed job or loop left its runs
        behind. Kept: every run of the last ``max_age_days`` days and at least the newest ``keep_per_owner`` of each
        owner. Runs whose owner (loop, job, automation) no longer exists go regardless of age.
        """
        owner_tables = ("loops", "jobs", "automations", "agent_jobs")
        owners = {r[0] for t in owner_tables for r in self._db.execute(f"SELECT id FROM {t}")}  # noqa: S608
        cutoff = now - max_age_days * 86400
        doomed: list[tuple[int, str]] = []
        seen: dict[str, int] = {}
        for rid, owner, started, sid in self._db.execute(
            "SELECT id, owner, started_at, session_id FROM job_runs ORDER BY id DESC"
        ):
            seen[owner] = seen.get(owner, 0) + 1
            orphan = owner not in owners
            if orphan or (started < cutoff and seen[owner] > keep_per_owner):
                doomed.append((rid, sid))
        if doomed:
            self._db.executemany("DELETE FROM job_runs WHERE id=?", [(rid,) for rid, _ in doomed])
            self._db.commit()
        return [sid for _, sid in doomed if sid]

    # ── agent jobs (background /jobs; not the cron ``jobs`` table of JobScheduler) ──

    def create_agent_job(self, **fields: Any) -> dict[str, Any]:
        """Insert an agent job and return the stored row. ``id`` defaults to a fresh one, ``created_at`` to now.

        Unset JSON columns take their schema default (``{}`` / ``[]``). A name already in use raises ValueError.
        """
        fields.setdefault("id", new_id())
        fields.setdefault("created_at", time.time())
        fields.setdefault("name", fields["id"])
        unknown = sorted(set(fields) - _AGENT_JOB_COLS - {"id"})
        if unknown:
            raise ValueError(f"unknown agent job field(s): {', '.join(unknown)}")
        try:
            self.insert("agent_jobs", **fields)
        except sqlite3.IntegrityError as exc:
            raise ValueError(self._agent_job_conflict(fields, exc)) from exc
        return self.get_agent_job(fields["id"])  # type: ignore[return-value]

    def get_agent_job(self, job_id: str) -> dict[str, Any] | None:
        return self.get("agent_jobs", job_id)

    def list_agent_jobs(self, state: str | None = None) -> list[dict[str, Any]]:
        return self.rows("agent_jobs", "state=?", (state,)) if state else self.rows("agent_jobs")

    def update_agent_job(self, job_id: str, **fields: Any) -> None:
        unknown = sorted(set(fields) - _AGENT_JOB_COLS)
        if unknown:
            raise ValueError(f"unknown agent job field(s): {', '.join(unknown)}")
        try:
            self.update("agent_jobs", job_id, **fields)
        except sqlite3.IntegrityError as exc:
            raise ValueError(self._agent_job_conflict(fields, exc)) from exc

    def find_agent_job_by_request(self, request_key: str) -> dict[str, Any] | None:
        """The job created with ``request_key`` (``None`` for an empty key or none yet)."""
        found = self.rows("agent_jobs", "request_key=?", (request_key,)) if request_key else []
        return found[0] if found else None

    def delete_agent_job(self, job_id: str) -> bool:
        return self.delete("agent_jobs", job_id)

    def resolve_agent_job_ref(self, ref: str) -> dict[str, Any]:
        """Job by exact id, then exact name, then a unique prefix of an id or a name.

        An exact id never loses to a name that merely equals another job's id prefix. Several prefix matches raise
        ValueError naming each candidate; no match raises KeyError.
        """
        if ref:
            if (row := self.get_agent_job(ref)) is not None:
                return row
            named = self.rows("agent_jobs", "name=?", (ref,))
            if named:
                return named[0]
            hits = [j for j in self.rows("agent_jobs") if j["id"].startswith(ref) or j["name"].startswith(ref)]
            if len(hits) == 1:
                return hits[0]
            if hits:
                listing = ", ".join(f"{j['id']} ({j['name']})" for j in hits)
                raise ValueError(f"job ref {ref!r} is ambiguous: {listing}")
        raise KeyError(ref)

    @staticmethod
    def _agent_job_conflict(fields: dict[str, Any], exc: sqlite3.IntegrityError) -> str:
        if "agent_jobs.name" in str(exc):
            return f"job name {fields.get('name')!r} is already in use"
        if "agent_jobs.request_key" in str(exc):
            return f"request key {fields.get('request_key')!r} is already in use"
        return f"agent job rejected: {exc}"

    def interrupt_stale_runs(self, now: float) -> int:
        """Runs still marked 'running' when the daemon starts belong to a process that is gone."""
        cur = self._db.execute(
            "UPDATE job_runs SET status='interrupted', finished_at=? WHERE status='running' AND finished_at IS NULL",
            (now,),
        )
        self._db.commit()
        return cur.rowcount

    def runs(self, owner: str, limit: int = 5) -> list[dict[str, Any]]:
        return self.rows("job_runs", "owner=?", (owner,), order="id DESC", limit=limit)

    def close(self) -> None:
        self._db.close()
