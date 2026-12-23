# Design ported from hermes-agent agent/curator.py (MIT): idle-time skill curation (usage tracking, stale marking,
# duplicate detection) that proposes rather than deletes. Re-implemented on k3code's skill layout.
"""Skills curator: track usage, mark stale skills, dedup, propose merges."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from k3code.autonomy.proposals import Proposal, ProposalStore, dedup_key
from k3code.learning.ranking import jaccard, tokens
from k3code.paths import ensure_private_dir, home, private_file
from k3code.skills import parse_frontmatter

DUP_THRESHOLD = 0.7
#: A draft younger than this is never pruned (a crash leftover, or the "draft kept at" of an accepted card, can still
#: be wanted for a few days).
DRAFT_GRACE = 7 * 86400.0


def skills_dir() -> Path:
    return home() / "skills"


def drafts_dir(root: Path | None = None) -> Path:
    return (root or skills_dir()) / "_drafts"


def skill_body(text: str) -> str:
    """The markdown below a SKILL.md's frontmatter."""
    m = re.match(r"---\n.*?\n---\n(.*)", text, re.S)
    return m.group(1) if m else text


def draft_text(payload: dict[str, Any]) -> str | None:
    """The SKILL.md a "save" card would move into the skills, or None when the draft is gone."""
    try:
        return Path(payload["draft"]).read_text(encoding="utf-8")
    except (KeyError, OSError):
        return None


def discard_draft(payload: dict[str, Any], root: Path | None = None) -> bool:
    """Delete the draft of a dismissed "save" card; True if it was there. Only a real directory directly under
    ``_drafts`` goes, whatever the payload says."""
    if payload.get("op") != "save" or not payload.get("draft"):
        return False
    d = Path(payload["draft"]).parent
    if d.is_symlink() or not d.is_dir() or d.parent.resolve() != drafts_dir(root).resolve():
        return False
    shutil.rmtree(d, ignore_errors=True)
    return True


def prune_drafts(store: ProposalStore, now: float, root: Path | None = None, grace: float = DRAFT_GRACE) -> list[str]:
    """Delete the drafts no pending card is waiting on (a dismissed or accepted card, a crash, an older version left
    them); returns their names. A draft younger than ``grace`` stays."""
    base = drafts_dir(root)
    if not base.is_dir():
        return []
    wanted = {
        Path(p.payload["draft"]).parent.resolve()
        for p in store.all()
        if p.kind == "skill" and p.status == "pending" and p.payload.get("op") == "save" and p.payload.get("draft")
    }
    pruned = []
    for d in sorted(base.iterdir()):
        if d.is_symlink() or not d.is_dir() or d.resolve() in wanted:
            continue
        md = d / "SKILL.md"
        if now - max(d.stat().st_mtime, md.stat().st_mtime if md.is_file() else 0.0) > grace:
            shutil.rmtree(d, ignore_errors=True)
            pruned.append(d.name)
    return pruned


def _usage_path(root: Path | None = None) -> Path:
    return (root or skills_dir()) / ".usage.json"


