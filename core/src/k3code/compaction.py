"""What survives a compaction without a model's help.

A summary is lossy, and a summary of a summary is lossier. So the parts that must not drift are kept outside the
model's hands:

* the user's own words (the first task statement is the anchor, later messages go into a verbatim block that later
  compactions extend and never re-summarise),
* a state block the controller builds from its own records (goal, background jobs, context budget),
* the full folded messages, written to ``$K3CODE_HOME/compaction/<session>/`` with a reference in the summary,
* tool results over a size limit, stored whole on disk and replaced by a head+tail excerpt with a reference.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from k3code import paths

logger = logging.getLogger(__name__)

#: Opens the block of the user's messages, kept verbatim across compactions.
USER_WORDS_PREFIX = "[user messages, verbatim: never summarised]\n"
#: Opens the block the controller builds from its own state at compaction time.
STATE_PREFIX = "[session state at compaction, from the controller]\n"
ENTRY_SEPARATOR = "\n<<user-message>>\n"
#: One user message in the verbatim block is cut to this many characters.
USER_WORD_CHARS = 1_000
#: The verbatim block is at most this many characters: the oldest messages go first (they stay in the archive).
USER_WORDS_BUDGET = 4_000
#: Fewer messages than this to fold is not worth a model call (and is how a compaction would repeat itself).
MIN_FOLD_MESSAGES = 4
#: An automatic compaction waits for this many new messages after the last one.
MIN_NEW_MESSAGES = 6
#: A tool result longer than this is stored whole on disk; the transcript keeps its head+tail and a reference.
OFFLOAD_RESULT_CHARS = 50_000
#: ...and these tools are exempt: ``read`` re-reads the file, and its results carry their own budget.
OFFLOAD_EXEMPT_TOOLS = frozenset({"read"})
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def archive_dir(session_id: str) -> Path:
    """``$K3CODE_HOME/compaction/<session>`` (read at call time, never cached)."""
    return paths.home() / "compaction" / (_SAFE.sub("_", session_id or "") or "session")


def _write_private(path: Path, text: str) -> None:
    paths.ensure_private_dir(path.parent)
    paths.private_file(path)
    path.write_text(text, encoding="utf-8")


def archive_messages(directory: Path, messages: list[dict[str, Any]]) -> str | None:
    """Write the folded messages whole (one JSON object per line); the path, or None when it cannot be written."""
    path = directory / f"{time.time_ns() // 1_000_000}-{len(messages)}.jsonl"
    try:
        _write_private(path, "".join(json.dumps(m, ensure_ascii=False, default=str) + "\n" for m in messages))
    except OSError:
        logger.warning("could not archive the compacted messages", exc_info=True)
        return None
    return str(path)


def is_handoff(content: Any) -> bool:
    """A message a compaction wrote (summary, verbatim block, state block), not something the user said."""
    from k3code.session_ai import SUMMARY_PREFIX

    text = str(content or "")
    return text.startswith((SUMMARY_PREFIX, USER_WORDS_PREFIX, STATE_PREFIX))


def parse_user_words(content: str) -> list[str]:
    body = content[len(USER_WORDS_PREFIX) :] if content.startswith(USER_WORDS_PREFIX) else content
    return [e for e in body.split(ENTRY_SEPARATOR) if e.strip()]


def merge_user_words(earlier: list[str], new: list[str]) -> tuple[list[str], int]:
    """``earlier`` then ``new``, each cut to USER_WORD_CHARS, newest kept when over USER_WORDS_BUDGET.

    Returns (entries, dropped): ``dropped`` older entries no longer fit (the archive still holds them)."""
    entries = [e[:USER_WORD_CHARS] for e in [*earlier, *new]]
    kept: list[str] = []
    used = 0
    for entry in reversed(entries):
        if used + len(entry) > USER_WORDS_BUDGET and kept:
            break
        kept.append(entry)
        used += len(entry)
    kept.reverse()
    return kept, len(entries) - len(kept)


def build_user_words(entries: list[str], dropped: int = 0, ref: str | None = None) -> str:
    note = ""
    if dropped:
        note = f"[{dropped} older user messages no longer fit here" + (f"; full text in {ref}]\n" if ref else "]\n")
    return USER_WORDS_PREFIX + note + ENTRY_SEPARATOR.join(entries)


def build_state_block(*, goal: dict[str, Any] | None, jobs: list[dict[str, Any]], budget: dict[str, Any]) -> str:
    """The controller's own account of the session: not asked of a model, so it cannot drift."""
    lines: list[str] = []
    if goal and goal.get("goal"):
        lines.append(f"goal: {goal['goal']} ({goal.get('status', 'active')}, {goal.get('turns', '')})".rstrip(" ,("))
        if goal.get("last_reason"):
            lines.append(f"last verdict: {goal.get('last_verdict') or '-'}: {goal['last_reason']}")
        for command in goal.get("gates") or []:
            lines.append(f"gate: {command}")
    else:
        lines.append("goal: none set")
    running = [j for j in jobs if j.get("running")]
    if running:
        lines.append(f"active background jobs ({len(running)}):")
        lines.extend(f"- {j.get('job_id', '?')}: {str(j.get('command', ''))[:200]}" for j in running)
    else:
        lines.append("active background jobs: none")
    lines.append(
        f"context budget: about {budget.get('tokens', 0)} tokens in the request before compaction, "
        f"compaction starts at {budget.get('threshold', 0)}, the model's window is {budget.get('window', 0)}"
    )
    return STATE_PREFIX + "\n".join(lines)


def offload_tool_result(session_id: str, call_id: str, name: str | None, text: Any, limit: int | None = None) -> Any:
    """``text`` unchanged when it fits; otherwise its head+tail plus where the whole result was written.

    Never raises: a result that cannot be written stays as it is (the stored-result cap still applies)."""
    from k3code.tools import clip_head_tail

    limit = limit or OFFLOAD_RESULT_CHARS
    if not session_id or not isinstance(text, str) or len(text) <= limit or (name or "") in OFFLOAD_EXEMPT_TOOLS:
        return text
    path = (
        archive_dir(session_id) / "results" / f"{_SAFE.sub('_', call_id or 'call')}-{time.time_ns() // 1_000_000}.txt"
    )
    try:
        _write_private(path, text)
    except OSError:
        logger.warning("could not store a large tool result", exc_info=True)
        return text
    excerpt = clip_head_tail(text, min(limit, 12_000), "the whole result is in the file named below")
    return f"{excerpt}\n[full {name or 'tool'} result, {len(text)} chars, stored at {path}]"
