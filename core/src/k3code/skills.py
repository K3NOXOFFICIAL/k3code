"""Skills: directories with a ``SKILL.md`` (frontmatter ``name`` + ``description``)."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path

import yaml

from k3code.paths import home

_FM = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.S)
MAX_DEPTH = 4
PROMPT_LIMIT = 30  # skills named in the system prompt; the rest are reachable via the skill tool
BUNDLED_SKILLS = Path(__file__).parent / "defaults" / "skills"  # shipped with k3code; every other root wins


@dataclass
class Skill:
    name: str
    description: str
    path: Path

    #: The most of one SKILL.md the skill tool answers with: an uncapped skill file lands whole in the prompt.
    MAX_TEXT_CHARS = 8000

    def text(self) -> str:
        text = self.path.read_text(encoding="utf-8", errors="replace")
        if len(text) <= self.MAX_TEXT_CHARS:
            return text
        return text[: self.MAX_TEXT_CHARS] + f"\n…[{len(text) - self.MAX_TEXT_CHARS} more chars in {self.path}]"


def parse_frontmatter(text: str) -> dict[str, str]:
    m = _FM.match(text)
    if not m:
        return {}
    try:
        data = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


#: Skill directories a project may ship besides ``.k3code/skills``: Claude Code's and the cross-agent convention.
PROJECT_SKILL_DIRS = (".k3code/skills", ".claude/skills", ".agents/skills")


def claude_user_skills() -> Path:
    return Path.home() / ".claude" / "skills"


def import_claude_enabled() -> bool:
    """``skills.import_claude`` (default true) from the user's config: also load ``~/.claude/skills``."""
    from k3code.config import load_user_section

    section = load_user_section("skills")
    value = section.get("import_claude", True) if isinstance(section, dict) else True
    return value is not False


def skill_roots(cwd: str | Path, extra: list[str] | None = None) -> list[Path]:
    """The user's skills (``$K3CODE_HOME/skills``, then ``~/.claude/skills`` unless ``skills.import_claude`` is
    false), the project's (only once the project is trusted, see k3code.trust), then config roots, then the skills
    bundled with k3code (``BUNDLED_SKILLS``)."""
    from k3code import trust

    user = [home() / "skills", *([claude_user_skills()] if import_claude_enabled() else [])]
    project = [Path(cwd) / d for d in PROJECT_SKILL_DIRS] if trust.content_allowed(cwd) else []
    roots, seen = [], set()
    for r in (*user, *project, *(Path(r).expanduser() for r in extra or []), BUNDLED_SKILLS):
        key = r.resolve() if r.is_dir() else None
        if key is not None and key not in seen:
            seen.add(key)
            roots.append(r)
    return roots


def find_markers(root: Path) -> list[Path]:
    found: list[Path] = []
    stack = [(root, 0)]
    while stack:
        d, depth = stack.pop()
        marker = d / "SKILL.md"
        if marker.is_file():
            found.append(marker)
            continue
        if depth >= MAX_DEPTH:
            continue
        try:
            kids = [c for c in sorted(d.iterdir()) if c.is_dir() and not c.name.startswith((".", "_"))]
            stack.extend((c, depth + 1) for c in kids)
        except OSError:
            continue
    return sorted(found)


#: root → (signature of its SKILL.md files, the skills parsed from them). discover() runs on every prompt build and
#: at every turn end; with the cache a root is only walked (directory listings and stats), not read and parsed again.
#: Capped: the gateway is long-lived, so one entry per distinct cwd/session root would grow forever.
_CACHE_MAX = 256
_CACHE: dict[Path, tuple[tuple[tuple[str, int, int], ...], list[Skill]]] = {}

#: #496: root → (the cached marker list, its stamp). The walk itself (find_markers: every directory listing and
#: stat under the root) is the per-keystroke cost — the slash-completion path calls discover() for every prefix
#: query — so the walk is cached too and only redone when the root's mtime or its skill count changed.
#: The stamp is cheap (one stat + one count of the cached list); a wrong answer only delays a new skill by
#: one call, and a file edit never changes the root's mtime (an edit changes a SKILL.md's own mtime, which the
#: signature above catches on the next walk).
_WALK_MAX = 256
_WALK_CACHE: dict[Path, tuple[tuple[float, int], list[Path]]] = {}


def _walk(root: Path) -> list[Path]:
    """The root's SKILL.md markers, cached per root with a cheap stamp check (#496).

    The stamp is the root's mtime and the marker count of the cached walk: a skill added or removed changes the
    root's own mtime, so the stamp catches it with one stat; a wrong answer only delays a new skill by one call.
    """
    hit = _WALK_CACHE.get(root)
    try:
        stamp = (root.stat().st_mtime, len(hit[1]) if hit is not None else 0)
    except OSError:
        stamp = (-1.0, len(hit[1]) if hit is not None else 0)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    markers = find_markers(root)
    _WALK_CACHE[root] = ((stamp[0], len(markers)), markers)
    while len(_WALK_CACHE) > _WALK_MAX:
        _WALK_CACHE.pop(next(iter(_WALK_CACHE)))
    return markers


