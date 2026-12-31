"""SQLite-backed session persistence.

One row per session at ``$K3CODE_HOME/sessions.db`` (table ``sessions``):
``session_id`` primary key, title, model, provider, cwd, message list
(JSON array of ``{role, content, tool_calls?, tool_call_id?, name?}``),
usage JSON, timestamps. Live sessions (AgentLoop state, asyncio tasks) are
kept in memory by the server; this store only persists what resume needs.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from k3code import sqlstore
from k3code.paths import ensure_private_dir
from k3code.providers.types import is_harness_text

logger = logging.getLogger(__name__)

#: The daemon start sweep deletes empty, unnamed stored sessions untouched this long (see SessionStore.sweep_empty).
EMPTY_SESSION_MAX_AGE_S = 30 * 24 * 3600.0
#: The sweep forgets its tombstone of a deleted row after this long (a later save no longer restores it).
SWEPT_TOMBSTONE_MAX_AGE_S = 90 * 24 * 3600.0
SWEEP_BATCH = 200
#: ACP sessions (k3code.acp_store) belong to the client that made them: no listing of the user's sessions, no
#: "continue the last one" and no goal of the daemon takes them, or two processes would write one conversation
_NOT_ACP = "session_id NOT GLOB 'acp-*'"
ACP_MAX_AGE_S = 30 * 24 * 3600.0


@dataclass
class StoredSession:
    session_id: str
    title: str = ""
    model: str = ""
    provider: str = ""
    cwd: str = ""
    messages: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    updated_at: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)  # per-session extras: add_dirs, mode


@dataclass
class SessionSummary:
    """A session without its transcript: what a listing shows, read from columns, never by parsing ``messages``."""

    session_id: str
    title: str = ""
    model: str = ""
    provider: str = ""
    cwd: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    message_count: int = 0
    preview: str = ""
    archived_at: float | None = None


PREVIEW_CHARS = 120


def dump_messages(messages: list[dict[str, Any]]) -> str:
    """``json.dumps(messages, ensure_ascii=False)``, one message per encoder call. The C encoder keeps the GIL for a
    whole call, so a transcript encoded in one piece freezes every other thread; in pieces they run in between."""
    return "[" + ", ".join(json.dumps(m, ensure_ascii=False) for m in messages) + "]"


def summarize_messages(messages: list[dict[str, Any]]) -> tuple[int, str]:
    """``(message count, preview)``: the preview is the first non-empty user message, cut to ``PREVIEW_CHARS``."""
    for m in messages:
        if m.get("role") == "user" and m.get("content") and not is_harness_text(m):
            return len(messages), str(m["content"])[:PREVIEW_CHARS]
    return len(messages), ""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    messages TEXT NOT NULL DEFAULT '[]',
    usage TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
)
"""

#: A session someone worked in: at least one message, no automation origin. The ``sessions_worked_in`` index's WHERE
#: and the queries it serves share this text verbatim, or the planner cannot use the partial index.
_WORKED_IN = "messages NOT IN ('', '[]') AND COALESCE(json_extract(meta, '$.origin'), '') != 'automation'"


#: a row's meta without the defaults every session is given at its start
_OWN_META = "CASE WHEN meta IN ('', '{}') THEN meta ELSE json_remove(meta, '$.defaults') END"


