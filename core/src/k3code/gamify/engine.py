"""Pure event -> achievement engine: XP, levels, forgiving streaks, quick-win micro-goals, focus check-ins.

No I/O and no clock: every function takes the state dict and a timestamp and returns a new state (the input is never
changed) plus the awards the event earned. Nothing here loses anything: a missed day pauses a streak, a goal that was
not met is replaced the next day without a word, and a failed tool only restarts a quiet counter.
"""

from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

SCHEMA_VERSION = 1
XP_PER_LEVEL_STEP = 50  # level n begins at XP_PER_LEVEL_STEP * (n - 1) ** 2
CLEAN_RUN = 10  # tool results in a row without an error
JOB_SPAN_S = 24 * 3600
FOCUS_MINUTES = 25
FOCUS_CHECKIN_MINUTES = 10
MICRO_PER_DAY = 3
KEEP_SESSIONS = 20

XP = {"tool": 1, "commit": 15, "green": 10, "bug": 25, "goal": 40, "job": 5, "micro": 10, "checkin": 2, "focus": 20}

#: id -> (title, description, XP bonus)
ACHIEVEMENTS: dict[str, tuple[str, str, int]] = {
    "first_commit": ("First commit", "Made your first commit.", 20),
    "first_green": ("Green light", "A test run passed for the first time.", 20),
    "bug_squashed": ("Bug squashed", "A failing test run turned green.", 30),
    "clean_ten": ("Smooth run", f"{CLEAN_RUN} tool calls in a row without an error.", 15),
    "goal_done": ("Goal reached", "A goal was completed.", 30),
    "job_24h": ("Round the clock", "A background job kept running for 24 hours.", 40),
    "streak_3": ("Three days", "Active on 3 days.", 15),
    "streak_7": ("A full week", "Active on 7 days.", 30),
    "commits_10": ("Ten commits", "Made 10 commits.", 25),
    "first_focus": ("In the zone", "Finished a focus block.", 20),
    "first_quick_win": ("Quick win", "Finished a quick-win micro-goal.", 10),
    "level_5": ("Level 5", "Reached level 5.", 0),
}

#: id -> (title, counter, target)
MICRO_GOALS: dict[str, tuple[str, str, int]] = {
    "ship_small": ("Make one small commit", "commit", 1),
    "green_check": ("Get one green test run", "green", 1),
    "five_tools": ("Run 5 tool calls", "tool", 5),
    "job_pulse": ("Let a job tick once", "job", 1),
    "focus_block": ("Finish one focus block", "focus", 1),
    "finish_goal": ("Complete one goal", "goal", 1),
}

CHECKIN_TEXT = (
    "{m} min in. Still on the same thing? A tiny next step is enough.",
    "{m} min in. Water, shoulders, breath, then back to it if you like.",
    "{m} min in. What is the smallest piece left?",
)

_COMMIT_RE = re.compile(r"(?:^|[;&|(]\s*)git\s+(?:-\S+\s+(?:[^-\s]\S*\s+)?)*commit\b")


@dataclass(frozen=True)
class Award:
    """Something worth telling the user. ``tier`` is the lowest level that shows it (gentle < full)."""

    kind: str  # achievement | level_up | micro_goal | streak | checkin | focus_done | goal_done | commit | green
    message: str
    xp: int = 0
    achievement: str = ""
    tier: str = "gentle"


def new_state() -> dict[str, Any]:
    return {
        "v": SCHEMA_VERSION,
        "xp": 0,
        "achievements": {},
        "counters": {"commit": 0, "green": 0, "bug": 0, "goal": 0, "job": 0, "tool": 0, "focus": 0, "quick_win": 0},
        "clean_run": 0,
        "red": [],  # sessions whose latest test run failed
        "jobs": {},  # job id -> first tick time
        "streak": {"days": 0, "best": 0, "last_day": ""},
        "micro": {"day": "", "goals": []},
        "focus": None,
    }


