"""ACP sessions on disk, so that a client can go on with one after the agent process died (``session/load``).


They are rows of the session store (``sessions.db``) with an ``acp-`` id and ``meta.origin`` "acp": the terminal app
does not list or continue them and the daemon does not run their goals, for the client does. A row holds the
conversation, title, goal, added folders, output style and the options the client set. It never holds a
provider key or anything of the MCP servers: the client passes those again.

One worker thread writes, so the event loop never waits for the disk. Only the newest state of a session is written; a
write that fails is logged and the next one has it all. Rows not used for 30 days go when a process first opens the
store.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

from k3code.acp_commands import _message, _stored
from k3code.gateway.sessions import SessionStore, StoredSession
from k3code.providers.types import normalize_tool_pairs

if TYPE_CHECKING:
    from k3code.acp import Session

logger = logging.getLogger(__name__)

ORIGIN = "acp"
#: how long a prompt waits for its state to be on disk; a slower disk gets it later
WRITE_WAIT_S = 5.0


class AcpStore:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="k3code-acp-store")
        self._db: SessionStore | None = None  # made and used by the worker only, as sqlite wants it
        self._next: dict[str, tuple[StoredSession, list[Any] | None]] = {}  # no messages: only the settings
        self._stored: set[str] = set()  # ids saved or loaded here; the event loop's, as ``_known`` is the worker's
        self._known: set[str] = set()  # rows that exist: one deleted since then is not made again

    def has(self, session: Session) -> bool:
        """Whether the session has a row, or gets one with a queued write."""
        return session.id in self._stored

    def save(self, session: Session, messages: Iterable[Any] | None = None) -> Future[None]:
        """Queue the session's state; ``messages``: the conversation of a turn that still runs."""
        return self._queue(session, list(session.history if messages is None else messages))

    def save_settings(self, session: Session) -> Future[None]:
        """Queue all but the conversation, for a change while a turn runs: ``session.history`` is older than the
        steps of that turn, which are on disk already or in a write that still waits."""
        waiting = self._next.get(session.id)
        return self._queue(session, waiting[1] if waiting else None)

    def _queue(self, session: Session, messages: list[Any] | None) -> Future[None]:
        settings = session.settings.saved() if session.settings else {}
        row = StoredSession(
            session_id=session.id,
            title=session.title,
            model=session.settings.model if session.settings else "",
            cwd=str(session.cwd),
            meta={**copy.deepcopy(session.meta), "origin": ORIGIN, "acp_settings": settings},
        )
        self._next[session.id] = (row, messages)
        self._stored.add(session.id)
        return self._worker.submit(self._write, session.id)

    async def saved(self, session: Session, *, settings_only: bool = False) -> None:
        """Save and wait until it is on disk, but not for long."""
        write = self.save_settings(session) if settings_only else self.save(session)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.wrap_future(write), WRITE_WAIT_S)

    async def load(self, session_id: str) -> StoredSession | None:
        row = await asyncio.wrap_future(self._worker.submit(self._read, session_id))
        if row is not None:
            self._stored.add(session_id)
        return row

    def close(self) -> None:
        """Finish the queued writes."""
        self._worker.submit(lambda: self._db and self._db.close())
        self._worker.shutdown(wait=True)

    def _open(self) -> SessionStore:
        if self._db is None:
            from k3code.paths import home

            db = SessionStore(self._path or home() / "sessions.db")
            db.sweep_acp()
            self._db = db
        return self._db

    def _write(self, session_id: str) -> None:
        if (newest := self._next.pop(session_id, None)) is None:
            return  # an earlier job wrote this state already
        row, messages = newest
        try:
            if messages is None:
                self._open().save_settings(row)
                return
            row.messages = [_stored(m) for m in messages if m.role != "system"]
            db = self._open()
            if session_id in self._known or db.existing([session_id]):
                db.save(row)
            else:
                db.insert(row)
            self._known.add(session_id)
        except Exception:  # noqa: BLE001 - e.g. a full disk: the turn goes on, the next save has everything
            logger.exception("ACP session %s was not saved", session_id)

    def _read(self, session_id: str) -> StoredSession | None:
        row = self._open().get(session_id)
        if row is None or row.meta.get("origin") != ORIGIN:  # the terminal app's sessions are not the client's
            return None
        self._known.add(session_id)
        return row


def restore(session: Session, row: StoredSession) -> None:
    """Fill a new ``session`` from its row."""
    meta = dict(row.meta)
    meta.pop("origin", None)
    settings = meta.pop("acp_settings", None) or {}
    session.meta, session.title = meta, row.title
    # a process killed while it wrote or while a tool ran can leave a call without its result
    session.history = normalize_tool_pairs([_message(m) for m in row.messages])
    if session.settings is not None:
        session.settings.restore(settings)
