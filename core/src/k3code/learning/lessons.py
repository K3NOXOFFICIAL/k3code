"""Versioned lessons library: reflections on finished sessions, published as immutable versions, one promoted.

Four steps, each of which can be repeated without the others:

* ``ingest``: a stream of finished sessions (in order) is stored as ``pending`` records holding the scrubbed
  trajectory. Ingesting a session again changes nothing.
* ``reflect_pending``: a reflector turns each trajectory into a few lessons. It receives the trajectory text and
  nothing else: no score, no reward, no expected result (the stored messages are cut down to role and text). A
  reflector that fails leaves the session ``failed`` with its trajectory kept, so ``reflect_pending(retry_failed=True)``
  tries again without the session being run again.
* ``publish``: the lessons of every reflected session become a new, numbered, never-rewritten version.
* ``promote`` / ``rollback``: only the promoted version is read by ``active_lessons`` (what prompts and skills inject).
  Publishing never changes it; ``rollback`` returns to the version that was active before the last promotion.

Everything lives under ``$K3CODE_HOME/learning/lessons``: private (0600 files in 0700 directories), written
atomically, scrubbed with ``redact.scrub_text``.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from k3code.learning.distiller import _write_private_json
from k3code.paths import ensure_private_dir
from k3code.providers.types import Message, is_harness_text
from k3code.redact import scrub_text
from k3code.routing.tiers import TaskKind

PENDING, REFLECTED, FAILED = "pending", "reflected", "failed"
#: Roles that reach the reflector. Tool results and system prompts stay out; so does every other message key.
TRAJECTORY_ROLES = ("user", "assistant")
TRAJECTORY_LIMIT = 12000
MESSAGE_CLIP = 800
LESSON_MAX_CHARS = 200
LESSONS_PER_SESSION = 5
ERROR_CLIP = 200

#: What a reflector is: trajectory text in, lesson texts out. It is handed nothing else, so it cannot see a score.
Reflector = Callable[[str], Awaitable[list[str]]]

REFLECT_SYSTEM = (
    "You read the transcript of one finished coding-agent session and write down what a later session should "
    "remember. Reply with ONE JSON array of up to 5 short strings (under 200 chars each): concrete, reusable "
    "lessons about the project or the user's way of working, not a summary. Never include secrets or file contents."
)


class LessonsError(Exception):
    """An operation the library cannot do (unknown version, nothing to publish, nothing to roll back to)."""


@dataclass(frozen=True)
class FinishedSession:
    """A session that ended. ``messages`` are the stored message dicts; only role and text are ever used."""

    session_id: str
    finished_at: float
    messages: list[dict[str, Any]]


def trajectory_text(messages: Iterable[dict[str, Any]]) -> str:
    """The user and assistant text of ``messages``, scrubbed and then clipped. Any other key of a message (a score, a
    reward, an expected result, tool metadata) is dropped here, whatever the caller put in the dict."""
    lines = []
    for m in messages:
        content = m.get("content")
        if is_harness_text(m):
            continue
        if m.get("role") in TRAJECTORY_ROLES and isinstance(content, str) and content.strip():
            lines.append(f"{m['role']}: {scrub_text(content, opaque=True)[:MESSAGE_CLIP]}")
    return "\n".join(lines)[-TRAJECTORY_LIMIT:]


def clean_lesson(text: Any) -> str:
    one_line = " ".join(scrub_text(str(text), opaque=True).split())
    return one_line[:LESSON_MAX_CHARS]


def _lesson_key(text: str) -> str:
    return re.sub(r"\W+", " ", text.lower()).strip()


def caller_reflector(caller: Any, *, session_id: str = "") -> Reflector:
    """A reflector that asks a cheap-tier model (``caller.complete``). An answer that is not a JSON array raises, so
    the session is marked failed and can be retried."""

    async def reflect(trajectory: str) -> list[str]:
        res = await caller.complete(
            TaskKind.CLASSIFICATION,
            [Message(role="system", content=REFLECT_SYSTEM), Message(role="user", content=trajectory)],
            session_id=session_id,
            max_tokens=500,
            timeout=45,
        )
        m = re.search(r"\[.*\]", res.text or "", re.S)
        items = json.loads(m.group(0)) if m else None
        if not isinstance(items, list):
            raise ValueError("reflector answer is not a JSON array")
        return [str(i) for i in items]

    return reflect


class LessonsLibrary:
    def __init__(self, home: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.root = home / "learning" / "lessons"
        self.clock = clock

    # ── files ──

    @property
    def _sessions_dir(self) -> Path:
        return self.root / "sessions"

    @property
    def _versions_dir(self) -> Path:
        return self.root / "versions"

    @property
    def _active_path(self) -> Path:
        return self.root / "active.json"

    def _session_path(self, session_id: str) -> Path:
        return self._sessions_dir / f"{hashlib.sha256(session_id.encode()).hexdigest()[:32]}.json"

    def _version_path(self, version: int) -> Path:
        return self._versions_dir / f"v{version:04d}.json"

    @staticmethod
    def _read(path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    # ── sessions ──

    def records(self) -> list[dict[str, Any]]:
        """Every session record in stream order (finish time, then id)."""
        rows = [r for p in self._sessions_dir.glob("*.json") if (r := self._read(p)) and "session_id" in r]
        return sorted(rows, key=lambda r: (float(r.get("finished_at", 0)), str(r["session_id"])))

    def status(self, session_id: str) -> str | None:
        rec = self._read(self._session_path(session_id))
        return rec["status"] if rec else None

    def ingest(self, sessions: Iterable[FinishedSession]) -> int:
        """Store each session not seen before as ``pending``, one at a time (a source that stops half way keeps what
        it gave). A session already known keeps its status. Returns how many were new."""
        ensure_private_dir(self._sessions_dir)
        new = 0
        for s in sessions:
            path = self._session_path(s.session_id)
            if path.exists():
                continue
            _write_private_json(
                path,
                {
                    "session_id": s.session_id,
                    "finished_at": s.finished_at,
                    "status": PENDING,
                    "attempts": 0,
                    "error": "",
                    "trajectory": trajectory_text(s.messages),
                    "lessons": [],
                },
            )
            new += 1
        return new

    async def reflect_pending(self, reflector: Reflector, *, retry_failed: bool = False) -> dict[str, int]:
        """Reflect every ``pending`` session (and, with ``retry_failed``, every ``failed`` one) in stream order. A
        failure marks that session ``failed`` and goes on with the next. Returns the counts of this pass."""
        todo = (PENDING, FAILED) if retry_failed else (PENDING,)
        done = {REFLECTED: 0, FAILED: 0}
        for rec in self.records():
            if rec.get("status") not in todo:
                continue
            rec["attempts"] = int(rec.get("attempts", 0)) + 1
            try:
                raw = await reflector(str(rec.get("trajectory", "")))
                if not isinstance(raw, list):
                    raise TypeError("reflector did not return a list")
                lessons: list[str] = []
                for text in raw:
                    clean = clean_lesson(text)
                    if clean and _lesson_key(clean) not in {_lesson_key(x) for x in lessons}:
                        lessons.append(clean)
            except Exception as e:  # noqa: BLE001 - any reflector failure is retryable
                rec.update(status=FAILED, error=scrub_text(f"{type(e).__name__}: {e}")[:ERROR_CLIP])
                done[FAILED] += 1
            else:
                rec.update(status=REFLECTED, error="", trajectory="", lessons=lessons[:LESSONS_PER_SESSION])
                done[REFLECTED] += 1
            _write_private_json(self._session_path(str(rec["session_id"])), rec)
        return done

    async def distill_stream(self, sessions: Iterable[FinishedSession], reflector: Reflector) -> dict[str, int]:
        self.ingest(sessions)
        return await self.reflect_pending(reflector)

    # ── versions ──

    def versions(self) -> list[int]:
        found = [m.group(1) for p in self._versions_dir.glob("v*.json") if (m := re.fullmatch(r"v(\d+)\.json", p.name))]
        return sorted(int(v) for v in found)

    def load_version(self, version: int) -> dict[str, Any]:
        data = self._read(self._version_path(version))
        if data is None or not isinstance(data.get("lessons"), list):
            raise LessonsError(f"no lessons version {version}")
        return data

    def publish(self) -> int:
        """Write the lessons of every reflected session as the next version and return its number. The active
        version does not change. A lesson several sessions agree on is kept once, with its session count."""
        merged: dict[str, dict[str, Any]] = {}
        used: list[str] = []
        for rec in self.records():
            if rec.get("status") != REFLECTED:
                continue
            used.append(str(rec["session_id"]))
            for text in rec.get("lessons", []):
                entry = merged.setdefault(_lesson_key(text), {"text": text, "evidence": 0})
                entry["evidence"] += 1
        if not merged:
            raise LessonsError("no reflected lessons to publish")
        lessons = sorted(merged.values(), key=lambda e: -e["evidence"])  # stable: stream order within a count
        version = max(self.versions(), default=0) + 1
        ensure_private_dir(self._versions_dir)
        _write_private_json(
            self._version_path(version),
            {"version": version, "created_at": self.clock(), "sessions": used, "lessons": lessons},
        )
        return version

    # ── active version ──

    def _active(self) -> dict[str, Any]:
        data = self._read(self._active_path) or {}
        version = data.get("version")
        history = data.get("history")
        return {
            "version": version if isinstance(version, int) else None,
            "history": [v for v in history if isinstance(v, int)] if isinstance(history, list) else [],
        }

    def active_version(self) -> int | None:
        return self._active()["version"]

    def promote(self, version: int) -> None:
        """Make ``version`` the one ``active_lessons`` reads; the version it replaces is kept for ``rollback``."""
        self.load_version(version)
        cur = self._active()
        if cur["version"] == version:
            return
        history = [*cur["history"], cur["version"]] if cur["version"] is not None else cur["history"]
        _write_private_json(self._active_path, {"version": version, "history": history, "promoted_at": self.clock()})

    def rollback(self) -> int:
        """Re-activate the version that was active before the last promotion and return it."""
        cur = self._active()
        if not cur["history"]:
            raise LessonsError("no earlier version to roll back to")
        previous = cur["history"][-1]
        self.load_version(previous)
        _write_private_json(
            self._active_path, {"version": previous, "history": cur["history"][:-1], "promoted_at": self.clock()}
        )
        return previous

    def active_lessons(self, top: int = 10) -> list[str]:
        """The lesson texts of the promoted version (most agreed first); nothing when none is promoted or its file
        is gone or unreadable."""
        version = self.active_version()
        if version is None:
            return []
        try:
            data = self.load_version(version)
        except LessonsError:
            return []
        return [str(e["text"]) for e in data["lessons"] if isinstance(e, dict) and "text" in e][:top]
