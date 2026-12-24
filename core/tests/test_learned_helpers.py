"""Unit tests for the small helpers behind /learned."""

import hashlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from k3code.commands import learned_cmd
from k3code.commands.learned_cmd import Item, NothingToChoose
from k3code.learning import gotchas
from k3code.learning.distiller import Preference
from k3code.learning.optimizer import Experiments

DAY = 86400.0
MOD = "k3code.commands.learned_cmd"


def _item(item_id="abc", kind="gotcha", text="hello"):
    return Item(id=item_id, kind=kind, path=Path("/tmp/test.md"), text=text, line=f"- {text}")


def _project(tmp_path):
    return patch(f"{MOD}.home", return_value=tmp_path), patch(f"{MOD}.project_id", return_value="test")


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        ([], []),
        (["a"], ["- a"]),
        (["a", "b"], ["- a", "- b"]),
        (["a", "b", "c"], ["- a", "- b", "+1 more"]),
        (list("abcdef"), ["- a", "- b", "+4 more"]),
    ],
)
def test_capped(entries, expected):
    assert learned_cmd._capped(entries) == expected


@pytest.mark.parametrize(
    ("text", "limit", "expected"),
    [
        ("hello", 10, "hello"),
        ("hello", 5, "hello"),
        ("hello world", 5, "hell…"),
        ("", 5, ""),
        ("a", 1, "a"),
        ("ab", 1, "…"),
    ],
)
def test_cut(text, limit, expected):
    assert learned_cmd._cut(text, limit) == expected


def test_cut_truncates_one_over_the_edit_limit():
    result = learned_cmd._cut("x" * (learned_cmd.EDIT_MAX + 1), learned_cmd.EDIT_MAX)
    assert len(result) == learned_cmd.EDIT_MAX and result.endswith("…")


def test_id_is_the_short_sha1_of_kind_path_and_line():
    path = Path("/data/learned.md")
    expected = hashlib.sha1(f"note{path}- hello".encode()).hexdigest()[:8]
    assert learned_cmd._id("note", path, "- hello") == expected


@pytest.mark.parametrize(
    ("kind", "name", "line"),
    [("gotcha", "learned.md", "- hello"), ("note", "gotchas.md", "- hello"), ("note", "learned.md", "- world")],
)
def test_id_changes_with_each_input(kind, name, line):
    base = learned_cmd._id("note", Path("/data/learned.md"), "- hello")
    assert learned_cmd._id(kind, Path("/data") / name, line) != base


@pytest.mark.parametrize(
    ("content", "texts"),
    [
        ("", []),
        ("hello\nworld\n", []),
        ("- hello\n", ["hello"]),
        ("- hello\nplain text\n- world\n", ["hello", "world"]),
    ],
)
def test_file_items_reads_dash_lines(tmp_path, content, texts):
    path = tmp_path / "test.md"
    path.write_text(content)
    items = learned_cmd._file_items("note", path)
    assert [item.text for item in items] == texts
    assert all(item.kind == "note" for item in items)


def test_file_items_of_a_missing_file(tmp_path):
    assert learned_cmd._file_items("note", tmp_path / "missing.md") == []


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("20261220-abc.md", "20261220"),
        ("20261220-abc-def.md", "20261220"),
        ("20261220-abc", "20261220"),
        ("abc.md", "abc.md"),
        (".md", ".md"),
    ],
)
def test_overlay_id(tmp_path, name, expected):
    assert learned_cmd._overlay_id(tmp_path / name) == expected


@pytest.mark.parametrize(
    ("updated", "now", "expected"),
    [
        (0.0, 10 * DAY, "unknown"),
        (1.0, 1.0, "0d"),
        (1.0, 2 * DAY, "1d"),
        (1.0, 100 * DAY, "99d"),
        (1.0, (1.0 + 181) * DAY, "expired"),
    ],
)
def test_age(updated, now, expected):
    pref = Preference(text="x", confidence=0.8, evidence=1, updated=updated)
    assert learned_cmd._age(pref, now) == expected


def test_collect_without_files(tmp_path):
    home, project = _project(tmp_path)
    with home, project:
        assert learned_cmd.collect(tmp_path) == []


def test_collect_reads_project_gotchas(tmp_path):
    path = tmp_path / "projects" / gotchas.project_dir_name("test") / "gotchas.md"
    path.parent.mkdir(parents=True)
    path.write_text("- gotcha 1\n- gotcha 2\n")
    home, project = _project(tmp_path)
    with home, project:
        assert [item.text for item in learned_cmd.collect(tmp_path)] == ["gotcha 1", "gotcha 2"]


def test_items_builds_one_step_with_the_question():
    with patch(f"{MOD}.collect", return_value=[_item()]):
        steps = learned_cmd._items("Pick one")
    assert [step.question for step in steps] == ["Pick one"]


@pytest.mark.parametrize("copies", [1, 2])
def test_chosen_returns_the_item_and_its_copy_count(copies):
    state = MagicMock(args=["forget", "abc"])
    found = [_item("other", text="not me"), *([_item()] * copies)]
    with patch(f"{MOD}.collect", return_value=found), patch(f"{MOD}.session_cwd", return_value="/tmp"):
        assert learned_cmd._chosen(state) == (_item(), copies)


