"""General decision log: ``$K3CODE_HOME/learning/decisions.db`` (SQLite), migrating ``decisions.jsonl``."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

from k3code import sqlstore
from k3code.paths import ensure_private_dir
from k3code.redact import scrub_text

KINDS = (
    "approval",
    "model_switch",
    "proposal",
    "plan",
    "interrupt",
    "undo",
    "scope",
    "config",
    "auto_apply",
    "tool_error",  # subject = normalised error signature, choice = error class, detail.tool (see k3code.toolerrors)
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    session TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    project TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    choice TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS decisions_kind ON decisions(kind, project);
CREATE INDEX IF NOT EXISTS decisions_kind_project_subject_ts ON decisions(kind, project, subject, ts);
"""

#: Columns of ``turn_outcomes`` after its key ``turn`` (the turn id the usage rows and replay records carry). They are
#: created with the table and, on a table an older version made without some of them, added one by one
#: (``_migrate_turn_outcomes``): the schema can grow on an existing database without a rebuild.
#:
#: ``status``: how the turn ended (``done``, ``error``, ``outage``, ``needs_input``, ``interrupted``, ``halted``).
#: ``interrupted``: the user stopped it (/stop, Esc); a daemon stop is not the user's verdict. ``undone``: /undo or
#: /retry removed it before the session's next turn. ``test``: the last test/check command of the turn
#: (``passed``, ``failed``, ``unknown`` when a pipe or ``||`` masks its exit status, NULL when none ran). ``gate``:
#: the goal's ``--check`` run after the turn (``passed``/``failed``/NULL). ``judge``: the goal judge's verdict, ""
#: when none ran. ``denials``: approval prompts answered "deny". ``msg_start``/``msg_end``: the turn's slice of the
#: stored conversation, so an /undo is matched to the turn whose messages it removes. ``settled``: when the outcome
#: stopped waiting for an /undo (NULL = pending; see ``OUTCOME_SETTLE_S``).
_TURN_COLUMNS: tuple[tuple[str, str], ...] = (
    ("ts", "REAL NOT NULL DEFAULT 0"),
    ("session", "TEXT NOT NULL DEFAULT ''"),
    ("kind", "TEXT NOT NULL DEFAULT ''"),
    ("tier", "TEXT NOT NULL DEFAULT ''"),
    ("status", "TEXT NOT NULL DEFAULT ''"),
    ("interrupted", "INTEGER NOT NULL DEFAULT 0"),
    ("undone", "INTEGER NOT NULL DEFAULT 0"),
    ("test", "TEXT"),
    ("gate", "TEXT"),
    ("judge", "TEXT NOT NULL DEFAULT ''"),
    ("denials", "INTEGER NOT NULL DEFAULT 0"),
    ("msg_start", "INTEGER NOT NULL DEFAULT 0"),
    ("msg_end", "INTEGER NOT NULL DEFAULT 0"),
    ("settled", "REAL"),
    ("actor", "TEXT NOT NULL DEFAULT 'user'"),
)
_TURN_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS turn_outcomes (turn TEXT PRIMARY KEY, "
    + ", ".join(f"{name} {decl}" for name, decl in _TURN_COLUMNS)
    + ")"
)

#: A turn's outcome waits this long for an /undo or /retry before it counts as kept anyway. The session's next turn
#: (an /undo then removes that one first) or its end settles it sooner; this covers a session left open, and a daemon
#: that stopped before either happened.
OUTCOME_SETTLE_S = 3600.0
#: Statuses that say nothing about the work: no provider answered, the daemon was paused, or the attempt was thrown
#: away and run again (``discarded``: the conversation overflowed the context window and was compacted). Such a turn is
#: never scored, whatever else happened to it.
UNSCORED_STATUSES = ("outage", "halted", "discarded")


def turn_passed(row: dict[str, Any]) -> bool | None:
    """Whether one turn succeeded, from its recorded signals; None when it says nothing either way.

    Succeeded: it finished (``done``), was not undone and not stopped by the user, its last test/check did not fail
    (the goal's ``--check`` run after the turn counts as the last one), and the goal judge did not call it blocked.
    A turn that merely finished used to count as a success, even one the user undid right away. A turn interrupted
    without the user asking (the daemon stopped) is not scored, like an outage. Pending is not decided here: see
    :meth:`DecisionLog.turn_outcomes`.
    """
    status = str(row.get("status") or "")
    if status in UNSCORED_STATUSES:
        return None
    if row.get("interrupted"):
        return False
    if status == "interrupted":  # cancelled, but not by the user's stop: a daemon restart, a deleted session
        return None
    if row.get("undone") or status != "done":
        return False
    if (row.get("gate") or row.get("test")) == "failed":
        return False
    return row.get("judge") != "blocked"


