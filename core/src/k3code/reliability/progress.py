"""Files a bash command changed: the loop guard's progress mark for edits made outside write/edit."""

from __future__ import annotations

import itertools
import re
import stat
from collections.abc import Iterator
from pathlib import Path

# both patterns stay linear: a command is model output of any length, matched on the event loop
_CD = re.compile(r"(?:^|[;&|(\n])[ \t]*cd[ \t]+([^\s;&|()]+)")
_TOKEN = re.compile(r"[\w.~/+@-]+")
#: characters of one command that are read for names
_MAX_COMMAND = 200_000
#: names of one command that are looked up (a long heredoc names many)
_MAX_NAMES = 200
#: file times come from a coarser clock than time.time_ns()
_CLOCK_SLACK_NS = 20_000_000


def _names(command: str) -> Iterator[str]:
    """The distinct words of ``command`` that can name a file, in order."""
    seen: set[str] = set()
    for match in _TOKEN.finditer(command):
        word = match.group()
        if word not in seen and ("." in word or "/" in word or word in ("Makefile", "Dockerfile")):
            seen.add(word)
            yield word


def bash_changes(command: str, cwd: Path, since_ns: int, workdir: str = ".") -> list[Path]:
    """Regular files with content under ``cwd`` that ``command`` names and that changed at or after ``since_ns``
    (0: every one it names, for the marks taken before it runs). ``workdir``: the call's own ``cwd`` argument.

    An empty file is left out: ``touch`` alone is no progress. The time says only that a file may have changed (another
    process may write it, ``touch`` renews it): the caller compares the content. A few stat calls, no subprocess, and
    it works outside git. Only a file the command itself names counts, so work another process does elsewhere in the
    tree is not this run's progress; scratch files outside ``cwd`` do not count. A command that changes files without
    naming them (``cargo fmt``) is missed: that errs towards the guard.
    """
    command = command[:_MAX_COMMAND]
    root = cwd.resolve()
    try:
        start = root / Path(workdir).expanduser()
        cds = (start / Path(m[1].strip("'\"")).expanduser() for m in itertools.islice(_CD.finditer(command), 3))
        bases = list(dict.fromkeys([root, start, *cds]))
    except RuntimeError:  # ``~nobody``
        bases = [root]
    found: dict[Path, None] = {}
    for name in itertools.islice(_names(command), _MAX_NAMES):
        for base in bases:
            try:
                path = (base / Path(name).expanduser()).resolve()
                st = path.stat()
            except (OSError, RuntimeError, ValueError):
                continue
            # ctime: also a rename into place (``mv new.py old.py`` keeps the mtime)
            fresh = st.st_ctime_ns >= since_ns - _CLOCK_SLACK_NS
            if fresh and st.st_size and stat.S_ISREG(st.st_mode) and path.is_relative_to(root):
                found[path] = None
    return sorted(found)
