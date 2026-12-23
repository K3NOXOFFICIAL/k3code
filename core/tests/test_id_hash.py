"""Test _id: it hashes kind, path and line to an 8-char SHA1."""
import hashlib
from pathlib import Path

from k3code.commands import learned_cmd


def test_id_deterministic():
    p = Path("/home/user/.local/share/k3code/learned.md")
    id1 = learned_cmd._id("note", p, "- hello")
    id2 = learned_cmd._id("note", p, "- hello")
    assert id1 == id2


def test_id_different_kind():
    p = Path("/home/user/.local/share/k3code/learned.md")
    id1 = learned_cmd._id("note", p, "- hello")
    id2 = learned_cmd._id("gotcha", p, "- hello")
    assert id1 != id2


def test_id_different_path():
    p1 = Path("/home/user/.local/share/k3code/learned.md")
    p2 = Path("/home/user/.local/share/k3code/gotchas.md")
    id1 = learned_cmd._id("note", p1, "- hello")
    id2 = learned_cmd._id("note", p2, "- hello")
    assert id1 != id2


def test_id_different_line():
    p = Path("/home/user/.local/share/k3code/learned.md")
    id1 = learned_cmd._id("note", p, "- hello")
    id2 = learned_cmd._id("note", p, "- world")
    assert id1 != id2


def test_id_length():
    p = Path("/home/user/.local/share/k3code/learned.md")
    id1 = learned_cmd._id("note", p, "- hello")
    assert len(id1) == 8


def test_id_matches_sha1():
    p = Path("/home/user/.local/share/k3code/learned.md")
    expected = hashlib.sha1(f"note{p}- hello".encode()).hexdigest()[:8]
    assert learned_cmd._id("note", p, "- hello") == expected
