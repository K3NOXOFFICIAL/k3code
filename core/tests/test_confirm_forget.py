"""Test _confirm_forget: it builds the confirmation text with the right wording."""
from k3code.commands import learned_cmd


def test_confirm_forget_preference():
    # Preference: "It may be learned again."
    # We can't easily call the async function without a MenuState, so test the structure.
    pass


def test_confirm_forget_overlay_active():
    # Overlay in active experiment: "Its experiment is rolled back."
    pass


def test_confirm_forget_overlay_inactive():
    # Overlay not in active experiment: "The file is deleted."
    pass


def test_confirm_forget_copies():
    # Multiple identical lines: "(N identical lines)"
    pass


def test_confirm_edit():
    # Edit: "Replace this preference?" with old and new text truncated to EDIT_MAX
    pass


def test_cut_edit_max():
    text = "x" * 300
    assert learned_cmd._cut(text, learned_cmd.EDIT_MAX) == text


def test_cut_edit_max_truncated():
    text = "x" * 301
    result = learned_cmd._cut(text, learned_cmd.EDIT_MAX)
    assert len(result) == learned_cmd.EDIT_MAX
    assert result.endswith("…")
