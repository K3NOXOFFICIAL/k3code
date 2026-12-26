"""/review [all|staged|unstaged|<base>..HEAD|<path>]: model-driven review of a diff or file as a sub-turn."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from k3code.artifacts import write_artifact_file
from k3code.commands import CommandDef
from k3code.commands._util import reply, session_cwd, split_args
from k3code.commands.menu import Action, Choice, Menu, MenuState, NothingToChoose, Step
from k3code.commands.ultra_cmd import JobSpec, start_spec
from k3code.goals import _extract_json_object
from k3code.reliability.sandbox import child_env

RUBRIC_PATH = Path(__file__).resolve().parent.parent / "prompts" / "review_rubric.md"
MAX_INPUT_CHARS = 120_000
_SEVERITIES = ("P0", "P1", "P2", "P3")


async def _git(cwd: Path, *args: str) -> tuple[int, str]:
    """git without a terminal; (returncode, text). On a zero exit the text is stdout alone, so a value the caller
    parses (a diff, whether this is a repository) is never polluted by a warning git prints on stderr; on a non-zero
    exit the text is stderr (or stdout when stderr is empty), so an error message keeps its detail."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_env(),  # no provider keys, no daemon socket: the TUI's stdio gateway still has them
    )
    out, err = await proc.communicate()
    rc = proc.returncode or 0
    stdout = out.decode(errors="replace")
    stderr = err.decode(errors="replace")
    return rc, (stderr or stdout) if rc != 0 else stdout


async def collect_target(cwd: Path, target: str) -> tuple[str, str]:
    """``(description, text)`` to review; raises ValueError with a user-facing message."""
    rc, out = await _git(cwd, "rev-parse", "--is-inside-work-tree")
    in_repo = rc == 0 and out.strip() == "true"
    path = (cwd / target).expanduser() if target else None
    if target in ("", "all"):
        if not in_repo:
            raise ValueError("Not a git repository; give /review a file or directory path.")
        rc, staged = await _git(cwd, "diff", "--cached")
        rc, unstaged = await _git(cwd, "diff")
        text = ""
        if staged.strip():
            text += "# Staged changes\n" + staged
        if unstaged.strip():
            text += "\n# Unstaged changes\n" + unstaged
        if not text.strip():
            raise ValueError("Nothing to review: no staged or unstaged changes.")
        return "staged + unstaged changes", text
    if target == "staged":
        _, text = await _git(cwd, "diff", "--cached")
        desc = "staged changes"
    elif target == "unstaged":
        _, text = await _git(cwd, "diff")
        desc = "unstaged changes"
    elif ".." in target and not (path and path.exists()):
        if not in_repo:
            raise ValueError("Not a git repository.")
        rc, text = await _git(cwd, "diff", target)
        if rc != 0:
            raise ValueError(f"git diff {target} failed: {text.strip()[:200]}")
        desc = f"diff {target}"
    elif path is not None and path.is_file():
        body = path.read_text(encoding="utf-8", errors="replace")
        numbered = "\n".join(f"{i}: {line}" for i, line in enumerate(body.splitlines(), 1))
        return f"file {target}", f"# File {target} (line-numbered)\n{numbered}"
    elif path is not None and path.is_dir():
        if not in_repo:
            raise ValueError("Directory review needs a git repository (reviews its changes against HEAD).")
        _, text = await _git(cwd, "diff", "HEAD", "--", str(path))
        desc = f"changes under {target}"
    else:
        raise ValueError(f"Not a review target: {target!r} (all | staged | unstaged | <base>..HEAD | <path>)")
    if not text.strip():
        raise ValueError(f"Nothing to review: no {desc}.")
    return desc, text


def parse_findings(raw: str) -> dict[str, Any]:
    data = _extract_json_object(raw) or _loose_json(raw)
    if data is None:
        raise ValueError(f"reviewer did not return JSON: {raw[:200]!r}")
    findings = []
    for f in data.get("findings") or []:
        if not isinstance(f, dict):
            continue
        sev = str(f.get("severity") or "P3").upper()
        try:
            line = int(f.get("line") or 0)
        except (TypeError, ValueError):
            line = 0
        findings.append(
            {
                "severity": sev if sev in _SEVERITIES else "P3",
                "file": str(f.get("file") or ""),
                "line": line,
                "issue": str(f.get("issue") or "").strip(),
                "suggestion": str(f.get("suggestion") or "").strip(),
            }
        )
    findings.sort(key=lambda f: (f["severity"], f["file"], f["line"]))
    return {
        "findings": findings,
        "overall": str(data.get("overall") or ""),
        "summary": str(data.get("summary") or ""),
    }


