"""set_in_place changes one key's line of a config file and leaves the user's comments and layout as written."""

from __future__ import annotations

from pathlib import Path

import pytest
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


def _set_section(tmp_path: Path, text: str, value: str = "hidden") -> str:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(text)
    set_in_place(cfg, "display.sections.thinking", value)
    out = cfg.read_text()
    assert yaml.safe_load(out)["display"]["sections"]["thinking"] == value
    return out


def test_a_nested_value_changes_only_its_line(tmp_path: Path) -> None:
    block = (
        "display:\n  compact: true  # small screen\n  sections:  # /details\n    # noisy\n"
        "    tools: expanded\n    thinking: collapsed  # for now\n  mouse: false\n"
    )
    assert _set_section(tmp_path, block + MINE) == block.replace("collapsed", "hidden") + MINE


def test_a_missing_nested_key_goes_first_in_its_section(tmp_path: Path) -> None:
    head, tail = "display:\n    sections:\n", "        tools: expanded  # keep\n    mouse: false\n"
    assert _set_section(tmp_path, MINE + head + tail) == MINE + head + "        thinking: hidden\n" + tail


def test_a_missing_nested_section_is_added(tmp_path: Path) -> None:
    added = "  sections:\n    thinking: hidden\n"
    assert _set_section(tmp_path, MINE) == MINE + "display:\n" + added
    assert _set_section(tmp_path, "display:\n  mouse: false  # mine\n" + MINE) == (
        "display:\n" + added + "  mouse: false  # mine\n" + MINE
    )


def test_a_same_named_key_of_another_section_is_left_alone(tmp_path: Path) -> None:
    other = "notes:\n  sections:\n    thinking: mine  # not display\n"
    block = "display:\n  sections:\n    thinking: collapsed\n"
    assert _set_section(tmp_path, block + other) == block.replace("collapsed", "hidden") + other


def test_a_flow_style_nested_section_is_rewritten_whole(tmp_path: Path) -> None:
    out = _set_section(tmp_path, "display:\n  sections: {tools: expanded}\n")
    assert yaml.safe_load(out) == {"display": {"sections": {"tools": "expanded", "thinking": "hidden"}}}


@pytest.mark.parametrize(
    ("block", "want"),
    [
        ("  sections: {}  # none yet\n", "  sections:  # none yet\n    thinking: hidden\n"),
        ("  sections: null\n  mouse: false\n", "  sections:\n    thinking: hidden\n  mouse: false\n"),
        ("  'sections':\n    tools: expanded\n", "  'sections':\n    thinking: hidden\n    tools: expanded\n"),
        ('  sections:\n    "thinking": collapsed  # x\n', "  sections:\n    thinking: hidden  # x\n"),
        ("  sections:", "  sections:\n    thinking: hidden\n"),
    ],
)
def test_an_empty_or_quoted_section_keeps_the_comments(tmp_path: Path, block: str, want: str) -> None:
    assert _set_section(tmp_path, MINE + "display:\n" + block) == MINE + "display:\n" + want
