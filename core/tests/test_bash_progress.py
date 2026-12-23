"""bash_changes reads model-written commands on the event loop: it must stay fast on any input."""

import time

import pytest

from k3code.reliability.progress import bash_changes


@pytest.mark.parametrize("command", ["a" * 200_000, "\n" * 200_000, ";" + " " * 200_000 + "x"])
def test_a_long_command_is_read_in_linear_time(command, tmp_path):
    started = time.perf_counter()
    assert bash_changes(command, tmp_path, 0) == []
    assert time.perf_counter() - started < 2.0


def test_a_named_file_is_still_found(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "Makefile").write_text("x")
    (tmp_path / "a.py").write_text("x")
    found = bash_changes("echo x > a.py; cd sub && echo x > Makefile", tmp_path, 0)
    assert found == [tmp_path.resolve() / "a.py", tmp_path.resolve() / "sub" / "Makefile"]
