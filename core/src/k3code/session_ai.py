"""Side calls about a session's own history — titles and compaction — via :class:`ModelCaller`.

Both run on the ``title`` / ``compaction`` task kinds (cheap tier by default), never on the turn router.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from k3code import compaction
from k3code.autonomy.advisor import SUMMARY_SYSTEM, transcript_text
from k3code.providers.types import TYPED_KEY, Message, is_continuation, is_harness_text, is_late_result, typed_text
from k3code.routing.tiers import TaskKind

logger = logging.getLogger(__name__)

TITLE_SYSTEM = (
    "Name this coding session. Do not do the task, do not answer it: only name it.\n"
    "Reply with one line, the title only, in ALL CAPS, in exactly this form:\n"
    "PROJECT - TYPE: WHAT CHANGED\n"
    "TYPE is one word such as FEAT, ADD, FIX or CRIT. WHAT CHANGED is a few words.\n"
    "Example: K3BOT - FEAT: WORKSPACE"
)
SUMMARY_PREFIX = "[summary of earlier conversation]\n"
#: What the summary model reads of the folded part: this many characters (the head and the tail, the middle is cut)
COMPACT_INPUT_CHARS = 60_000
#: Of those, the head: the start of the conversation holds the task statement.
COMPACT_HEAD_CHARS = 8_000
#: The first task statement is kept verbatim (up to this many characters) so it survives any number of compactions.
TASK_ANCHOR_CHARS = 12_000


def clean_title(raw: str) -> str:
    line = (raw or "").strip().splitlines()[0] if (raw or "").strip() else ""
    return line.strip(" \t\"'`*#.").upper()[:80]


async def make_title(caller: Any, first_message: str, *, session_id: str = "", project: str = "") -> str:
    """A short title for a new session; "" when the model fails (titles are best-effort)."""
    system = TITLE_SYSTEM
    if project:  # the first message rarely names it
        system += f"\nThe project folder is `{project}`: use it as PROJECT unless the request names another project."
    try:
        res = await caller.complete(
            TaskKind.TITLE,
            [Message(role="system", content=system), Message(role="user", content=first_message[:2000])],
            session_id=session_id,
            max_tokens=48,  # all-caps words take more tokens
            timeout=20,
        )
    except Exception:  # noqa: BLE001
        logger.debug("title generation failed", exc_info=True)
        return ""
    return clean_title(res.text)


#: Tool results unconditionally kept across a compaction boundary (mirrors context_budget.ELIDE_KEEP_CALLS).
COMPACT_KEEP_TOOL_RESULTS = 6


def split_for_compaction(messages: list[dict[str, Any]], keep: int = 6) -> int:
    """Index where the kept tail starts: the latest user turn boundary at or before ``len - keep``.

    Cutting only at a user message keeps assistant tool calls together with their tool results. A late result is not
    one: a tail that starts inside a turn makes /undo take the kept user words for that turn's prompt. A continuation
    is one: a goal's run may hold no other user message, and it must stay compactable.
    The last COMPACT_KEEP_TOOL_RESULTS tool results are kept even if older than ``keep``.
    """

    def turn_start(cut: int) -> int:
        while cut > 0 and (messages[cut].get("role") != "user" or is_late_result(messages[cut])):
            cut -= 1
        return cut

    # keep <= 0 (config) must not index past the end
    cut = turn_start(max(0, min(len(messages) - keep, len(messages) - 1)))
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    if len(tool_idx) > COMPACT_KEEP_TOOL_RESULTS:
        need = tool_idx[-COMPACT_KEEP_TOOL_RESULTS]
        if need < cut:
            cut = turn_start(need)
    return cut


def head_and_tail(text: str, limit: int, head: int) -> str:
    """``text`` if it fits ``limit``; otherwise its first ``head`` characters and the last ``limit - head``."""
    if len(text) <= limit:
        return text
    return text[:head] + "\n…[middle of the conversation omitted]…\n" + text[-(limit - head) :]


def task_anchor(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The first user message that is a real task, not an earlier summary or the harness's own words."""
    for m in messages:
        content = str(m.get("content") or "")
        if m.get("role") != "user" or not content or is_harness_text(m):
            continue
        if not compaction.is_handoff(content):
            return m
    return None


def _focus_note(focus: str) -> str:
    focus = " ".join(focus.split())[:300]
    if not focus:
        return ""
    return (
        f"\n\nThe user asked for this summary to focus on: {focus}\n"
        "Keep what bears on that in detail (exact paths, names, decisions); compress the rest harder."
    )