def load_usage(root: Path | None = None) -> dict[str, dict[str, Any]]:
    try:
        return json.loads(_usage_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def record_use(name: str, *, ok: bool = True, clock: Callable[[], float] = time.time) -> None:
    data = load_usage()
    e = data.setdefault(name, {"uses": 0, "failures": 0, "last_used": 0.0})
    e["uses"] += 1
    e["failures"] += 0 if ok else 1
    e["last_used"] = clock()
    path = _usage_path()
    # temp file + rename: a crash (or a second process) mid-write left a truncated file, which load_usage then read
    # as empty and the next write made every count start over
    tmp = private_file(path.with_name(f"{path.name}.{os.getpid()}.tmp"))  # 0600; a missing skills/ is made 0700
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def list_skills(root: Path | None = None) -> list[dict[str, Any]]:
    root = root or skills_dir()
    out = []
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        md = d / "SKILL.md"
        if d.is_dir() and not d.name.startswith((".", "_")) and md.is_file():
            text = md.read_text(encoding="utf-8", errors="replace")
            fm = parse_frontmatter(text[:4000])
            out.append(
                {
                    "name": fm.get("name") or d.name,
                    "dir": d,
                    "desc": fm.get("description", ""),
                    "text": text,
                    "mtime": md.stat().st_mtime,
                }
            )
    return out


def find_stale(
    skills: list[dict[str, Any]], usage: dict[str, dict[str, Any]], now: float, days: int = 30
) -> list[tuple[str, str]]:
    stale = []
    for s in skills:
        u = usage.get(s["name"], {})
        last = u.get("last_used") or s["mtime"]
        if u.get("failures", 0) >= 2 and u["failures"] >= u.get("uses", 0) / 2:
            stale.append((s["name"], f"failed {u['failures']}× of {u.get('uses', 0)} uses"))
        elif now - last > days * 86400:
            stale.append((s["name"], f"unused for {int((now - last) / 86400)} days"))
    return stale


def find_duplicates(skills: list[dict[str, Any]]) -> list[tuple[str, str, float]]:
    pairs = []
    for i, a in enumerate(skills):
        for b in skills[i + 1 :]:
            sim = jaccard(
                tokens(a["name"] + " " + a["desc"] + " " + a["text"][:1500]),
                tokens(b["name"] + " " + b["desc"] + " " + b["text"][:1500]),
            )
            if sim >= DUP_THRESHOLD:
                pairs.append((a["name"], b["name"], round(sim, 2)))
    return pairs


def curate(
    store: ProposalStore, *, now: float | None = None, stale_days: int = 30, root: Path | None = None
) -> dict[str, Any]:
    """Mark stale skills (``.curator.json``) and propose merges for duplicates. Never deletes a skill; it does prune
    the drafts nobody is waiting on."""
    now = time.time() if now is None else now
    root = root or skills_dir()
    skills = list_skills(root)
    usage = load_usage(root)
    stale = find_stale(skills, usage, now, stale_days)
    marks = {name: {"state": "stale", "reason": why, "at": now} for name, why in stale}
    if root.is_dir():
        private_file(root / ".curator.json").write_text(json.dumps(marks, indent=1), encoding="utf-8")
    # a skill is listed by its frontmatter name, but it is archived by the directory it lives in
    dirs = {s["name"]: s["dir"].name for s in skills}
    proposals: list[Proposal] = []
    for keep, drop, sim in find_duplicates(skills):
        p = store.add(
            "skill",
            f"Skills '{keep}' and '{drop}' overlap ({int(sim * 100)}%) → merge (archive '{drop}')?",
            f"archive skill {drop}",
            payload={"op": "merge", "keep": keep, "drop": drop, "dir": dirs[drop], "similarity": sim},
            key=dedup_key("skill", f"merge {keep} {drop}"),
        )
        if p:
            proposals.append(p)
    for name, why in stale:
        p = store.add(
            "skill",
            f"Skill '{name}' looks stale ({why}) → archive it?",
            f"archive skill {name}",
            payload={"op": "archive", "drop": name, "dir": dirs[name]},
            key=dedup_key("skill", f"stale {name}"),
        )
        if p:
            proposals.append(p)
    return {"stale": stale, "proposals": proposals, "pruned": prune_drafts(store, now, root)}


def _skill_dir(root: Path, name: str) -> Path | None:
    """``root/<name>`` when ``name`` is a skill directory that sits directly in ``root``, else None.

    ``list_skills`` skips ``.`` and ``_`` entries (``_archive``, ``_drafts``), so they are never a skill to archive.
    """
    src = root / name
    if not name or name.startswith((".", "_")) or src.parent.resolve() != root.resolve():
        return None
    return src if src.is_dir() else None


def apply(payload: dict[str, Any], root: Path | None = None) -> str:
    root = root or skills_dir()
    op = payload.get("op")
    if op == "save":
        src = Path(payload["draft"])
        dest = root / payload["name"]
        if dest.exists():
            return f"skill {payload['name']} already exists; draft kept at {src}"
        shutil.move(str(src.parent), str(dest))
        return f"skill saved to {dest}"
    if op in ("merge", "archive"):
        # `dir` is the directory name; a proposal queued before it existed only has the frontmatter name in `drop`
        name = str(payload.get("dir") or payload["drop"])
        src = _skill_dir(root, name)
        if src is None:
            return f"skill {payload['drop']} not found"
        dest = root / "_archive" / name
        ensure_private_dir(dest.parent)  # the skills directory is private state (issue #163)
        shutil.move(str(src), str(dest))
        return f"archived {payload['drop']} → {dest}"
    return "noted"