def test_chosen_unknown_id():
    state = MagicMock(args=["forget", "xyz"])
    with (
        patch(f"{MOD}.collect", return_value=[_item("other")]),
        patch(f"{MOD}.session_cwd", return_value="/tmp"),
        pytest.raises(NothingToChoose, match="xyz"),
    ):
        learned_cmd._chosen(state)


def test_experiments_prefers_the_context():
    ctx = MagicMock()
    ctx.learning.experiments = MagicMock(spec=Experiments)
    assert learned_cmd._experiments(ctx) is ctx.learning.experiments


@pytest.mark.parametrize("learning", [None, MagicMock(experiments=None)])
def test_experiments_falls_back_to_a_new_one(tmp_path, learning):
    with patch(f"{MOD}.home", return_value=tmp_path):
        assert isinstance(learned_cmd._experiments(MagicMock(learning=learning)), Experiments)


@pytest.mark.parametrize(("active", "expected"), [([], set()), (["abc", "def", "abc"], {"abc", "def"})])
def test_active_overlay_ids(active, expected):
    exps = MagicMock()
    exps.active.return_value = [{"id": exp_id} for exp_id in active]
    assert learned_cmd._active_overlay_ids(exps) == expected


def test_purge_decisions_without_a_log(tmp_path):
    with patch(f"{MOD}.home", return_value=tmp_path):
        assert learned_cmd._purge_decisions(MagicMock(learning=None), tmp_path, everything=False) == 0


@pytest.mark.parametrize(("everything", "method"), [(False, "delete_project"), (True, "delete_all")])
def test_purge_decisions_uses_the_log(tmp_path, everything, method):
    ctx = MagicMock()
    getattr(ctx.learning.log, method).return_value = 5
    assert learned_cmd._purge_decisions(ctx, tmp_path, everything=everything) == 5
    getattr(ctx.learning.log, method).assert_called_once_with(*(() if everything else (tmp_path,)))


def test_purge_files_names_auto_gotchas_and_inactive_overlays_only(tmp_path):
    ctx = MagicMock()
    ctx.learning.experiments.active.return_value = [{"id": "x1"}]
    home, project = _project(tmp_path)
    with home, project:
        assert learned_cmd._purge_files(ctx, tmp_path) == []
        auto = tmp_path / "projects" / gotchas.project_dir_name("test") / "gotchas.auto.md"
        active = tmp_path / "overlays" / "x1-active.md"
        inactive = tmp_path / "overlays" / "x2-old.md"
        for path in (auto, active, inactive):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("- gotcha\n")
        assert learned_cmd._purge_files(ctx, tmp_path) == [auto, inactive]


def test_purge_deletes_the_named_files_and_reports_counts(tmp_path):
    files = [tmp_path / "file1.md", tmp_path / "file2.md"]
    for path in files:
        path.write_text("content")
    ctx = MagicMock()
    ctx.learning.log.delete_project.return_value = 5
    home, project = _project(tmp_path)
    with home, project, patch(f"{MOD}._purge_files", return_value=files):
        result = learned_cmd._purge(ctx, tmp_path, everything=False)
    assert "2 file(s)" in result and "5 decision log row(s) of this project" in result
    assert not any(path.exists() for path in files)


def test_list_text_empty():
    with patch(f"{MOD}.collect", return_value=[]):
        assert learned_cmd.list_text(Path("/tmp")) == "Nothing learned yet for this project or machine."


def test_list_text_lists_each_item():
    items = [_item(), _item("def", "note", "world")]
    with patch(f"{MOD}.collect", return_value=items):
        result = learned_cmd.list_text(Path("/tmp"))
    assert "Learned (forget one: /learned forget <id>):" in result
    assert all(part in result for part in ("abc", "hello", "def", "world"))


def test_forget_text_unknown_id():
    with patch(f"{MOD}.collect", return_value=[_item("other")]):
        result = learned_cmd.forget_text(Path("/tmp"), "abc", MagicMock())
    assert "No learned item abc" in result and "See /learned" in result


def test_forget_text_forgets_the_found_item():
    exps = MagicMock()
    with (
        patch(f"{MOD}.collect", return_value=[_item("other", text="not me"), _item()]),
        patch(f"{MOD}._forget", return_value="Forgot abc.") as forget,
    ):
        assert learned_cmd.forget_text(Path("/tmp"), "abc", exps) == "Forgot abc."
    forget.assert_called_once_with(_item(), exps)


def test_edit_refuses_a_non_preference():
    result = learned_cmd._edit(_item(), "new text")
    assert "Only preferences can be edited" in result and "abc is a gotcha" in result


def test_edit_rewrites_a_preference(tmp_path):
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="old text", line="old text")
    pref = Preference(text="old text", confidence=0.8, evidence=1, updated=1.0)
    other = Preference(text="keep me", confidence=0.8, evidence=1, updated=1.0)
    with (
        patch(f"{MOD}.home", return_value=tmp_path),
        patch(f"{MOD}.distiller.load_preferences", return_value=[pref, other]),
        patch(f"{MOD}.distiller.write_preferences_json") as write_json,
        patch(f"{MOD}.distiller.write_auto_section"),
    ):
        assert learned_cmd._edit(item, "new text") == "Edited abc (preference)."
    saved = write_json.call_args.args[1]
    assert [p.text for p in saved] == ["new text", "keep me"]
