"""set_in_place changes one key's line of a config file and leaves the user's comments and layout as written."""

from __future__ import annotations

from pathlib import Path

import yaml

from k3code.confio import set_in_place

MINE = "# my settings, hand-written\npermissions:\n  classifier: false   # keep off\ntheme: 'dark'\n"


def _set(tmp_path: Path, text: str, value: str) -> str:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(text)
    set_in_place(cfg, "autonomy.advisor", value)
    return cfg.read_text()


def test_a_missing_section_is_appended(tmp_path: Path) -> None:
    assert _set(tmp_path, MINE, "strong") == MINE + "autonomy:\n  advisor: strong\n"
    assert _set(tmp_path, MINE.rstrip("\n"), "strong") == MINE + "autonomy:\n  advisor: strong\n"


def test_only_the_value_of_an_existing_line_changes(tmp_path: Path) -> None:
    block = "autonomy:  # mine\n    auto_continue: false\n    advisor: strong  # the one I like\n"
    out = _set(tmp_path, block + MINE, "")
    assert out == block.replace("advisor: strong", "advisor: ''") + MINE


def test_a_missing_key_goes_first_in_its_section_at_its_indent(tmp_path: Path) -> None:
    block = "autonomy:\n    auto_continue: false\n"
    assert _set(tmp_path, MINE + block, "big") == MINE + "autonomy:\n    advisor: big\n    auto_continue: false\n"


def test_a_value_yaml_would_misread_is_quoted(tmp_path: Path) -> None:
    out = _set(tmp_path, MINE, "yes")
    assert out == MINE + "autonomy:\n  advisor: 'yes'\n" and yaml.safe_load(out)["autonomy"]["advisor"] == "yes"


def test_a_layout_the_line_edit_does_not_cover_is_rewritten_whole(tmp_path: Path) -> None:
    out = _set(tmp_path, "autonomy: {auto_continue: false}\n", "strong")
    assert yaml.safe_load(out) == {"autonomy": {"auto_continue": False, "advisor": "strong"}}


def test_a_new_file_is_written(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    assert set_in_place(cfg, "autonomy.advisor", "strong") is None
    assert cfg.read_text() == "autonomy:\n  advisor: strong\n"


def test_the_previous_file_is_backed_up(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(MINE)
    bak = set_in_place(cfg, "autonomy.advisor", "strong")
    assert bak is not None and bak.read_text() == MINE
