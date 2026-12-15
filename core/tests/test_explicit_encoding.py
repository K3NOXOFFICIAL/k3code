"""Text file I/O must name its encoding: the locale default (cp1252 on Windows) is not UTF-8."""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "k3code"
VENDORED = {"tools/fuzzy_match.py", "providers/retry_utils.py"}


def _mode(call: ast.Call, idx: int) -> object:
    for k in call.keywords:
        if k.arg == "mode":
            return k.value.value if isinstance(k.value, ast.Constant) else "?"
    if len(call.args) > idx:
        a = call.args[idx]
        return a.value if isinstance(a, ast.Constant) else "?"
    return None


def _offences(tree: ast.AST) -> list[int]:
    out: list[int] = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call) or any(k.arg == "encoding" for k in n.keywords):
            continue
        f = n.func
        if isinstance(f, ast.Attribute) and f.attr in ("read_text", "write_text"):
            if not (f.attr == "read_text" and n.args):  # a positional argument is the encoding
                out.append(n.lineno)
            continue
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
        if name not in ("open", "fdopen"):
            continue
        if (
            name == "open"
            and isinstance(f, ast.Attribute)
            and isinstance(f.value, ast.Name)
            and f.value.id in ("os", "tarfile")
        ):
            continue  # os.open / tarfile.open
        mode = _mode(n, 1 if isinstance(f, ast.Name) or name == "fdopen" else 0)
        if isinstance(mode, str) and "b" in mode:
            continue
        if isinstance(f, ast.Attribute) and f.attr == "open" and mode == "?":
            continue  # a non-literal argument: another object's .open(x), e.g. a descriptor opener
        out.append(n.lineno)
    return out


def test_text_io_names_its_encoding() -> None:
    bad = []
    for p in sorted(SRC.rglob("*.py")):
        rel = p.relative_to(SRC).as_posix()
        if rel in VENDORED:
            continue
        bad += [f"{rel}:{ln}" for ln in _offences(ast.parse(p.read_text(encoding="utf-8")))]
    assert not bad, "text I/O without encoding=: " + ", ".join(bad)


def test_guard_detects_missing_encoding() -> None:
    src = "p.read_text()\np.write_text('x')\nopen(f)\nos.fdopen(fd, 'w')\nopen(f, 'rb')\np.read_text('utf-8')\n"
    assert _offences(ast.parse(src)) == [1, 2, 3, 4]
