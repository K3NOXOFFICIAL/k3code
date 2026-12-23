"""Test _file_items: it reads lines starting with "- " and returns Items."""
from k3code.commands import learned_cmd


def test_file_items_empty(tmp_path):
    p = tmp_path / "test.md"
    p.write_text("")
    assert learned_cmd._file_items("note", p) == []


def test_file_items_no_dash(tmp_path):
    p = tmp_path / "test.md"
    p.write_text("hello\nworld\n")
    assert learned_cmd._file_items("note", p) == []


def test_file_items_one(tmp_path):
    p = tmp_path / "test.md"
    p.write_text("- hello\n")
    items = learned_cmd._file_items("note", p)
    assert len(items) == 1
    assert items[0].text == "hello"
    assert items[0].kind == "note"


def test_file_items_multiple(tmp_path):
    p = tmp_path / "test.md"
    p.write_text("- hello\n- world\n")
    items = learned_cmd._file_items("note", p)
    assert len(items) == 2
    assert items[0].text == "hello"
    assert items[1].text == "world"


def test_file_items_missing_file(tmp_path):
    p = tmp_path / "missing.md"
    assert learned_cmd._file_items("note", p) == []


def test_file_items_mixed(tmp_path):
    p = tmp_path / "test.md"
    p.write_text("- hello\nplain text\n- world\n")
    items = learned_cmd._file_items("note", p)
    assert len(items) == 2
    assert items[0].text == "hello"
    assert items[1].text == "world"