def _signature(markers: list[Path]) -> tuple[tuple[str, int, int], ...]:
    """Each SKILL.md with its mtime and size: an edit in place changes the file's mtime but not its directory's."""
    sig = []
    for m in markers:
        try:
            st = m.stat()
            sig.append((str(m), st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append((str(m), -1, -1))
    return tuple(sig)


def _root_skills(root: Path) -> list[Skill]:
    markers = _walk(root)  # #496: the walk itself is cached, not just the parse
    sig = _signature(markers)
    hit = _CACHE.get(root)
    if hit is not None and hit[0] == sig:
        return hit[1]
    found: list[Skill] = []
    for marker in markers:
        try:
            head = marker.read_text(encoding="utf-8", errors="replace")[:4000]
        except OSError:
            continue
        fm = parse_frontmatter(head)
        name = fm.get("name") or marker.parent.name
        found.append(Skill(name, " ".join(fm.get("description", "").split()), marker))
    _CACHE[root] = (sig, found)
    while len(_CACHE) > _CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)))
    return found


def discover(cwd: str | Path, extra_roots: list[str] | None = None) -> list[Skill]:
    """All skills; earlier roots win on a name clash (user < project < config roots by order given)."""
    seen: dict[str, Skill] = {}
    for root in skill_roots(cwd, extra_roots):
        for skill in _root_skills(root):
            seen.setdefault(skill.name, skill)
    return sorted(seen.values(), key=lambda s: s.name)


def find_skill(name: str, cwd: str | Path, extra_roots: list[str] | None = None) -> Skill | None:
    for s in discover(cwd, extra_roots):
        if s.name == name:
            return s
    return None


def search(query: str, cwd: str | Path, extra_roots: list[str] | None = None, limit: int = 10) -> list[Skill]:
    words = [w for w in re.split(r"\W+", query.lower()) if w]
    scored = []
    for s in discover(cwd, extra_roots):
        hay = f"{s.name} {s.description}".lower()
        score = sum(hay.count(w) + (3 if w in s.name.lower() else 0) for w in words)
        if score:
            scored.append((score, s))
    scored.sort(key=lambda t: (-t[0], t[1].name))
    return [s for _, s in scored[:limit]]


RECENT_USE_DAYS = 30


def rank_skills(skills: list[Skill], cwd: str | Path, *, now: float | None = None) -> list[Skill]:
    """The skills worth naming here, best first: those that fit the project's detected stacks (or that the user pinned
    for it), then those used successfully in the last RECENT_USE_DAYS days (curator usage), each by name. The others are
    left out. Coarse on purpose: a use changes nothing unless it crosses one of these lines, so the prompt stays
    cache-stable."""

    from k3code.learning import projectstate, recipes
    from k3code.learning.curator import load_usage

    state = projectstate.load(cwd)
    keywords = recipes.keywords_for({str(s.get("id")) for s in state.get("stacks") or [] if isinstance(s, dict)})
    pinned = set((state.get("accepted") or {}).get("skills") or [])
    usage = load_usage()
    cutoff = (now if now is not None else time.time()) - RECENT_USE_DAYS * 86400

    def recent_ok(name: str) -> bool:
        u = usage.get(name) if isinstance(usage, dict) else None
        if not isinstance(u, dict):
            return False
        ok = int(u.get("uses") or 0) - int(u.get("failures") or 0) > 0
        return ok and float(u.get("last_used") or 0) >= cutoff

    def fits(s: Skill) -> bool:
        return s.name in pinned or (bool(keywords) and recipes.skill_score(s.name, s.description, keywords) >= 2)

    worth = [(not fits(s), s.name, s) for s in skills if fits(s) or recent_ok(s.name)]
    return [s for _, _, s in sorted(worth, key=lambda t: t[:2])]


def skills_prompt(
    cwd: str | Path, extra_roots: list[str] | None = None, limit: int = PROMPT_LIMIT, *, now: float | None = None
) -> str:
    """Names + descriptions only; full text is loaded on demand via the ``skill`` tool.

    With more than ``limit`` skills, only those that :func:`rank_skills` finds worth naming (its recent-use cutoff
    counted back from ``now``) are named, at most ``limit``: a filler picked by the alphabet costs tokens on every
    request and says nothing about the task. The named ones are listed by name, so the section changes only when the
    chosen set does."""
    skills = discover(cwd, extra_roots)
    if not skills:
        return ""
    lines = ["## Skills", "", "Load a skill's full instructions with the `skill` tool (`name`, or `query` to search)."]
    chosen = sorted(rank_skills(skills, cwd, now=now)[:limit] if len(skills) > limit else skills, key=lambda s: s.name)
    for s in chosen:
        desc = s.description if len(s.description) <= 90 else s.description[:87] + "..."
        lines.append(f"- {s.name}: {desc}")
    if len(skills) > len(chosen):
        lines.append(f"- …and {len(skills) - len(chosen)} more; use `skill` with a `query` to find them.")
    return "\n".join(lines)
