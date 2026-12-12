"""The curated toolset file: parsing, tier filters, the default seed and the secret guard."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from k3code.config import McpServerConfig
from k3code.toolset import ToolEntry, default_seed, load_toolset, wizard_entries

#: fake tokens built at runtime, so no secret-shaped literal sits in the source
_FAKE_SK = "sk" + "-" + "a1b2" * 6
_FAKE_GHP = "ghp" + "_" + "c3d4" * 8

VERIFIED = {"context7", "playwright", "codebase-memory-mcp", "fetch", "serena"}
RESEARCHED = {"context-mode", "obscura", "antislop", "wrap-up"}


def _write(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "toolset.toml"
    p.write_text(body, encoding="utf-8")
    return p


def test_shipped_toolset_parses_into_frozen_entries() -> None:
    entries = load_toolset()
    assert entries and all(isinstance(e, ToolEntry) for e in entries)
    with pytest.raises(AttributeError):
        entries[0].id = "x"  # type: ignore[misc]
    assert {e.id for e in entries} >= VERIFIED | RESEARCHED | {"mem0", "searxng", "metamcp", "github"}
    assert all(e.note for e in entries if e.id in RESEARCHED)


def test_tier_filters() -> None:
    assert {e.id for e in wizard_entries()} >= {"mem0", "searxng", "metamcp", "github"}
    assert all(e.tier == 2 for e in wizard_entries())
    library = [e for e in load_toolset() if e.tier == 3]
    assert [e.id for e in library] == ["skills-library"]
    assert library[0].path == "~/.local/share/k3nox/skills-library" and library[0].entry == "find_skill.py"
    metamcp = next(e for e in wizard_entries() if e.id == "metamcp")
    assert metamcp.bearer_env == "METAMCP_MCP_TOKEN"


def test_seed_is_exactly_the_verified_servers() -> None:
    seed = default_seed()
    assert set(seed) == VERIFIED
    assert not set(seed) & RESEARCHED
    assert seed["context7"] == {"url": "https://mcp.context7.com/mcp"}
    assert seed["playwright"] == {"command": "npx", "args": ["@playwright/mcp@0.0.87"]}


def test_seed_dicts_validate_against_mcp_server_config() -> None:
    for name, d in default_seed().items():
        assert set(d) <= set(McpServerConfig.model_fields), name
        cfg = McpServerConfig(**d)
        assert cfg.command or cfg.url, name


def test_unverified_entry_never_seeded_even_at_tier_1(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        '[[tool]]\nid = "x"\nkind = "mcp"\ntier = 1\ndescription = "d"\nauth = "none"\n'
        'command = "npx"\nargs = ["x"]\nunverified = true\n',
    )
    assert load_toolset(p)[0].unverified
    assert default_seed(p) == {}


def test_excluded_entry_never_seeded_or_offered(tmp_path: Path) -> None:
    body = "".join(
        f'[[tool]]\nid = "{tid}"\nkind = "mcp"\ntier = {tier}\ndescription = "d"\nauth = "none"\n'
        f'command = "npx"\nargs = ["x"]\nexcluded = true\nnote = "why"\n'
        for tid, tier in (("ex1", 1), ("ex2", 2))
    )
    p = _write(tmp_path, body)
    assert [(e.excluded, e.note) for e in load_toolset(p)] == [(True, "why"), (True, "why")]
    assert default_seed(p) == {}
    assert wizard_entries(p) == []


def test_context_mode_is_excluded_with_its_reasons() -> None:
    cm = next(e for e in load_toolset() if e.id == "context-mode")
    assert cm.excluded and "Elastic-2.0" in cm.note and "Node" in cm.note
    assert "context-mode" not in default_seed()
    assert "context-mode" not in {e.id for e in wizard_entries()}


def test_obscura_is_one_wizard_only_mcp_entry() -> None:
    obscura = [e for e in load_toolset() if "obscura" in e.id]
    assert [e.id for e in obscura] == ["obscura"]
    e = obscura[0]
    assert (e.kind, e.tier, e.command, e.args) == ("mcp", 2, "obscura", ("mcp",))
    assert "--stealth" in e.note and "Apache-2.0" in e.note
    assert "obscura" in {w.id for w in wizard_entries()}
    assert "obscura" not in default_seed()


def test_skills_carry_their_repo_and_stay_out_of_the_mcp_seed() -> None:
    by_id = {e.id: e for e in load_toolset()}
    antislop, wrap_up = by_id["antislop"], by_id["wrap-up"]
    assert (antislop.kind, antislop.tier) == ("skill", 1)
    assert antislop.url == "https://github.com/miqdadbadjuber/anti-slop" and "unverified" in antislop.note
    assert (wrap_up.kind, wrap_up.tier) == ("skill", 2) and "handoff" in wrap_up.note
    assert wrap_up.url == "https://github.com/codewithmukesh/dotnet-claude-kit"
    assert not {"antislop", "wrap-up"} & set(default_seed())


def test_every_secret_ref_is_a_name() -> None:
    for e in load_toolset():
        for name in (e.secret_ref, e.bearer_env):
            if name:
                assert re.fullmatch(r"[A-Z0-9_]+", name) or (len(name) <= 48 and " " not in name), e.id


@pytest.mark.parametrize(
    "line",
    [
        f'secret_ref = "{_FAKE_SK}"',
        f'bearer_env = "{_FAKE_GHP}"',
        f'url = "https://example.com/mcp?token={_FAKE_SK}"',
        'args = ["--key", "Zm9vYmFyYmF6cXV4cXV1eHF1dXhxdXV4cXV1eA"]',
    ],
)
def test_secret_looking_value_rejected(tmp_path: Path, line: str) -> None:
    p = _write(tmp_path, f'[[tool]]\nid = "leaky"\nkind = "mcp"\ntier = 2\ndescription = "d"\ncommand = "x"\n{line}\n')
    with pytest.raises(ValueError, match="leaky"):
        load_toolset(p)


@pytest.mark.parametrize(
    ("fields", "why"),
    [
        ('kind = "widget"\ncommand = "x"', "kind"),
        ('kind = "mcp"\ntier = 4\ncommand = "x"', "tier"),
        ('kind = "mcp"\nauth = "magic"\ncommand = "x"', "auth"),
        ('kind = "mcp"', "command or a url"),
        ('kind = "mcp"\ncommand = "x"\nsecret_ref = "my secret value"', "NAME"),
    ],
)
def test_invalid_entry_raises_with_its_id(tmp_path: Path, fields: str, why: str) -> None:
    body = f'[[tool]]\nid = "bad-one"\ndescription = "d"\n{fields}\n'
    if "tier" not in fields:
        body += "tier = 1\n"
    with pytest.raises(ValueError, match=f"bad-one.*{why}"):
        load_toolset(_write(tmp_path, body))