class SessionStore:
    """Tiny sqlite session store. One connection, used from the event loop thread."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._executor: ThreadPoolExecutor | None = None
        self._writer: SessionStore | None = None
        self._saves: dict[str, int] = {}  # per session: how many synchronous save() calls this connection made
        ensure_private_dir(self.path.parent)  # $K3CODE_HOME: 0700 whatever the umask (issue #163)
        self._db = sqlstore.connect(self.path)
        self._db.execute(_SCHEMA)
        with contextlib.suppress(sqlite3.OperationalError):  # column already exists
            self._db.execute("ALTER TABLE sessions ADD COLUMN meta TEXT NOT NULL DEFAULT '{}'")
        # -1 = not computed yet (a row written before these columns existed): the first listing fills it in
        with contextlib.suppress(sqlite3.OperationalError):
            self._db.execute("ALTER TABLE sessions ADD COLUMN message_count INTEGER NOT NULL DEFAULT -1")
        with contextlib.suppress(sqlite3.OperationalError):
            self._db.execute("ALTER TABLE sessions ADD COLUMN preview TEXT NOT NULL DEFAULT ''")
        # Columns, not meta keys: save() writes meta whole, so a flag kept there would be lost to a stale snapshot.
        # Only set_archived/decline_archive write them (never save or checkpoint), and neither touches updated_at:
        # that is the idle clock the archive suggestions read.
        with contextlib.suppress(sqlite3.OperationalError):
            self._db.execute("ALTER TABLE sessions ADD COLUMN archived_at REAL")
        with contextlib.suppress(sqlite3.OperationalError):
            self._db.execute("ALTER TABLE sessions ADD COLUMN archive_declined_at REAL")
        self._db.execute("CREATE INDEX IF NOT EXISTS sessions_updated_at ON sessions (updated_at)")
        # Matches worked_in()'s WHERE clause verbatim so the planner can use it instead of walking every
        # automation-origin row (the agent view's session loader was stalling on this: a fleet of background
        # jobs means automation rows now vastly outnumber human ones in the recent window).
        self._db.execute(f"CREATE INDEX IF NOT EXISTS sessions_worked_in ON sessions (updated_at) WHERE {_WORKED_IN}")
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS sessions_archived ON sessions (updated_at) WHERE archived_at IS NOT NULL"
        )
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS swept_sessions (session_id TEXT PRIMARY KEY, swept_at REAL NOT NULL)"
        )
        self._db.commit()

    def create(self, *, title: str = "", model: str = "", provider: str = "", cwd: str = "") -> StoredSession:
        now = time.time()
        sess = StoredSession(
            session_id=uuid.uuid4().hex[:16],
            title=title,
            model=model,
            provider=provider,
            cwd=cwd,
            created_at=now,
            updated_at=now,
        )
        self._db.execute(
            "INSERT INTO sessions"
            " (session_id, title, model, provider, cwd, messages, usage, created_at, updated_at, message_count)"
            " VALUES (?,?,?,?,?,?,?,?,?,0)",
            (sess.session_id, sess.title, sess.model, sess.provider, sess.cwd, "[]", "{}", now, now),
        )
        self._db.commit()
        return sess

    def insert(self, sess: StoredSession) -> StoredSession:
        """Insert a fully-formed session (import/fork); the caller guarantees the id is free."""
        now = time.time()
        sess.created_at = sess.created_at or now
        sess.updated_at = now
        self._insert_row(sess)
        self._db.commit()
        return sess

    def _insert_row(self, sess: StoredSession) -> None:
        """The full-row INSERT shared by :meth:`insert` and a save that restores a swept row; no commit."""
        count, preview = summarize_messages(sess.messages)
        self._db.execute(
            "INSERT INTO sessions"
            " (session_id, title, model, provider, cwd, messages, usage, created_at, updated_at, meta,"
            " message_count, preview)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                sess.session_id,
                sess.title,
                sess.model,
                sess.provider,
                sess.cwd,
                dump_messages(sess.messages),
                json.dumps(sess.usage, ensure_ascii=False),
                sess.created_at,
                sess.updated_at,
                json.dumps(sess.meta, ensure_ascii=False),
                count,
                preview,
            ),
        )

    @staticmethod
    def new_id() -> str:
        return uuid.uuid4().hex[:16]

    def get(self, session_id: str) -> StoredSession | None:
        row = self._db.execute(
            "SELECT session_id, title, model, provider, cwd, messages, usage, created_at, updated_at, meta"
            " FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        return StoredSession(
            session_id=row[0],
            title=row[1] or "",
            model=row[2] or "",
            provider=row[3] or "",
            cwd=row[4] or "",
            messages=json.loads(row[5] or "[]"),
            usage=json.loads(row[6] or "{}"),
            created_at=row[7],
            updated_at=row[8],
            meta=json.loads(row[9] or "{}"),
        )

    def with_goal_status(self, *statuses: str) -> list[StoredSession]:
        """Full sessions whose goal is in one of ``statuses`` (boot resume and the watchdog read only these)."""
        if not statuses:
            return []
        marks = ",".join("?" * len(statuses))
        ids = self._db.execute(
            f"SELECT session_id FROM sessions WHERE {_NOT_ACP} AND json_extract(meta, '$.goal.status') IN ({marks})",  # noqa: S608
            statuses,
        ).fetchall()
        return [s for s in (self.get(row[0]) for row in ids) if s is not None]

    def paused_tasks(self) -> list[StoredSession]:
        """Full k3task sessions the user paused (``GatewayServer.pause_task``)."""
        ids = self._db.execute("SELECT session_id FROM sessions WHERE json_extract(meta, '$.task_paused')").fetchall()
        return [s for s in (self.get(row[0]) for row in ids) if s is not None]

    _SUMMARY_COLUMNS = (
        "session_id, title, model, provider, cwd, created_at, updated_at, message_count, preview, archived_at"
    )

    @staticmethod
    def _list_where(include_automation: bool, archived: bool | None) -> str:
        terms = [] if include_automation else [_NOT_ACP, "COALESCE(json_extract(meta, '$.origin'), '') != 'automation'"]
        if archived is not None:
            terms.append("archived_at IS NOT NULL" if archived else "archived_at IS NULL")
        return " WHERE " + " AND ".join(terms) if terms else ""

    def count(self, *, include_automation: bool = True, archived: bool | None = False) -> int:
        """How many sessions :meth:`list` with the same filters walks through."""
        where = self._list_where(include_automation, archived)
        return self._db.execute(f"SELECT COUNT(*) FROM sessions{where}").fetchone()[0]  # noqa: S608

    def list(
        self, *, limit: int = 50, include_automation: bool = True, offset: int = 0, archived: bool | None = False
    ) -> list[SessionSummary]:
        """The newest sessions as summaries. Reads columns only: a transcript can be huge and is never parsed.

        ``archived``: False (default) leaves archived sessions out, True lists only them, None both."""
        where = self._list_where(include_automation, archived)
        rows = self._db.execute(
            f"SELECT {self._SUMMARY_COLUMNS} FROM sessions{where}"  # noqa: S608
            " ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            (max(1, limit), max(0, offset)),
        ).fetchall()
        return [self._summary(row) for row in rows]

    def summaries(self, ids: list[str]) -> list[SessionSummary]:
        """Summaries of ``ids`` in that order; an id with no row is skipped.

        One batched ``IN (...)`` query instead of one round trip per id: with the agent view asking for
        up to 50 summaries on every open, N sequential round trips on the event-loop thread was the
        dominant cost of a slow-feeling session loader.
        """
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = self._db.execute(
            f"SELECT {self._SUMMARY_COLUMNS} FROM sessions WHERE session_id IN ({marks})",  # noqa: S608
            ids,
        ).fetchall()
        by_id = {row[0]: row for row in rows}
        return [self._summary(by_id[sid]) for sid in ids if sid in by_id]

    def _summary(self, row: tuple[Any, ...]) -> SessionSummary:
        count, preview = row[7], row[8] or ""
        if count < 0:  # written before the columns existed: parse this one transcript once and keep the answer
            count, preview = self._backfill_summary(row[0])
        return SessionSummary(
            session_id=row[0],
            title=row[1] or "",
            model=row[2] or "",
            provider=row[3] or "",
            cwd=row[4] or "",
            created_at=row[5],
            updated_at=row[6],
            message_count=count,
            preview=preview,
            archived_at=row[9],
        )

    def _backfill_summary(self, session_id: str) -> tuple[int, str]:
        row = self._db.execute("SELECT messages FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            return 0, ""
        count, preview = summarize_messages(json.loads(row[0] or "[]"))
        with self._db:  # `message_count < 0`: a save that landed since the read has the real values already
            self._db.execute(
                "UPDATE sessions SET message_count=?, preview=? WHERE session_id=? AND message_count < 0",
                (count, preview, session_id),
            )
        return count, preview

    def worked_in(self, *, limit: int, archived: bool | None = False) -> list[tuple[str, str]]:
        """``(session_id, cwd)`` of the newest ``limit`` sessions with at least one message and no automation origin.

        Decided in SQL, so no transcript is parsed or copied into Python: every write path stores an empty
        transcript as exactly ``'[]'``. ``archived`` as in :meth:`list`: an extra conjunct after the
        ``sessions_worked_in`` index's own terms, so the planner can still use that index.
        """
        archived_term = "" if archived is None else f" AND archived_at IS {'NOT ' if archived else ''}NULL"
        return self._db.execute(
            f"SELECT session_id, cwd FROM sessions WHERE {_WORKED_IN} AND {_NOT_ACP}{archived_term}"  # noqa: S608
            " ORDER BY updated_at DESC LIMIT ?",
            (max(1, limit),),
        ).fetchall()

    def idle_candidates(self, idle_before: float) -> list[tuple[str, str]]:
        """``(session_id, cwd)`` of the worked-in sessions (as :meth:`worked_in`) not archived and last saved before
        ``idle_before``, oldest first; one declined since its last save is left out ("keep, stop asking" holds until
        the session is used again). Unlimited: the caller keeps one project's, and a cap on the oldest rows of every
        project would let sessions nobody opens crowd that project out for good."""
        return self._db.execute(
            f"SELECT session_id, cwd FROM sessions WHERE {_WORKED_IN} AND {_NOT_ACP}"  # noqa: S608
            " AND archived_at IS NULL AND updated_at < ?"
            " AND (archive_declined_at IS NULL OR archive_declined_at < updated_at)"
            " ORDER BY updated_at ASC",
            (idle_before,),
        ).fetchall()

    def existing(self, ids: list[str]) -> set[str]:
        """Which of ``ids`` have a row (ids only: nothing is backfilled)."""
        if not ids:
            return set()
        marks = ",".join("?" * len(ids))
        rows = self._db.execute(f"SELECT session_id FROM sessions WHERE session_id IN ({marks})", ids)  # noqa: S608
        return {row[0] for row in rows}

    def set_archived(self, ids: list[str], at: float | None) -> int:
        """Archive ``ids`` at ``at``, or restore them with None; returns how many rows changed (one already in that
        state is not). Never touches ``updated_at``.

        A restore counts as "keep": the row is stamped as declined, because its idle clock did not move and the next
        proposal would otherwise offer the session straight back."""
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        with self._db:
            if at is None:
                cur = self._db.execute(
                    "UPDATE sessions SET archived_at = NULL, archive_declined_at = ?"  # noqa: S608
                    f" WHERE archived_at IS NOT NULL AND session_id IN ({marks})",
                    (time.time(), *ids),
                )
            else:
                cur = self._db.execute(
                    "UPDATE sessions SET archived_at = ?"  # noqa: S608
                    f" WHERE archived_at IS NULL AND session_id IN ({marks})",
                    (at, *ids),
                )
        return cur.rowcount

    def decline_archive(self, ids: list[str], at: float) -> int:
        """Mark ``ids`` "keep, stop asking" at ``at`` (see :meth:`idle_candidates`); returns how many rows exist."""
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        with self._db:
            cur = self._db.execute(
                f"UPDATE sessions SET archive_declined_at = ? WHERE session_id IN ({marks})",  # noqa: S608
                (at, *ids),
            )
        return cur.rowcount

    def save(self, sess: StoredSession) -> None:
        """Update the row; a missing row stays missing (deleted sessions are not resurrected), unless the start
        sweep removed it: then its tombstone is there and the row is restored from ``sess`` (another process, such
        as a standalone stdio TUI, may hold the session open past the sweep's age limit)."""
        sess.updated_at = time.time()
        self._saves[sess.session_id] = self._saves.get(sess.session_id, 0) + 1
        count, preview = summarize_messages(sess.messages)
        messages = dump_messages(sess.messages)
        with self._db:
            cur = self._db.execute(
                "UPDATE sessions SET title=?, model=?, provider=?, cwd=?, messages=?, usage=?, updated_at=?, meta=?,"
                " message_count=?, preview=? WHERE session_id=?",
                (
                    sess.title,
                    sess.model,
                    sess.provider,
                    sess.cwd,
                    messages,
                    json.dumps(sess.usage, ensure_ascii=False),
                    sess.updated_at,
                    json.dumps(sess.meta, ensure_ascii=False),
                    count,
                    preview,
                    sess.session_id,
                ),
            )
            if cur.rowcount:
                return
            gone = self._db.execute("DELETE FROM swept_sessions WHERE session_id = ?", (sess.session_id,))
            if not gone.rowcount:
                return
            sess.created_at = sess.created_at or sess.updated_at
            self._insert_row(sess)
        logger.info("restored stored session %s removed by the empty-session sweep", sess.session_id)

    def save_generation(self, session_id: str) -> int:
        """How many synchronous :meth:`save` calls ran for the session: a change means a newer write may have
        landed while a queued :meth:`save_async` snapshot was still waiting."""
        return self._saves.get(session_id, 0)

    def save_meta(self, session_id: str, meta: dict[str, Any]) -> None:
        """Write only the session's meta (goal state, mode, todos), not its transcript.

        The goal manager saves on every state change (set, clear, a kick record, a judged turn) and a full
        :meth:`save` re-encodes the whole message list each time: O(history) JSON work on the event loop for a few
        small fields. The write still counts as a save generation, so a queued :meth:`save_async` snapshot taken
        before it cannot overwrite the newer meta. A missing row stays missing."""
        now = time.time()
        self._saves[session_id] = self._saves.get(session_id, 0) + 1
        with self._db:
            self._db.execute(
                "UPDATE sessions SET meta=?, updated_at=? WHERE session_id=?",
                (json.dumps(meta, ensure_ascii=False), now, session_id),
            )

    def save_settings(self, sess: StoredSession) -> None:
        """Write the session's model, provider and meta, and nothing else: not its transcript, and not ``updated_at``,
        because opening an old session must not move it to the top of the list. A missing row stays missing."""
        self._saves[sess.session_id] = self._saves.get(sess.session_id, 0) + 1
        with self._db:
            self._db.execute(
                "UPDATE sessions SET model=?, provider=?, meta=? WHERE session_id=?",
                (sess.model, sess.provider, json.dumps(sess.meta, ensure_ascii=False), sess.session_id),
            )

    def pin_defaults(self, model: str, provider: str, defaults: dict[str, Any]) -> None:
        """Give every row that has no model, provider or ``defaults`` of its own (saved by an older version) the ones in
        effect now, before a new default can move it. ``updated_at`` stays."""
        with self._db:
            self._db.execute("UPDATE sessions SET model=? WHERE COALESCE(model, '')=''", (model,))
            self._db.execute("UPDATE sessions SET provider=? WHERE COALESCE(provider, '')=''", (provider,))
            self._db.execute(
                "UPDATE sessions SET meta=json_set(CASE WHEN COALESCE(meta, '')='' THEN '{}' ELSE meta END,"
                " '$.defaults', json(?)) WHERE CASE WHEN COALESCE(meta, '')='' THEN 1"
                " WHEN json_valid(meta) THEN json_extract(meta, '$.defaults') IS NULL ELSE 0 END",
                (json.dumps(defaults),),
            )

    def rename_provider(self, old: str, new: str) -> None:
        """A provider block was renamed: the sessions pinned to it follow."""
        with self._db:
            self._db.execute("UPDATE sessions SET provider=? WHERE provider=?", (new, old))

    def checkpoint(self, session_id: str, messages: list[dict[str, Any]], model: str = "") -> None:
        """Write only the transcript (and the model, when the row has none): a mid-turn checkpoint must not carry the
        title or meta it was snapshotted with over a newer value saved in between. A missing row stays missing."""
        count, preview = summarize_messages(messages)
        payload = dump_messages(messages)
        with self._db:
            self._db.execute(
                "UPDATE sessions SET messages=?, model=CASE WHEN model='' THEN ? ELSE model END, updated_at=?,"
                " message_count=?, preview=? WHERE session_id=?",
                (payload, model, time.time(), count, preview, session_id),
            )

    async def _on_writer(self, name: str, *args: Any) -> None:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="k3code-session-writer")
        await asyncio.get_running_loop().run_in_executor(self._executor, self._call_writer, name, *args)

    def _call_writer(self, name: str, *args: Any) -> None:
        if self._writer is None:  # a sqlite connection may only be used by the thread that made it
            self._writer = SessionStore(self.path)
        getattr(self._writer, name)(*args)

    async def save_async(self, sess: StoredSession) -> None:
        """:meth:`save` on a worker thread with its own connection, so a large transcript does not stall the event
        loop. One worker, so writes land in the order they were queued. Pass a snapshot, not a live object."""
        await self._on_writer("save", sess)

    async def checkpoint_async(self, session_id: str, messages: list[dict[str, Any]], model: str = "") -> None:
        """:meth:`checkpoint` on the same worker (so after any queued write, before any later one)."""
        await self._on_writer("checkpoint", session_id, messages, model)

    def _close_writer(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None

    def delete(self, session_id: str) -> bool:
        """Delete the row and any sweep tombstone for it, so no later save brings the session back."""
        self._saves.pop(session_id, None)
        with self._db:
            cur = self._db.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            self._db.execute("DELETE FROM swept_sessions WHERE session_id = ?", (session_id,))
        return cur.rowcount > 0

    def sweep_empty(
        self,
        *,
        now: float | None = None,
        max_age: float = EMPTY_SESSION_MAX_AGE_S,
        keep: Callable[[str], bool] = lambda _sid: False,
        swept: list[str] | None = None,
    ) -> int:
        """Delete stored sessions nobody can come back to; returns how many went.

        Only rows that are all of: no message, no title, no meta key at all (mode, add_dirs, reasoning effort, goal,
        origin, background, branches... each is something the user or an automation set; ``defaults``, what every
        session starts with, does not count), last saved more than
        ``max_age`` seconds before ``now``, and not ``keep(session_id)`` (the caller's live sessions and those an
        loop or automation points at). ``model`` is no signal: every new session gets the default model.
        A workspace move leaves no marker either; the age limit covers it (moving saves the row).

        Each deleted row leaves a tombstone in ``swept_sessions`` (same transaction), so a process that still holds
        the session restores it on its next :meth:`save`; tombstones older than ``SWEPT_TOMBSTONE_MAX_AGE_S`` go here.
        The ids of the deleted rows are appended to ``swept`` when given (the caller removes their journals).
        """
        now = self._prune_tombstones(now)
        ids = self._old_ids(now, max_age)
        return sum(
            self._sweep_batch(ids[i : i + SWEEP_BATCH], keep, now, max_age, swept)
            for i in range(0, len(ids), SWEEP_BATCH)
        )

    async def sweep_empty_async(
        self,
        *,
        now: float | None = None,
        max_age: float = EMPTY_SESSION_MAX_AGE_S,
        keep: Callable[[str], bool] = lambda _sid: False,
        swept: list[str] | None = None,
    ) -> int:
        """:meth:`sweep_empty` in small batches that yield to the event loop between them (the connection is not
        thread-safe, so no thread). Each batch re-reads its rows, so a session that gained a message meanwhile stays."""
        now = self._prune_tombstones(now)
        ids = self._old_ids(now, max_age)
        deleted = 0
        for i in range(0, len(ids), SWEEP_BATCH):
            deleted += self._sweep_batch(ids[i : i + SWEEP_BATCH], keep, now, max_age, swept)
            await asyncio.sleep(0)
        return deleted

    def _prune_tombstones(self, now: float | None) -> float:
        """Forget tombstones older than ``SWEPT_TOMBSTONE_MAX_AGE_S``; returns the sweep's clock."""
        now = time.time() if now is None else now
        with self._db:
            self._db.execute("DELETE FROM swept_sessions WHERE swept_at < ?", (now - SWEPT_TOMBSTONE_MAX_AGE_S,))
        return now

    def _old_ids(self, now: float, max_age: float) -> list[str]:
        """Ids only, straight off the ``updated_at`` index: no transcript is read here."""
        cutoff = now - max_age
        return [r[0] for r in self._db.execute("SELECT session_id FROM sessions WHERE updated_at < ?", (cutoff,))]

    def _sweep_batch(
        self, ids: list[str], keep: Callable[[str], bool], now: float, max_age: float, swept: list[str] | None
    ) -> int:
        marks = ",".join("?" * len(ids))
        rows = self._db.execute(
            f"SELECT session_id, title, {_OWN_META} FROM sessions"  # noqa: S608
            f" WHERE session_id IN ({marks}) AND messages IN ('', '[]')",
            ids,
        ).fetchall()
        doomed = [sid for sid, title, meta in rows if not title and meta in ("", "{}") and not keep(sid)]
        deleted = 0
        with self._db:  # a row and its tombstone go together or not at all
            for sid in doomed:
                # the read above ran outside this transaction: another process may have saved the row since, so the
                # DELETE repeats every condition of the read and the guard (same shape, in SQL) and may match nothing.
                # The guard is a Python callable, not a SQL condition: re-check it here too, because the row can have
                # become kept (a loop, automation or client now points at it, or it is live) since the read.
                if keep(sid):
                    logger.info("empty-session sweep left %s alone: it became kept while the sweep ran", sid)
                    continue
                cur = self._db.execute(
                    "DELETE FROM sessions WHERE session_id = ? AND messages IN ('', '[]') AND updated_at < ?"
                    f" AND (title IS NULL OR title = '') AND {_OWN_META} IN ('', '{{}}')",  # noqa: S608
                    (sid, now - max_age),
                )
                if cur.rowcount != 1:
                    logger.info("empty-session sweep left %s alone: it changed or went while the sweep ran", sid)
                    continue
                self._db.execute(
                    "INSERT OR REPLACE INTO swept_sessions (session_id, swept_at) VALUES (?, ?)", (sid, now)
                )
                deleted += 1
                if swept is not None:
                    swept.append(sid)
        return deleted

    def sweep_acp(self, max_age: float = ACP_MAX_AGE_S) -> int:
        """Delete the ACP sessions not saved for ``max_age`` seconds."""
        with self._db:
            cur = self._db.execute(
                "DELETE FROM sessions WHERE session_id GLOB 'acp-*' AND json_extract(meta, '$.origin') = 'acp'"
                " AND updated_at < ?",
                (time.time() - max_age,),
            )
        return cur.rowcount

    def most_recent(self) -> StoredSession | None:
        """The session to continue: the newest one the user worked in (cron/loop/automation runs and sessions with no
        message are not that: resuming one opens an empty chat)."""
        rows = self.worked_in(limit=1)
        return self.get(rows[0][0]) if rows else None

    def compact(self) -> int:
        """Return the pages of deleted transcripts to the filesystem; bytes freed (see :func:`sqlstore.compact`)."""
        return sqlstore.compact(self._db)

    def close(self) -> None:
        if self._executor is not None:  # lets every queued save finish first
            self._executor.submit(self._close_writer).result()
            self._executor.shutdown(wait=True)
            self._executor = None
        self._db.close()