async def compact_messages(
    caller: Any,
    messages: list[dict[str, Any]],
    *,
    keep: int = 6,
    session_id: str = "",
    max_input_chars: int = COMPACT_INPUT_CHARS,
    state: str = "",
    archive_dir: Path | None = None,
    focus: str = "",
) -> tuple[list[dict[str, Any]], int]:
    """Summarize the old part of the transcript. Returns (new messages, number of messages folded).

    The summary model reads the head and the tail of the folded part (it used to read only the last characters, so
    the task statement was lost). Ahead of the summary the result carries: the first task statement verbatim, then
    after it the user's later messages verbatim (``compaction.USER_WORDS_PREFIX``, extended by every compaction and
    never re-summarised) and ``state``, the block the controller built. With ``archive_dir`` the folded messages are
    written there whole and the summary names the file. Fewer than ``compaction.MIN_FOLD_MESSAGES`` new messages to
    fold are left alone: a compaction of its own output would only repeat itself. ``focus`` (the text after
    ``/compact``) names what the summary should keep in detail; empty leaves the prompt as it was.
    """
    cut = split_for_compaction(messages, keep)
    old = [m for m in messages[:cut] if m.get("role") != "system"]
    anchor = task_anchor(old)
    fresh = [m for m in old if m is not anchor and not compaction.is_handoff(m.get("content"))]
    if len(fresh) < compaction.MIN_FOLD_MESSAGES:
        return messages, 0
    # what a model summarises: not the blocks written by an earlier compaction (they are carried over as they are)
    text = head_and_tail(
        transcript_text([m for m in old if not _is_block(m) and not is_continuation(m.get("meta"))], per_message=3000),
        max_input_chars,
        min(COMPACT_HEAD_CHARS, max_input_chars // 4),
    )
    res = await caller.complete(
        TaskKind.COMPACTION,
        [
            Message(role="system", content=SUMMARY_SYSTEM + _focus_note(focus)),
            Message(role="user", content=text),
        ],
        session_id=session_id,
        max_tokens=700,
        timeout=90,
    )
    # the archive is written off the event loop: it holds the whole folded history
    ref = (
        await asyncio.to_thread(compaction.archive_messages, archive_dir, messages[:cut])
        if archive_dir is not None
        else None
    )
    summary_text = SUMMARY_PREFIX + res.text.strip()
    if ref:
        summary_text += f"\n\n[the full earlier messages are saved in {ref}; read it when a detail is missing]"
    blocks = [{"role": "user", "content": summary_text}]
    earlier = [m for m in old if _is_user_words(m)]
    said = [m for m in fresh if m.get("role") == "user" and not is_harness_text(m)]
    if words := _user_words(earlier, said, ref, lambda m: str(m["content"])):
        block: dict[str, Any] = {"role": "user", "content": words}
        if any(TYPED_KEY in (m.get("meta") or {}) for m in [*earlier, *said]):  # attached text is not the user's words
            block["meta"] = {TYPED_KEY: _user_words(earlier, said, ref, typed_text)}
        blocks.append(block)
    if state:
        blocks.append({"role": "user", "content": state})
    system = [m for m in messages[:cut] if m.get("role") == "system"]
    kept = []
    if anchor is not None:
        content = str(anchor.get("content") or "")
        if len(content) > TASK_ANCHOR_CHARS:
            content = content[:TASK_ANCHOR_CHARS] + "\n…[task statement truncated]"
        kept = [{**anchor, "content": content}]
    return [*system, *kept, *blocks, *messages[cut:]], cut


def _user_words(
    earlier: list[dict[str, Any]], said: list[dict[str, Any]], ref: str | None, read: Callable[[dict[str, Any]], str]
) -> str:
    """The user-words block of an earlier compaction's blocks and the messages since, each read with ``read``; "" when
    there are none."""
    before = [e for m in earlier for e in compaction.parse_user_words(read(m))]
    new = [read(m) for m in said]
    if not before and not new:
        return ""
    entries, dropped = compaction.merge_user_words(before, new)
    return compaction.build_user_words(entries, dropped, ref)


def _is_user_words(m: dict[str, Any]) -> bool:
    return m.get("role") == "user" and str(m.get("content") or "").startswith(compaction.USER_WORDS_PREFIX)


def _is_block(m: dict[str, Any]) -> bool:
    """A user-words or state block: carried over, never summarised. (An earlier summary is summarised again.)"""
    return _is_user_words(m) or (
        m.get("role") == "user" and str(m.get("content") or "").startswith(compaction.STATE_PREFIX)
    )
