"""/export [path.md|folder] [--file] [--clipboard] [--session ID] [--force]: the conversation as Markdown.

To the clipboard by default, a .md file with a path or --file. (/session-export is the .k3bundle of settings and
sessions, see session_export.py.)
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from k3code.artifacts import register_artifact, write_artifact_file
from k3code.bundle import session_redactor
from k3code.commands import CommandDef
from k3code.commands._util import pop_flag, pop_option, reply, session_cwd, split_args
from k3code.gateway.sessions import StoredSession
from k3code.providers.types import is_harness_text
from k3code.redact import redact as redact_keys

USAGE = "/export [path.md|folder] [--file] [--clipboard] [--session ID] [--force]"
#: The most Markdown (UTF-8 bytes) put on the clipboard; more is written to a file. A TUI over SSH sends it as an OSC 52
#: sequence, which carries it as base64 (4/3 the size), and terminals commonly cap that at about 100 KB.
CLIPBOARD_MAX_BYTES = 74_000
#: A tool call is one line: its name and this many characters of its arguments.
TOOL_SUMMARY_CHARS = 120


def _text(content: Any) -> str:
    """The text of a message; of a list of content blocks the text blocks (thinking, images and the rest are left)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        blocks = (b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text")
        return "\n\n".join(t for t in blocks if isinstance(t, str))
    return ""


def _tool_line(call: dict[str, Any]) -> str:
    args = " ".join(json.dumps(call.get("arguments") or {}, ensure_ascii=False, default=str).split())
    if len(args) > TOOL_SUMMARY_CHARS:
        args = args[:TOOL_SUMMARY_CHARS] + "…"
    return f"> tool: {call.get('name') or '?'} {args}"


def _hide_by_key(session: dict[str, Any]) -> None:
    """In place (``session`` is a copy): the values under a key that names a secret (`password`, `env`) in each
    tool call's arguments, which the session's own redaction does not see: it looks at the shape of a value."""
    for m in session.get("messages") or []:
        for call in (m.get("tool_calls") if isinstance(m, dict) else None) or []:
            args = call.get("arguments") if isinstance(call, dict) else None
            if isinstance(args, str):  # a call that kept its arguments as JSON text
                with contextlib.suppress(ValueError):
                    args = json.loads(args)
            if args:
                call["arguments"] = redact_keys(args)


def render_markdown(session: dict[str, Any]) -> tuple[str, int]:
    """A stored session (as ``asdict``, already redacted) as Markdown, and how many messages it shows: the user's
    and the assistant's text, each tool call as one line. Tool output, thinking and the system prompt are left out."""
    title = " ".join(str(session.get("title") or "").split()) or "k3code conversation"
    when = float(session.get("created_at") or 0) or time.time()
    lines = [f"# {title}", "", f"- Date: {time.strftime('%Y-%m-%d %H:%M', time.localtime(when))}"]
    if session.get("model"):
        lines.append(f"- Model: {session['model']}")
    lines.append(f"- Session: {session.get('session_id', '')}")
    shown, last = 0, ""
    for m in session.get("messages") or []:
        role = m.get("role")
        if role not in ("user", "assistant") or is_harness_text(m):
            continue
        text = _text(m.get("content")).strip()
        calls = [_tool_line(c) for c in m.get("tool_calls") or [] if isinstance(c, dict)] if role == "assistant" else []
        if not text and not calls:
            continue
        if role != last:  # an assistant turn of several messages (tool results between them) keeps one heading
            lines += ["", f"## {role.capitalize()}"]
            last = role
        if text:
            lines += ["", text]
        if calls:
            lines += ["", *calls]
        shown += 1
    return "\n".join(lines).rstrip() + "\n", shown


def _load(ctx: Any, session_id: str | None) -> StoredSession | None:
    """The session as the gateway holds it (a live one is ahead of the store); with none named, the latest stored."""
    live = ctx.sessions.get(session_id) if session_id else None
    if live is not None:
        return live.stored
    return ctx.store.get(session_id) if session_id else ctx.store.most_recent()


def _refuse(text: str) -> dict[str, Any]:
    """A request that was not carried out: `error` makes `k3code -p` exit non-zero (chat clients ignore it)."""
    return reply(text, error="command_failed")


def _wrote(path: Path, shown: int) -> dict[str, Any]:
    return reply(f"Wrote the conversation ({shown} message(s), secrets redacted) to {path}.", path=str(path))


def _write_in(ctx: Any, folder: Path, text: str, shown: int, stored: StoredSession) -> dict[str, Any]:
    """A new file in ``folder`` (a name that is free), registered as an artifact."""
    label = stored.title or stored.session_id[:8]
    path = write_artifact_file(ctx, "export", folder, f"export {label}", text, session=stored.session_id)
    path.chmod(0o600)
    return _wrote(path, shown)


def _write_default(ctx: Any, cwd: Path, text: str, shown: int, stored: StoredSession) -> dict[str, Any]:
    home = getattr(ctx, "_home", None)  # a context without one (a unit test) writes to the project
    return _write_in(ctx, home() / "artifacts" / "export" if home is not None else cwd, text, shown, stored)


def _write_to(
    ctx: Any, target: str, cwd: Path, text: str, shown: int, stored: StoredSession, force: bool
) -> dict[str, Any]:
    """``target``: a folder (a new file in it) or a .md path, which is never replaced without ``force``."""
    out = Path(target).expanduser()
    if not out.is_absolute():
        out = cwd / out
    if out.is_dir():
        return _write_in(ctx, out, text, shown, stored)
    if out.suffix.lower() != ".md":
        return _refuse(f"Not a .md file or a folder: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if force else os.O_EXCL), 0o600)
    except FileExistsError:
        return _refuse(f"{out} exists. Give another name, or add --force to replace it.")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(text)
    register_artifact(ctx, "export", out, title=out.name, session=stored.session_id)
    return _wrote(out, shown)


class ExportCommand(CommandDef):
    headless = True  # `k3code -p "/export --session ID"` prints the Markdown: no live session or client needed

    def __init__(self) -> None:
        super().__init__(
            name="export",
            help=f"Copy the conversation as Markdown (secrets redacted), or write a .md file: {USAGE}",
        )

    async def handle(self, ctx: Any, session_id: str | None, arg: str) -> dict[str, Any]:
        args = split_args(arg)
        to_file = pop_flag(args, "--file")
        to_clipboard = pop_flag(args, "--clipboard")
        force = pop_flag(args, "--force")
        other = pop_option(args, "--session")
        if len(args) > 1 or (args and (to_file or to_clipboard)) or (to_file and to_clipboard):
            return reply(f"Usage: {USAGE}")
        stored = _load(ctx, other or session_id)
        if stored is None:
            return _refuse(f"Unknown session: {other}" if other else "No session to export.")
        cwd = session_cwd(ctx, session_id)
        # the bundle's redaction: the known secret values and the credential shapes, then the whole text once more
        redact = session_redactor(ctx.config, cwd, [stored])
        data = redact(asdict(stored))
        _hide_by_key(data)
        text, shown = render_markdown(data)
        if not shown:
            return _refuse("Nothing to export: the session has no messages yet.")
        text = redact(text)
        # the title names the file, the reply and the registry row: the redacted one (a first prompt can be a key)
        stored = replace(stored, title=redact(" ".join(str(data.get("title") or "").split())))
        try:
            if args:
                return _write_to(ctx, args[0], cwd, text, shown, stored, force)
            if to_file:
                return _write_default(ctx, cwd, text, shown, stored)
            return self._to_clipboard(ctx, cwd, text, shown, stored)
        except OSError as e:
            return _refuse(f"Export failed: {e}")

    def _to_clipboard(self, ctx: Any, cwd: Path, text: str, shown: int, stored: StoredSession) -> dict[str, Any]:
        from k3code.gateway.server import _ctx_client

        if _ctx_client.get() is None:  # no client with a clipboard (`k3code -p`): the Markdown is the output
            return reply(text)
        size = len(text.encode("utf-8"))
        if size > CLIPBOARD_MAX_BYTES:
            path = _write_default(ctx, cwd, text, shown, stored)["path"]
            limit = f"the limit is {CLIPBOARD_MAX_BYTES // 1000} KB"
            return reply(f"Too large for the clipboard ({size // 1000} KB, {limit}): wrote {path}", path=path)
        # the client puts `clipboard` on the clipboard; one that does not know the field shows `output`
        return reply(text, clipboard=text, messages=shown)
