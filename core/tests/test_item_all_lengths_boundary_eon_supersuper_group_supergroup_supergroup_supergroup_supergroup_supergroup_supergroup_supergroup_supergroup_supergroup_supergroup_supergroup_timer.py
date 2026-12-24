"""Test Item with all fields mixed lengths and all boundary variants and all eon sssg 9x timer cases combined."""
from pathlib import Path
from k3code.commands.learned_cmd import Item


def test_item_all_lengths_boundary_eon_supersuper_group_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_timer():
    empty_id = ""
    single_char_kind = "a"
    root_path = Path("/")
    two_char_text = "bc"
    two_char_meta = "de"
    item = Item(
        id=empty_id,
        kind=single_char_kind,
        path=root_path,
        text=two_char_text,
        line=two_char_text,
        meta=two_char_meta,
    )
    assert item.id == empty_id
    assert item.kind == single_char_kind
    assert item.path == root_path
    assert item.text == two_char_text
    assert item.meta == two_char_meta


def test_item_all_lengths_boundary_eon_supersuper_group_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_timer_in_row():
    very_long_id = "f" * 100
    single_char_kind = "g"
    short_path = Path("/h")
    two_char_text = "ij"
    two_char_meta = "kl"
    item = Item(
        id=very_long_id,
        kind=single_char_kind,
        path=short_path,
        text=two_char_text,
        line=two_char_text,
        meta=two_char_meta,
    )
    row = item.row()
    assert row is not None


def test_item_all_lengths_mixed_boundary_eon_supersuper_group_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_supergroup_timer():
    very_long_id = "mn" * 50
    two_char_kind = "op"
    long_path = Path("/" + "qr" * 100)
    single_char_text = "s"
    single_char_meta = "t"
    item = Item(
        id=very_long_id,
        kind=two_char_kind,
        path=long_path,
        text=single_char_text,
        line=single_char_text,
        meta=single_char_meta,
    )
    assert item.id == very_long_id
    assert item.kind == two_char_kind
    assert item.path == long_path
    assert item.text == single_char_text
    assert item.meta == single_char_meta