def scrub(text: str) -> str:
    """Strip anything that looks like a credential before it reaches the log: k3code.redact.scrub_text.

    Kept as a name for older imports; its own regex missed URL userinfo, ``--password x``, PEM blocks,
    ``github_pat_``, ``xoxb-`` and JWTs, and its output reached USER.md, project notes, mem0 and skill drafts.
    """
    return scrub_text(text)


def _scrub_obj(o: Any) -> Any:
    if isinstance(o, str):
        return scrub_text(o)
    if isinstance(o, dict):
        return {k: _scrub_obj(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_scrub_obj(v) for v in o]
    return o


def project_id(cwd: str | Path) -> str:
    """Stable id for a project: the git remote URL when there is one, else a hash of the path."""
    p = Path(cwd)
    from k3code.permissions.containment import is_job_clone

    if is_job_clone(p):  # a guarded job's clone: the repository there is the job's own writing, git is not asked
        return "path:" + hashlib.sha1(str(p.resolve()).encode()).hexdigest()[:12]
    try:
        out = subprocess.run(
            ["git", "-C", str(p), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        url = out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        url = ""
    if url:
        url = re.sub(r"^[a-z+]+://([^@/]+@)?", "", url)  # drop scheme + userinfo (may hold a token)
        return "git:" + url.removesuffix(".git")
    return "path:" + hashlib.sha1(str(p.resolve()).encode()).hexdigest()[:12]


#: Decisions older than this are deleted by :meth:`DecisionLog.prune` (``retention.decisions_days``).
MAX_AGE_DAYS = 365

#: Most working directories whose project id is kept in memory (one ``git config`` call each to look up again).
PID_CACHE_MAX = 512


class ToolErrorSightings(NamedTuple):
    """What :meth:`DecisionLog.tool_error_sightings` found for one failure signature."""

    count: int  #: sightings in the window, at most the ``cap`` asked for
    choice: str  #: the error class of the newest one, "" when there is none
    followup: str  #: the working retry noted on the newest sighting that has one, "" when none has


class DecisionLog:
    def __init__(self, home: Path, clock: Callable[[], float] = time.time) -> None:
        self.home = Path(home)
        self.path = self.home / "learning" / "decisions.db"
        ensure_private_dir(self.path.parent)
        self.clock = clock
        self._db = sqlstore.connect(self.path)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        self._migrate_actor()
        self._migrate_turn_outcomes()
        self._db.commit()
        self._pid_cache: dict[str, str] = {}
        self.migrate_jsonl()

    def _migrate_actor(self) -> None:
        """``actor`` as a column (it lived only in the detail JSON, so every query loaded every row and filtered in
        Python, once per turn end), indexed with kind and time."""
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(decisions)")}
        if "actor" not in cols:
            self._db.execute("ALTER TABLE decisions ADD COLUMN actor TEXT NOT NULL DEFAULT 'user'")
            self._db.execute(
                "UPDATE decisions SET actor = COALESCE(json_extract(detail, '$.actor'), 'user')"
                " WHERE json_valid(detail)"
            )
        self._db.execute("CREATE INDEX IF NOT EXISTS decisions_kind_actor_ts ON decisions(kind, actor, ts)")

    def _migrate_turn_outcomes(self) -> None:
        """The per-turn outcome table (issue #140): created when missing, and any column a table made by an older
        version lacks is added (each has a default, so existing rows stay valid)."""
        self._db.execute(_TURN_SCHEMA)
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(turn_outcomes)")}
        for name, decl in _TURN_COLUMNS:
            if name not in cols:
                self._db.execute(f"ALTER TABLE turn_outcomes ADD COLUMN {name} {decl}")
        self._db.execute("CREATE INDEX IF NOT EXISTS turn_outcomes_session_ts ON turn_outcomes(session, ts)")
        self._db.execute("CREATE INDEX IF NOT EXISTS turn_outcomes_ts ON turn_outcomes(ts)")

    def prune(self, max_age_days: float = MAX_AGE_DAYS) -> int:
        """Delete decisions and turn outcomes older than ``max_age_days`` (the daemon calls it at start); returns
        rows deleted.

        #523: ``_pid_cache`` is pruned with it — a cwd whose rows are all gone no longer needs its project id
        cached, and a 24/7 gateway that touches many cwds would otherwise grow the cache forever."""
        cutoff = self.clock() - max_age_days * 86400
        with self._db:
            cur = self._db.execute("DELETE FROM decisions WHERE ts < ?", (cutoff,))
            outcomes = self._db.execute("DELETE FROM turn_outcomes WHERE ts < ?", (cutoff,))
        if self._pid_cache:
            live = {r[0] for r in self._db.execute("SELECT DISTINCT cwd FROM decisions WHERE cwd != ''")}
            for cwd in [c for c in self._pid_cache if c not in live]:
                del self._pid_cache[cwd]
        return cur.rowcount + outcomes.rowcount

    def delete_project(self, cwd: str | Path) -> int:
        """Delete the rows of the project ``cwd`` is in (``/learned purge``); returns how many.

        #523: the deleted cwds leave ``_pid_cache`` too (a purge of the current project must not keep its id).

        A row is filed under ``project_id`` of the directory it was recorded in: the git remote when there is one,
        else a hash of that directory. So the project's rows are those filed under its id plus those recorded
        anywhere in the same repository (``identity_root``): without a remote, a subdirectory or a fan-out worktree
        has an id of its own. A repository nested inside this one is a project of its own and keeps its rows, and so
        do the rows that name no directory (the optimizer's, which belong to no project).

        The per-turn outcome rows of the sessions those decision rows belong to go with them (``turn_outcomes`` has
        no project column, so they are found through ``session``). A session of this project that recorded no
        decision row keeps its turn rows until ``/learned purge --all`` or the age prune.
        """
        from k3code.memory import identity_root

        here = identity_root(cwd)
        recorded = [str(r[0]) for r in self._db.execute("SELECT DISTINCT cwd FROM decisions WHERE cwd != ''")]
        cwds = [c for c in recorded if identity_root(c) == here]  # resolved: a symlinked path is the same project
        n = 0
        with self._db:
            n += self._db.execute(
                "DELETE FROM turn_outcomes WHERE session != '' AND session IN"
                " (SELECT session FROM decisions WHERE project = ?)",
                (project_id(cwd),),
            ).rowcount
            for c in cwds:
                n += self._db.execute(
                    "DELETE FROM turn_outcomes WHERE session != '' AND session IN"
                    " (SELECT session FROM decisions WHERE cwd = ?)",
                    (c,),
                ).rowcount
            n += self._db.execute("DELETE FROM decisions WHERE project = ?", (project_id(cwd),)).rowcount
            for c in cwds:
                n += self._db.execute("DELETE FROM decisions WHERE cwd = ?", (c,)).rowcount
        for c in cwds:  # #523: the purged cwds leave the cache too
            self._pid_cache.pop(c, None)
        return n

    def delete_all(self) -> int:
        """Delete every row of every project (``/learned purge --all``), decisions and per-turn outcomes alike;
        returns how many. The ``decisions.jsonl`` an old version left behind (``.migrated``, read by nothing) holds
        decisions too and goes with them. The ``decisions`` id sequence is kept on purpose: the hub holds row ids in
        memory and updates them later, and a reset could make a stale id match a new row."""
        (self.home / "decisions.jsonl.migrated").unlink(missing_ok=True)
        self._pid_cache.clear()
        with self._db:
            n = self._db.execute("DELETE FROM decisions").rowcount
            return n + self._db.execute("DELETE FROM turn_outcomes").rowcount

    def close(self) -> None:
        self._db.close()

    def _project(self, cwd: str) -> str:
        if not cwd:
            return ""
        if cwd not in self._pid_cache:
            if len(self._pid_cache) >= PID_CACHE_MAX:
                del self._pid_cache[next(iter(self._pid_cache))]
            self._pid_cache[cwd] = project_id(cwd)
        return self._pid_cache[cwd]

    def record(
        self,
        kind: str,
        *,
        session: str = "",
        cwd: str = "",
        subject: str = "",
        choice: str = "",
        detail: dict[str, Any] | None = None,
        ts: float | None = None,
        project: str | None = None,
        actor: str = "user",
    ) -> int:
        """``actor``: ``user`` (a human decided) or ``auto`` (unattended pre-approval); miners read only users."""
        if kind not in KINDS:
            raise ValueError(f"unknown decision kind: {kind}")
        clean = _scrub_obj({**(detail or {}), "actor": actor})
        cur = self._db.execute(
            "INSERT INTO decisions (ts, kind, session, cwd, project, subject, choice, detail, actor)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                self.clock() if ts is None else ts,
                kind,
                session,
                cwd,
                project if project is not None else self._project(cwd),
                scrub_text(subject),
                choice,
                json.dumps(clean, ensure_ascii=False),
                actor,
            ),
        )
        self._db.commit()
        return int(cur.lastrowid or 0)

    def project_for(self, cwd: str) -> str:
        """The project id ``record`` files a row under for ``cwd``."""
        return self._project(cwd)

    def update_detail(self, row_id: int, **kv: Any) -> None:
        """Merge ``kv`` (scrubbed) into one row's detail, e.g. what worked after a recorded tool error."""
        row = self._db.execute("SELECT detail FROM decisions WHERE id=?", (row_id,)).fetchone()
        if row is None:
            return
        detail = {**json.loads(row["detail"] or "{}"), **_scrub_obj(kv)}
        self._db.execute("UPDATE decisions SET detail=? WHERE id=?", (json.dumps(detail, ensure_ascii=False), row_id))
        self._db.commit()

    def query(
        self,
        kind: str | None = None,
        *,
        project: str | None = None,
        since: float | None = None,
        limit: int | None = None,
        actor: str | None = "user",
    ) -> list[dict[str, Any]]:
        """Rows are filtered to ``actor`` (default ``user``; ``None`` = every actor)."""
        sql, args = "SELECT * FROM decisions WHERE 1=1", []
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        if project:
            sql += " AND project=?"
            args.append(project)
        if since is not None:
            sql += " AND ts>=?"
            args.append(since)
        if actor is not None:
            sql += " AND actor=?"
            args.append(actor)
        sql += " ORDER BY ts, id"
        if limit:
            sql += f" LIMIT {int(limit)}"
        rows = []
        for r in self._db.execute(sql, args):
            d = dict(r)
            d["detail"] = json.loads(d["detail"] or "{}")
            rows.append(d)
        return rows

    def tool_error_sightings(self, project: str, tool: str, subject: str, since: float, cap: int) -> ToolErrorSightings:
        """The ``tool_error`` rows of ``project`` since ``since`` with this ``tool`` and ``subject`` (any actor),
        without loading the other rows of the window: three queries through the
        ``decisions_kind_project_subject_ts`` index. ``count`` stops at ``cap``, so it does not grow with the number
        of sightings either; only the search for a ``followup`` runs back through them, inside SQLite, until it finds
        one."""
        where = (
            "FROM decisions WHERE kind='tool_error' AND project=? AND subject=? AND ts>=?"
            " AND json_extract(detail, '$.tool')=?"
        )
        args = (project, subject, since, tool)
        count = int(self._db.execute(f"SELECT COUNT(*) FROM (SELECT 1 {where} LIMIT ?)", (*args, cap)).fetchone()[0])
        if not count:
            return ToolErrorSightings(0, "", "")
        newest = "ORDER BY ts DESC, id DESC LIMIT 1"
        choice = self._db.execute(f"SELECT choice {where} {newest}", args).fetchone()
        followup = self._db.execute(
            f"SELECT json_extract(detail, '$.followup') {where} AND json_extract(detail, '$.followup') != '' {newest}",
            args,
        ).fetchone()
        return ToolErrorSightings(count, str(choice[0]), str(followup[0]) if followup else "")

    # ── turn outcomes (issue #140) ──

    def record_turn(self, turn: str, **fields: Any) -> None:
        """Insert or update the outcome row of ``turn``; ``fields`` are ``_TURN_COLUMNS`` names. Unknown names are
        refused (they would reach the SQL)."""
        known = {name for name, _ in _TURN_COLUMNS}
        if bad := set(fields) - known:
            raise ValueError(f"unknown turn outcome field(s): {', '.join(sorted(bad))}")
        cols = list(fields)
        values = [int(v) if isinstance(v, bool) else v for v in fields.values()]
        update = ", ".join(f"{c}=excluded.{c}" for c in cols) or "turn=excluded.turn"
        self._db.execute(
            f"INSERT INTO turn_outcomes (turn{''.join(', ' + c for c in cols)}) VALUES (?{', ?' * len(cols)})"
            f" ON CONFLICT(turn) DO UPDATE SET {update}",
            (turn, *values),
        )
        self._db.commit()

    def update_turn(self, turn: str, **fields: Any) -> None:
        """Set fields of an existing outcome row; a turn with no row is left alone (never a half row)."""
        known = {name for name, _ in _TURN_COLUMNS}
        if bad := set(fields) - known:
            raise ValueError(f"unknown turn outcome field(s): {', '.join(sorted(bad))}")
        if not fields:
            return
        values = [int(v) if isinstance(v, bool) else v for v in fields.values()]
        self._db.execute(
            f"UPDATE turn_outcomes SET {', '.join(f'{c}=?' for c in fields)} WHERE turn=?", (*values, turn)
        )
        self._db.commit()

    def settle_turns(self, session: str) -> int:
        """The session's pending outcomes stop waiting for an /undo (its next user turn began, or it ended)."""
        cur = self._db.execute(
            "UPDATE turn_outcomes SET settled=? WHERE session=? AND settled IS NULL", (self.clock(), session)
        )
        self._db.commit()
        return cur.rowcount

    def mark_undone(self, session: str, index: int) -> list[str]:
        """An /undo or /retry removed the session's stored messages from ``index`` on: mark every pending turn whose
        messages that cut removes as undone. Returns their turn ids, newest first; empty when the cut hit no pending
        turn (an earlier turn the user had already moved on from, or one recorded before outcomes were).

        An auto-continued (or /goal) run is one turn row per continuation, and /undo drops the whole run back to the
        prompt the user sent (``_session_undo``): the rows from the turn the cut reaches into on are all removed. Only
        that first one used to be marked, so the optimizer still scored the run's continuations as passed. The walk
        stops at the turn the cut reaches into (an older row's slice can be from before a compaction renumbered the
        messages), and marks nothing when it finds none: the cut then reached into a turn already kept."""
        rows = self._db.execute(
            "SELECT turn, msg_start, msg_end FROM turn_outcomes WHERE session=? AND settled IS NULL AND ts>=?"
            " ORDER BY ts DESC, rowid DESC",
            (session, self.clock() - OUTCOME_SETTLE_S),
        ).fetchall()
        after: list[str] = []  # newer turns wholly past the cut: a run's continuations
        for row in rows:
            start, end = int(row["msg_start"]), int(row["msg_end"])
            if start <= index < end:
                undone = [*after, str(row["turn"])]
                self._db.executemany(
                    "UPDATE turn_outcomes SET undone=1, settled=? WHERE turn=?", [(self.clock(), t) for t in undone]
                )
                self._db.commit()
                return undone
            if start >= index:
                after.append(str(row["turn"]))
        return []

    def turn_outcomes(
        self, *, since: float = 0.0, until: float | None = None, actor: str | None = None
    ) -> list[dict[str, Any]]:
        """Outcome rows in [since, until), oldest first, each with ``pending`` (still waiting for an /undo: not
        settled and younger than ``OUTCOME_SETTLE_S``) and ``passed`` (:func:`turn_passed`; None while pending)."""
        sql, args = "SELECT * FROM turn_outcomes WHERE ts>=?", [since]
        if until is not None:
            sql += " AND ts<?"
            args.append(until)
        if actor is not None:
            sql += " AND actor=?"
            args.append(actor)
        horizon = self.clock() - OUTCOME_SETTLE_S
        out = []
        for r in self._db.execute(sql + " ORDER BY ts, rowid", args):
            row = dict(r)
            row["pending"] = row["settled"] is None and float(row["ts"]) > horizon
            row["passed"] = None if row["pending"] else turn_passed(row)
            out.append(row)
        return out

    def count(self, kind: str | None = None) -> int:
        if kind:
            return int(self._db.execute("SELECT COUNT(*) FROM decisions WHERE kind=?", (kind,)).fetchone()[0])
        return int(self._db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0])

    def migrate_jsonl(self) -> int:
        """Import ``decisions.jsonl`` once (renamed to ``.migrated`` afterwards). Returns rows imported."""
        src = self.home / "decisions.jsonl"
        if not src.is_file():
            return 0
        n = 0
        for line in src.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            kind = "plan" if row.get("tool") == "exit_plan" else "approval"
            self.record(
                kind,
                session=row.get("session", ""),
                cwd=row.get("cwd", ""),
                subject=row.get("pattern", ""),
                choice=row.get("choice", ""),
                detail={"tool": row.get("tool", ""), "migrated": True},
                ts=float(row.get("ts") or 0),
            )
            n += 1
        src.rename(src.with_suffix(".jsonl.migrated"))
        return n
