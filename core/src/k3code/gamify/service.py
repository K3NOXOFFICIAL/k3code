"""Gamify: the engine on a local JSON file, and the ``gamify.event`` payloads the TUI renders.

State lives in ``$K3CODE_HOME/gamify.json`` (0600, atomic writes, read-modify-write under a file lock), so the daemon,
jobs and a headless run share it. Nothing is sent anywhere. Every public method is a no-op when the level is ``off``
(except reading) and never raises into the caller: a toast is not worth a broken turn.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from k3code import confio, paths
from k3code.gamify import engine

logger = logging.getLogger("k3code.gamify")

LEVELS = ("off", "gentle", "full")
MAX_PENDING_CALLS = 256
#: Award kinds that get confetti at ``full`` (everything else is a plain toast).
BIG_KINDS = frozenset({"achievement", "level_up", "goal_done"})


class GamifyStore:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path or paths.home() / "gamify.json"

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return engine.new_state()
        except (OSError, ValueError):
            logger.warning("gamify.json is unreadable; starting from a fresh state")
            return engine.new_state()
        return data if isinstance(data, dict) else engine.new_state()

    def update(self, fn: Callable[[dict[str, Any]], tuple[dict[str, Any], Any]]) -> Any:
        """``fn(state) -> (new_state, result)`` under the file lock; the new state is saved atomically, 0600."""
        paths.ensure_private_dir(self.path.parent)
        with confio.locked(self.path):
            new_state, result = fn(self.load())
            paths.private_file(self.path)
            confio.atomic_write_text(self.path, json.dumps(new_state, indent=1, sort_keys=True))
        return result


class Gamify:
    def __init__(
        self,
        settings: Callable[[], Any],
        emit: Callable[[dict[str, Any], str], None],
        *,
        store: GamifyStore | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings, self._emit, self._clock = settings, emit, clock
        self.store = store or GamifyStore()
        self._calls: dict[str, tuple[str, dict[str, Any]]] = {}

    @property
    def level(self) -> str:
        level = str(getattr(self._settings(), "level", "gentle"))
        return level if level in LEVELS else "gentle"

    @property
    def reduce_motion(self) -> bool:
        return bool(getattr(self._settings(), "reduce_motion", False))

    # ── feeds: one call per seam ──────────────────────────────────────

    def note_call(self, session: str, tool_id: str, name: str, args: dict[str, Any]) -> None:
        """A tool call was announced: remember its arguments until the result arrives."""
        if self.level == "off":
            return
        if len(self._calls) >= MAX_PENDING_CALLS:
            self._calls.pop(next(iter(self._calls)))
        self._calls[f"{session}:{tool_id}"] = (name, args if isinstance(args, dict) else {})

    def on_tool_result(self, session: str, tool_id: str, name: str, content: str) -> list[dict[str, Any]]:
        if self.level == "off":
            return []
        _, args = self._calls.pop(f"{session}:{tool_id}", (name, {}))
        try:
            data = engine.classify_tool(name, args, content or "")
        except Exception:  # noqa: BLE001 - classification is best-effort
            logger.debug("gamify: cannot classify a %s result", name, exc_info=True)
            data = {"ok": not (content or "").startswith("Error:")}
        return self._feed("tool", session, session=session, **data)

    def goal_done(self, session: str) -> list[dict[str, Any]]:
        return self._feed("goal_done", session)

    def job_tick(self, job_id: str, ok: bool) -> list[dict[str, Any]]:
        return self._feed("job_tick", "", job_id=job_id, ok=ok)

    def tick(self, session: str = "") -> list[dict[str, Any]]:
        """Focus check-ins that came due."""
        return self._feed("tick", session)

    def _feed(self, kind: str, target: str, **data: Any) -> list[dict[str, Any]]:
        level = self.level
        if level == "off":
            return []
        at = self._clock()

        def run(state: dict[str, Any]) -> tuple[dict[str, Any], Any]:
            new_state, awards = engine.apply(state, kind, at, **data)
            return new_state, (awards, new_state["xp"])

        try:
            awards, total = self.store.update(run)
        except Exception:  # noqa: BLE001 - never break a turn for a toast
            logger.warning("gamify: could not record %s", kind, exc_info=True)
            return []
        shown = [a for a in awards if level == "full" or a.tier == "gentle"]
        payloads = [self._payload(a, total, level, at) for a in shown]
        for p in payloads:
            try:
                self._emit(p, target)
            except Exception:  # noqa: BLE001
                logger.debug("gamify: emit failed", exc_info=True)
        return payloads

    def _payload(self, award: engine.Award, total: int, level: str, at: float) -> dict[str, Any]:
        calm = self.reduce_motion
        return {
            "kind": award.kind,
            "message": award.message,
            "achievement": award.achievement or None,
            "xp": award.xp,
            "total_xp": total,
            "level_num": engine.level_for(total),
            "intensity": level,
            "animation": "confetti" if level == "full" and not calm and award.kind in BIG_KINDS else "none",
            "sound": level == "full" and not calm,
            "reduce_motion": calm,
            "at": at,
        }

    # ── reads and the focus timer ─────────────────────────────────────

    def snapshot(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "reduce_motion": self.reduce_motion,
            **engine.summary(self.store.load(), self._clock()),
        }

    def focus(self, action: str, minutes: int = engine.FOCUS_MINUTES) -> str:
        at = self._clock()
        if action == "start":
            self.store.update(lambda s: (engine.focus_start(s, at, minutes), None))
            every = min(engine.FOCUS_CHECKIN_MINUTES, minutes)
            return f"Focus block started: {minutes} min, with a gentle check-in every {every} min."
        self.store.update(lambda s: (engine.focus_stop(s), None))
        return "Focus block stopped. No pressure."
