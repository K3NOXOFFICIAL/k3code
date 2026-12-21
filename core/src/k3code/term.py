"""Shell integration: ``k3code term``. ``eval "$(k3code term init bash)"`` defines ``@k3``, which asks k3code from the
shell. Every ``@k3`` call in one terminal window shares one session (the window's key is exported once at init);
``--name`` gives a named session that every window shares. Shell history is never sent.

The key -> session id map is ``$K3CODE_HOME/term/sessions.json`` (0600, replaced atomically, updated under an
exclusive lock on ``sessions.json.lock``). Keys and names are
checked against :data:`NAME_RE` before they reach a shell snippet or the map, and session ids are made here, so
neither can name a path or inject into a command line."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import time
from pathlib import Path

from k3code.paths import ensure_private_dir, home

NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
SESSION_RE = re.compile(r"term-[0-9a-f]{12}")
PREFIX_RE = re.compile(r"@?[A-Za-z_][A-Za-z0-9_-]{0,31}")
SHELLS = ("bash", "zsh", "fish")
KEY_ENV = "K3_TERM_SESSION"


def check_name(value: str, what: str = "name") -> str:
    """``value`` when it is 1-64 of ``A-Z a-z 0-9 . _ -``; ValueError otherwise (it is put in a shell snippet)."""
    if not NAME_RE.fullmatch(value or "") or value in (".", ".."):
        raise ValueError(f"invalid {what} {value!r}: use 1-64 of A-Z a-z 0-9 . _ -")
    return value


def snippet(shell: str, *, name: str | None = None, prefix: str = "@k3") -> str:
    """The shell code ``k3code term init SHELL`` prints. Without ``name`` it exports a fresh per-window key once."""
    if shell not in SHELLS:
        raise ValueError(f"unsupported shell {shell!r}: use one of {', '.join(SHELLS)}")
    if not PREFIX_RE.fullmatch(prefix):
        raise ValueError(
            f"invalid prefix {prefix!r}: a letter or _ (optionally after @), then up to 31 of A-Z a-z 0-9 _ -"
        )
    if name is not None:
        target, export = f"--name {check_name(name)}", ""
    else:
        target = f'--key "${KEY_ENV}"'
        key = secrets.token_hex(8)
        export = f"set -gx {KEY_ENV} {key}\n" if shell == "fish" else f"export {KEY_ENV}={key}\n"
    if shell == "fish":
        load = "k3code term init fish | source"
        # "$argv" is one argument: the words joined by spaces
        body = f'function {prefix}\n    command k3code term run {target} -- "$argv"\nend\n'
    elif shell == "zsh":
        load = 'eval "$(k3code term init zsh)"'
        # noglob: zsh would expand (or reject, "no matches found") ? * [ in the words before the function runs
        fn = "_k3_term_" + prefix.lstrip("@").replace("-", "_")
        body = (
            f"function {fn} {{\n    local IFS=' '\n    command k3code term run {target} -- \"$*\"\n}}\n"
            f"alias {prefix}='noglob {fn}'\n"
        )
    else:
        load = f'eval "$(k3code term init {shell})"'
        # "$*" is one argument: the words joined by the first IFS character, a space here
        body = f"function {prefix} {{\n    local IFS=' '\n    command k3code term run {target} -- \"$*\"\n}}\n"
    return f"# k3code shell integration ({shell}); load it with: {load}\n{export}{body}"


def _map_path() -> Path:
    return home() / "term" / "sessions.json"


def _load() -> dict[str, str]:
    path = _map_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return {}
    except ValueError:
        # kept for the user to inspect, not overwritten by the next save
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
            os.replace(path, path.with_name(f"{path.name}.corrupt"))
        return {}
    if not isinstance(data, dict):
        return {}
    # an id is used as a file name (the journal): one edited into the map that is not ours is dropped
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str) and SESSION_RE.fullmatch(v)}


def _save(sessions: dict[str, str]) -> None:
    path = _map_path()
    ensure_private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(sessions, fh, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def map_key(*, name: str | None, key: str | None) -> str:
    """The map's key: a named session wins over the window key. ValueError when neither is set or one is invalid."""
    if name:
        return f"name:{check_name(name)}"
    if key:
        return f"key:{check_name(key, 'key')}"
    raise ValueError('no terminal session: load the shell snippet (eval "$(k3code term init bash)") or pass --name')


def lookup(map_key_: str) -> str | None:
    """The session id stored for ``map_key_``, or None."""
    return _load().get(map_key_)


def resolve(map_key_: str) -> tuple[str, bool]:
    """``(session id, existed)``: the stored id, or a new one saved for ``map_key_``."""
    with _locked():  # two windows' first @k3 at once must not drop each other's entry
        sessions = _load()
        if found := sessions.get(map_key_):
            return found, True
        sid = f"term-{secrets.token_hex(6)}"
        _save({**sessions, map_key_: sid})
        return sid, False


@contextlib.contextmanager
def _locked():
    path = _map_path()
    ensure_private_dir(path.parent)
    fd = os.open(path.with_name(f"{path.name}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the lock


#: how long a `term run` waits for another call on the same session to finish before it gives up
BUSY_WAIT = 120.0
_BUSY_POLL = 0.2


class SessionBusy(Exception):
    """Another `term run` still holds the session after ``BUSY_WAIT`` seconds."""


@contextlib.contextmanager
def session_locked(session_id: str):
    """Serialise the runs of one session: two at once would interleave their transcript lines (a tool result no
    longer follows its call) or overwrite each other's turn. Waits up to ``BUSY_WAIT`` seconds, then raises
    :class:`SessionBusy`."""
    path = home() / "journal" / f"{session_id}.lock"
    ensure_private_dir(path.parent)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + BUSY_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SessionBusy(session_id) from None
                time.sleep(_BUSY_POLL)
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the lock


def message_count(session_id: str) -> int:
    """Messages in the session's saved transcript (one JSON line each); 0 when it has none yet."""
    try:
        with (home() / "journal" / f"{session_id}.messages.json").open("rb") as fh:
            return sum(1 for line in fh if line.strip())
    except OSError:
        return 0