def _loose_json(raw: str) -> dict[str, Any] | None:
    """The review object is nested, so the flat ``{...}`` fallback in goals fails; try first-to-last brace."""
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(raw[start : end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def render_findings(result: dict[str, Any], desc: str) -> str:
    fs = result["findings"]
    lines = [f"Review of {desc}: {len(fs)} finding(s)" + (f" — {result['overall']}" if result["overall"] else "")]
    for f in fs:
        loc = f"{f['file']}:{f['line']}" if f["line"] else f["file"]
        lines.append(f"\n[{f['severity']}] {loc}\n  issue: {f['issue']}\n  suggestion: {f['suggestion']}")
    if result["summary"]:
        lines.append(f"\n{result['summary']}")
    return "\n".join(lines)


async def _default_branch(cwd: Path, names: list[str]) -> str | None:
    """origin's default branch when it exists locally, else ``main`` or ``master``."""
    rc, out = await _git(cwd, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    guess = out.strip().removeprefix("origin/") if rc == 0 else ""
    return next((n for n in (guess, "main", "master") if n in names), None)


async def _bases(state: MenuState) -> list[Choice]:
    """The default branch first, then the other local branches, the last used first."""
    cwd = session_cwd(state.ctx, state.session_id)
    fmt = "--format=%(HEAD)%(refname:short)"
    rc, out = await _git(cwd, "for-each-ref", "--sort=-committerdate", fmt, "refs/heads")
    if rc != 0:
        raise NothingToChoose("Not a git repository.")
    names = [line[1:] for line in out.splitlines() if line.startswith(" ")]  # "*" marks the current branch
    default = await _default_branch(cwd, names)
    names = ([default] if default else []) + [n for n in names[:20] if n != default]
    # three dots: what this branch added since it left the base, not a tip-to-tip diff
    return [Choice(n, (f"{n}...HEAD",)) for n in names]


def _check_range(text: str) -> None:
    if ".." not in text or text.startswith("-"):
        raise NothingToChoose(f"{text}: type a range such as main..HEAD.")


def _check_path(text: str) -> None:
    """A typed path is never one of the words, a flag for git or a range."""
    if text in ("all", "staged", "unstaged") or text.startswith("-"):
        raise NothingToChoose(f"{text}: for a path of that name, type ./{text}.")
    if ".." in text and ".." not in Path(text).parts:
        raise NothingToChoose(f"{text}: that is a range, not a path.")


MENU = Menu(
    "What should be reviewed?",
    (
        Action("All changes", ("all",), "staged and unstaged"),
        Action("Staged", ("staged",), "only what is staged"),
        Action("Unstaged", ("unstaged",), "only what is not staged"),
        Action(
            "Since a base",
            (),
            "the commits since a branch",
            (
                (
                    Step(
                        "Base", "Since which branch? (or type a range: main..HEAD)", _bases, text=(), check=_check_range
                    ),
                ),
            ),
        ),
        Action(
            "Path",
            (),
            "a file, or the changes in a directory",
            ((Step("Path", "Which file or directory?", text=(), check=_check_path),),),
        ),
    ),
)


class ReviewCommand(CommandDef):
    menu = MENU

    def __init__(self) -> None:
        super().__init__(
            name="review",
            help="Review changes with the main model: /review [all|staged|unstaged|<base>..HEAD|<path>]",
        )

    async def prepare(self, ctx: Any, live: Any, arg: str, *, context: str = "") -> JobSpec | dict[str, Any]:
        args = split_args(arg)
        session_id = live.session_id if live is not None else None
        cwd = session_cwd(ctx, session_id)
        try:
            desc, text = await collect_target(cwd, args[0] if args else "")
        except ValueError as e:
            return reply(str(e))  # nothing to review / bad target: costs nothing, no job
        truncated = len(text) > MAX_INPUT_CHARS
        if truncated:
            text = text[:MAX_INPUT_CHARS] + "\n…(truncated)"
        rubric = RUBRIC_PATH.read_text(encoding="utf-8")
        model = live.stored.model if live is not None and live.stored.model else None
        user = f"Review the following {desc}.\n\n{text}"
        if context:
            user = f"{user}\n\nAdditional context:\n{context}"

        async def job() -> str:
            raw = await ctx.oneshot(rubric, user, model_key=model, max_tokens=4096, session_id=session_id or "")
            try:
                result = parse_findings(raw)
            except ValueError as e:
                return f"Review failed: {e}"
            out = render_findings(result, desc) + ("\n(input truncated)" if truncated else "")
            home = getattr(ctx, "_home", None)
            if home is not None and getattr(ctx, "artifacts", None) is not None:
                write_artifact_file(
                    ctx, "review", home() / "artifacts" / "review", f"review {desc}", out, session=session_id or ""
                )
            return out

        return JobSpec(
            f"/review {desc}",
            job,
            f"Reviewing {desc} with the main model…",
        )

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        live = ctx.sessions.get(session_id) if session_id else None
        if live is None:
            return reply("No active session.")
        return start_spec(ctx, live, await self.prepare(ctx, live, arg))
