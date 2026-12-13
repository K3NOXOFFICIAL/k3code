"""/vibe: gamification on/off/level, stats, achievements and the focus timer (all local, see k3code.gamify)."""

from __future__ import annotations

from typing import Any

from k3code import confio
from k3code.commands import CommandDef
from k3code.gamify.service import LEVELS, Gamify
from k3code.paths import user_config_path

USAGE = "Usage: /vibe [on|off|level off|gentle|full|stats|achievements|focus [start [min]|stop]]"


def _persist(path: str, value: Any) -> None:
    cfg = user_config_path()
    data = confio.read_yaml(cfg)
    confio.set_path(data, path, value)
    confio.write_yaml(cfg, data, backup=False)


def _bar(done: int, total: int) -> str:
    n = round(10 * done / total) if total else 0
    return "[" + "#" * n + "." * (10 - n) + f"] {done}/{total}"


def format_stats(snap: dict[str, Any]) -> str:
    st = snap["streak"]
    lines = [
        f"Vibe: {snap['level']}  |  level {snap['level_num']}  {_bar(snap['xp_into_level'], snap['xp_for_next'])} XP",
        f"Days active: {st['days']} (best {st['best']})"
        + ("  - paused, picks up when you are back" if st["paused"] else ""),
    ]
    if snap["micro"]:
        lines.append("Quick wins today:")
        lines += [f"  {'x' if g['done'] else ' '} {g['title']} ({g['progress']}/{g['target']})" for g in snap["micro"]]
    if snap["focus"]:
        f = snap["focus"]
        lines.append(
            f"Focus: {f['elapsed_min']}/{f['minutes']} min, next check-in in {f['next_checkin_in_s'] // 60 + 1} min"
        )
    got = sum(1 for a in snap["achievements"] if a["unlocked_at"])
    lines.append(f"Achievements: {got}/{len(snap['achievements'])} (/vibe achievements)")
    return "\n".join(lines)


def format_achievements(snap: dict[str, Any]) -> str:
    return "\n".join(f"{'x' if a['unlocked_at'] else ' '} {a['title']}: {a['desc']}" for a in snap["achievements"])


class VibeCommand(CommandDef):
    headless = True
    needs_server = False

    def __init__(self) -> None:
        super().__init__(name="vibe", help="Gamification: /vibe [on|off|level X|stats|achievements|focus]")

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        cfg = ctx.config.gamify
        game = Gamify(lambda: ctx.config.gamify, lambda _p, _s: None)
        words = arg.lower().split()
        head = words[0] if words else "stats"
        if head in ("on", "off") or (head == "level" and len(words) > 1):
            level = words[1] if head == "level" else "gentle" if head == "on" else "off"
            if level not in LEVELS:
                return _msg(f"Unknown level {level!r}. {USAGE}")
            if head == "on" and cfg.level != "off":
                return _msg(f"Vibe is already {cfg.level}.")
            cfg.level = level
            _persist("gamify.level", level)
            return _msg(f"Vibe level: {level}.")
        if head == "stats":
            return _msg(format_stats(game.snapshot()))
        if head == "achievements":
            return _msg(format_achievements(game.snapshot()))
        if head == "focus":
            action = words[1] if len(words) > 1 else "start"
            if action not in ("start", "stop"):
                return _msg(USAGE)
            mins = next((int(w) for w in words[2:] if w.isdigit()), 25)
            return _msg(game.focus(action, max(1, min(mins, 180))))
        return _msg(USAGE)


def _msg(text: str) -> dict[str, Any]:
    return {"type": "message", "message": text}