def level_for(xp: int) -> int:
    return 1 + math.isqrt(max(0, xp) // XP_PER_LEVEL_STEP)


def level_bounds(xp: int) -> tuple[int, int]:
    """XP where the current level starts and where the next one starts."""
    n = level_for(xp)
    return XP_PER_LEVEL_STEP * (n - 1) ** 2, XP_PER_LEVEL_STEP * n**2


def _day(at: float) -> str:
    return datetime.fromtimestamp(at).date().isoformat()


def classify_tool(name: str, args: dict[str, Any], content: str) -> dict[str, Any]:
    """What one tool result means for the engine: ``{ok, commit, test}`` (``test``: pass | fail | None)."""
    from k3code.goals import turn_evidence

    ok = not content.startswith("Error:")
    out: dict[str, Any] = {"ok": ok, "commit": False, "test": None}
    if name != "bash" or args.get("background"):
        return out
    command = str(args.get("command") or "")
    if ok and "[exit code" not in content and _COMMIT_RE.search(command):
        out["commit"] = True
    call = {"id": "c", "name": name, "arguments": args}
    msgs = [
        {"role": "assistant", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c", "name": name, "content": content},
    ]
    for _pos, _cmd, code, own in turn_evidence(msgs).checks:
        if own:
            out["test"] = "pass" if code == 0 else "fail"
    return out


class _Run:
    """One event applied to a private copy of the state."""

    def __init__(self, state: dict[str, Any], at: float) -> None:
        self.s = copy.deepcopy(state)
        for key, value in new_state().items():  # fields added after the file was written
            self.s.setdefault(key, value)
        self.at = at
        self.awards: list[Award] = []

    def xp(self, amount: int) -> None:
        before = level_for(self.s["xp"])
        self.s["xp"] += amount
        after = level_for(self.s["xp"])
        if after > before:
            self.awards.append(Award("level_up", f"Level {after}. Nice steady work.", tier="gentle"))
            if after >= 5:
                self.unlock("level_5")

    def unlock(self, aid: str) -> None:
        if aid in self.s["achievements"]:
            return
        self.s["achievements"][aid] = self.at
        title, desc, bonus = ACHIEVEMENTS[aid]
        self.awards.append(Award("achievement", f"{title}: {desc}", xp=bonus, achievement=aid))
        self.xp(bonus)

    def count(self, counter: str, amount: int = 1) -> None:
        self.s["counters"][counter] = self.s["counters"].get(counter, 0) + amount
        self._micro(counter, amount)

    def touch_day(self) -> None:
        st, today = self.s["streak"], _day(self.at)
        if st["last_day"] == today:
            return
        gap = (date.fromisoformat(today) - date.fromisoformat(st["last_day"])).days if st["last_day"] else 0
        st["days"] += 1
        st["best"] = max(st["best"], st["days"])
        st["last_day"] = today
        if gap > 1:
            self.awards.append(Award("streak", f"Welcome back. Your streak is at {st['days']} days; nothing was lost."))
        for need, aid in ((3, "streak_3"), (7, "streak_7")):
            if st["days"] >= need:
                self.unlock(aid)
        self._roll_micro(today)

    def _roll_micro(self, today: str) -> None:
        if self.s["micro"].get("day") == today:
            return
        ids = list(MICRO_GOALS)
        start = date.fromisoformat(today).toordinal() * MICRO_PER_DAY % len(ids)
        picked = [ids[(start + i) % len(ids)] for i in range(MICRO_PER_DAY)]
        self.s["micro"] = {
            "day": today,
            "goals": [{"id": i, "progress": 0, "target": MICRO_GOALS[i][2], "done": False} for i in picked],
        }

    def _micro(self, counter: str, amount: int) -> None:
        for g in self.s["micro"]["goals"]:
            if g["done"] or MICRO_GOALS[g["id"]][1] != counter:
                continue
            g["progress"] = min(g["target"], g["progress"] + amount)
            if g["progress"] >= g["target"]:
                g["done"] = True
                self.s["counters"]["quick_win"] += 1
                self.awards.append(Award("micro_goal", f"Quick win: {MICRO_GOALS[g['id']][0]}.", xp=XP["micro"]))
                self.xp(XP["micro"])
                self.unlock("first_quick_win")

    def tool(self, data: dict[str, Any], session: str) -> None:
        if not data.get("ok", True):
            self.s["clean_run"] = 0  # a quiet restart: no message, no loss
            return
        self.s["clean_run"] += 1
        self.count("tool")
        self.xp(XP["tool"])
        if self.s["clean_run"] >= CLEAN_RUN:
            self.unlock("clean_ten")
        if data.get("commit"):
            self.count("commit")
            self.awards.append(Award("commit", "Committed. Small steps add up.", xp=XP["commit"], tier="full"))
            self.xp(XP["commit"])
            self.unlock("first_commit")
            if self.s["counters"]["commit"] >= 10:
                self.unlock("commits_10")
        red: list[str] = self.s["red"]
        if data.get("test") == "fail" and session:
            self.s["red"] = [*[r for r in red if r != session], session][-KEEP_SESSIONS:]
        elif data.get("test") == "pass":
            self.count("green")
            self.awards.append(Award("green", "Green. Tests pass.", xp=XP["green"], tier="full"))
            self.xp(XP["green"])
            self.unlock("first_green")
            if session in red:
                self.s["red"] = [r for r in red if r != session]
                self.count("bug")
                self.awards.append(Award("achievement", "Bug squashed: red turned green.", xp=XP["bug"], tier="full"))
                self.xp(XP["bug"])
                self.unlock("bug_squashed")

    def goal_done(self) -> None:
        self.count("goal")
        self.awards.append(Award("goal_done", "Goal complete. Well done.", xp=XP["goal"]))
        self.xp(XP["goal"])
        self.unlock("goal_done")

    def job_tick(self, job_id: str, ok: bool) -> None:
        if not ok:
            return
        first = self.s["jobs"].setdefault(job_id, self.at)
        if len(self.s["jobs"]) > 50:
            self.s["jobs"] = dict(sorted(self.s["jobs"].items(), key=lambda kv: kv[1])[-50:])
        self.count("job")
        self.xp(XP["job"])
        if self.at - first >= JOB_SPAN_S:
            self.unlock("job_24h")

    def focus_tick(self) -> None:
        f = self.s["focus"]
        if not f or self.at < f["next_checkin"]:
            return
        if self.at >= f["started"] + f["minutes"] * 60:
            self.s["focus"] = None
            self.count("focus")
            self.awards.append(
                Award("focus_done", f"Focus block done: {f['minutes']} min. Take a breather.", XP["focus"])
            )
            self.xp(XP["focus"])
            self.unlock("first_focus")
            return
        f["checkins"] += 1
        f["next_checkin"] = self.at + f["every"] * 60
        mins = int((self.at - f["started"]) // 60)
        text = CHECKIN_TEXT[(f["checkins"] - 1) % len(CHECKIN_TEXT)].format(m=mins)
        self.awards.append(Award("checkin", text, xp=XP["checkin"]))
        self.xp(XP["checkin"])


def apply(state: dict[str, Any], kind: str, at: float, **data: Any) -> tuple[dict[str, Any], list[Award]]:
    """Apply one event (``tool`` | ``goal_done`` | ``job_tick`` | ``tick``) at epoch time ``at``."""
    run = _Run(state, at)
    run.touch_day()
    if kind == "tool":
        run.tool(data, str(data.get("session") or ""))
    elif kind == "goal_done":
        run.goal_done()
    elif kind == "job_tick":
        run.job_tick(str(data.get("job_id") or ""), bool(data.get("ok", True)))
    run.focus_tick()
    return run.s, run.awards


def focus_start(state: dict[str, Any], at: float, minutes: int = FOCUS_MINUTES) -> dict[str, Any]:
    run = _Run(state, at)
    every = min(FOCUS_CHECKIN_MINUTES, max(1, minutes))
    run.s["focus"] = {"started": at, "minutes": minutes, "every": every, "next_checkin": at + every * 60, "checkins": 0}
    return run.s


def focus_stop(state: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(state)
    out["focus"] = None
    return out


def summary(state: dict[str, Any], at: float) -> dict[str, Any]:
    """The read-only view the TUI and ``/vibe stats`` show (the state itself stays private to the engine)."""
    run = _Run(state, at)
    s, lo, hi = run.s, *level_bounds(run.s["xp"])
    today, last = _day(at), s["streak"]["last_day"]
    gap = (date.fromisoformat(today) - date.fromisoformat(last)).days if last else 0
    micro = s["micro"]["goals"] if s["micro"]["day"] == today else []
    focus = s["focus"]
    return {
        "xp": s["xp"],
        "level_num": level_for(s["xp"]),
        "xp_into_level": s["xp"] - lo,
        "xp_for_next": hi - lo,
        "streak": {"days": s["streak"]["days"], "best": s["streak"]["best"], "last_day": last, "paused": gap > 1},
        "counters": dict(s["counters"]),
        "achievements": [
            {"id": a, "title": t, "desc": d, "unlocked_at": s["achievements"].get(a)}
            for a, (t, d, _bonus) in ACHIEVEMENTS.items()
        ],
        "micro": [{**g, "title": MICRO_GOALS[g["id"]][0]} for g in micro],
        "focus": None
        if not focus
        else {
            "minutes": focus["minutes"],
            "elapsed_min": int((at - focus["started"]) // 60),
            "next_checkin_in_s": max(0, int(focus["next_checkin"] - at)),
        },
    }
