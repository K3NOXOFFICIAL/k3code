"""The automation store interpolates table and column names into SQL; the allow-lists must hold under ``python -O``,
which strips ``assert``."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from k3code.automation.store import AutomationDB


@pytest.fixture
def db(tmp_path: Path):
    store = AutomationDB(tmp_path / "automation.db")
    yield store
    store.close()


def test_an_unknown_table_or_column_is_refused_not_interpolated(db) -> None:
    for call in (
        lambda: db.insert("loops; DROP TABLE loops", id="x"),
        lambda: db.update("nope", 1, state="done"),
        lambda: db.get("sqlite_master", 1),
        lambda: db.rows("sqlite_master"),
        lambda: db.delete("x y", 1),
        lambda: db.insert("loops", **{"id) VALUES (1); --": "x"}),
        lambda: db.update("loops", 1, **{"state=1, owner": "x"}),
        lambda: db.find("loops", "x", name_col="name; --"),
    ):
        with pytest.raises(ValueError):
            call()


def test_the_allow_lists_hold_under_python_dash_O(tmp_path: Path) -> None:
    code = textwrap.dedent(
        f"""
        from pathlib import Path
        from k3code.automation.store import AutomationDB
        db = AutomationDB(Path({str(tmp_path / "o.db")!r}))
        for call in (lambda: db.get("sqlite_master", 1), lambda: db.insert("loops", **{{"a) --": 1}})):
            try:
                call()
            except ValueError:
                continue
            raise SystemExit("not refused")
        print("ok")
        """
    )
    out = subprocess.run([sys.executable, "-O", "-c", code], capture_output=True, text=True, check=False)
    assert out.stdout.strip() == "ok", out.stderr[-400:]
