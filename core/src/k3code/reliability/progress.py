"""Files a bash command changed: the loop guard's progress mark for edits made outside write/edit."""

from __future__ import annotations

import re
import stat
from pathlib import Path

_CD = re.compile(r"(?:^|[;&|(\n])\s*cd\s+([^\s;&|()]+)")
_NAME = re.compile(r"[\w.~/+@-]*[./][\w.~/+@-]+|\bMakefile\b|\bDockerfile\b")
#: names of one command that are looked up (a long heredoc names many)
_MAX_NAMES = 200
#: file times come from a coarser clock than time.time_ns()
_CLOCK_SLACK_NS = 20_000_000


def bash_changes(command: str, cwd: Path, since_ns: int) -> list[Path]:
    """Regular files under ``cwd`` that ``command`` names and that changed at or after ``since_ns``.

    A few stat calls, no subprocess, and it works outside git. Only a file the command itself names counts, so work
    another process does in the same tree is not this run's progress; scratch files outside ``cwd`` do not count. A
    command that changes files without naming them (``cargo fmt``) is missed: that errs towards the guard.
    """
    root = cwd.resolve()
    try:
        bases = [root, *((root / Path(d.strip("'\"")).expanduser()) for d in _CD.findall(command)[:3])]
    except RuntimeError:  # ``~nobody``
        bases = [root]
    found: dict[Path, None] = {}
    for name in list(dict.fromkeys(_NAME.findall(command)))[:_MAX_NAMES]:
        for base in bases:
            try:
                path = (base / Path(name).expanduser()).resolve()
                st = path.stat()
            except (OSError, RuntimeError, ValueError):
                continue
            # ctime: also a rename into place (``mv new.py old.py`` keeps the mtime)
            fresh = st.st_ctime_ns >= since_ns - _CLOCK_SLACK_NS
            if fresh and stat.S_ISREG(st.st_mode) and path.is_relative_to(root):
                found[path] = None
    return sorted(found)
