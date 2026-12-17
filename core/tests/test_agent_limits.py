"""/maxagents: the sub-agent limits a session resolves (its own setting over the config over the defaults)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from k3code import confio
from k3code.autonomy.agents import (
    AUTO,
    AUTO_CEILING,
    HARD_MAX_PARALLEL,
    MAX_AGENTS_CAP,
    agent_limits,
    check_settings,
    clean_override,
    session_limits,
)
from k3code.commands.maxagents_cmd import MaxAgentsError, parse
from k3code.paths import user_config_path
from m1cmd_helpers import cmd, make_server
from test_auto_compaction import Recording, seed

# ── the resolver ─────────────────────────────────────────────────────


def cfg(**ultracode):
    return SimpleNamespace(ultracode=ultracode, autonomy={})


def test_defaults_when_nothing_is_set():
    limits = agent_limits(cfg())
    assert limits.max_agents == 12 and not limits.auto
    assert limits.max_parallel == 4
    assert dict(limits.sources) == {"max_agents": "default", "max_parallel": "default"}


def test_config_beats_default_and_the_session_beats_config():
    limits = agent_limits(cfg(max_agents=20))
    assert limits.max_agents == 20 and limits.sources["max_agents"] == "config"
    limits = agent_limits(cfg(max_agents=20), {"max_agents": 8})
    assert limits.max_agents == 8 and limits.sources["max_agents"] == "session"


def test_a_parallel_limit_is_bounded_by_the_fanouts_own_ceiling():
    config = SimpleNamespace(ultracode={}, autonomy={"agents": {"max_parallel": 6}, "fanout": {"max_parallel": 2}})
    limits = agent_limits(config)
    assert limits.max_parallel == 6 and limits.fanout_width == 2
    limits = agent_limits(config, {"max_parallel": 1})
    assert limits.max_parallel == 1 and limits.fanout_width == 1


def test_auto_starts_at_the_ceiling():
    limits = agent_limits(cfg(max_agents=AUTO))
    assert limits.auto and limits.max_agents is None
    assert limits.budget_agents == AUTO_CEILING and limits.describe_max_agents() == AUTO


@pytest.mark.parametrize("bad", [0, 65, -1, 3.5, True, "many", None])
def test_an_invalid_value_counts_as_unset(bad):
    limits = agent_limits(cfg(max_agents=15), {"max_agents": bad, "max_parallel": bad})
    assert limits.max_agents == 15 and limits.sources["max_agents"] == "config"
    assert limits.max_parallel == 4


def test_clean_override_keeps_only_valid_keys():
    assert clean_override({"max_agents": 9, "max_parallel": 20, "dynamic": True, "x": 1}) == {"max_agents": 9}
    assert clean_override({"max_agents": AUTO, "max_parallel": 2}) == {"max_agents": AUTO, "max_parallel": 2}
    assert clean_override(None) == {}


def test_check_settings_refuses_what_no_run_can_use():
    check_settings({"max_agents": 8}, {"max_parallel": 4})  # fine
    with pytest.raises(ValueError, match="ultracode.max_agents"):
        check_settings({"max_agents": MAX_AGENTS_CAP + 1}, {})
    with pytest.raises(ValueError, match="autonomy.agents.max_parallel"):
        check_settings({}, {"max_parallel": HARD_MAX_PARALLEL + 1})


def test_the_session_limits_read_the_sessions_metadata():
    session = SimpleNamespace(stored=SimpleNamespace(meta={"agent_limits": {"max_agents": 6}}))
    assert session_limits(cfg(max_agents=20), session).max_agents == 6
    session.stored.meta = {"agent_limits": {"max_agents": "junk"}}
    assert session_limits(cfg(max_agents=20), session).max_agents == 20


# ── the words ────────────────────────────────────────────────────────


def test_the_words_a_user_types():
    assert parse([]) == {} and parse(["status"]) == {}
    assert parse(["20"]) == {"max_agents": 20}
    assert parse(["auto"]) == {"max_agents": AUTO}
    assert parse(["parallel", "2"]) == {"max_parallel": 2}
    assert parse(["reset"]) is None


@pytest.mark.parametrize("words", [["0"], ["65"], ["soon"], ["parallel"], ["parallel", "9"], ["1", "2"]])
def test_an_unknown_word_is_refused(words):
    with pytest.raises(MaxAgentsError):
        parse(words)


# ── the command ──────────────────────────────────────────────────────


async def test_status_names_the_limits_and_their_source(tmp_path, monkeypatch):
    server, live = await seed(tmp_path, monkeypatch, Recording())
    out = (await cmd(server, "/maxagents", live.session_id))["output"]
    assert "up to 12 (default)" in out and "4 (default) running at once" in out
    await server.close()


async def test_a_number_is_saved_and_applies_at_once(tmp_path, monkeypatch):
    server, live = await seed(tmp_path, monkeypatch, Recording())
    user_config_path().parent.mkdir(parents=True, exist_ok=True)
    user_config_path().write_text("ultracode:\n  min_scope: small\nautonomy:\n  agents:\n    max_parallel: 5\n")
    res = await cmd(server, "/maxagents 20", live.session_id)
    assert "Saved in" in res["output"] and res["agent_limits"]["max_agents"] == 20
    data = confio.read_yaml(user_config_path())
    assert data["ultracode"] == {"min_scope": "small", "max_agents": 20}
    assert data["autonomy"]["agents"]["max_parallel"] == 5  # another section's key survives
    assert server.config.ultracode["max_agents"] == 20  # the running gateway took it
    # the parallel limit writes into its own section and keeps max_agents
    res = await cmd(server, "/maxagents parallel 2", live.session_id)
    assert res["agent_limits"]["max_parallel"] == 2
    data = confio.read_yaml(user_config_path())
    assert data["ultracode"]["max_agents"] == 20 and data["autonomy"]["agents"]["max_parallel"] == 2
    await server.close()


async def test_a_session_setting_is_not_saved_and_reset_drops_it(tmp_path, monkeypatch):
    server, live = await seed(tmp_path, monkeypatch, Recording())
    res = await cmd(server, "/maxagents parallel 2 --session", live.session_id)
    assert "For this session only" in res["output"] and res["agent_limits"]["max_parallel"] == 2
    assert live.stored.meta["agent_limits"] == {"max_parallel": 2}
    assert not user_config_path().exists()
    await cmd(server, "/maxagents 9 --session", live.session_id)
    assert live.stored.meta["agent_limits"] == {"max_parallel": 2, "max_agents": 9}  # one is kept with the other
    res = await cmd(server, "/maxagents reset --session", live.session_id)
    assert "agent_limits" not in live.stored.meta and res["agent_limits"]["max_agents"] == 12
    await server.close()


async def test_bad_input_prints_the_usage_and_changes_nothing(tmp_path, monkeypatch):
    server, live = await seed(tmp_path, monkeypatch, Recording())
    for line in ("/maxagents 0", "/maxagents 99", "/maxagents parallel 9", "/maxagents 1 2", "/maxagents reset"):
        assert "/maxagents" in (await cmd(server, line, live.session_id))["output"], line
    assert not user_config_path().exists()
    await server.close()
    bare, _ = make_server(tmp_path / "bare", monkeypatch)
    assert "No active session" in (await cmd(bare, "/maxagents 3 --session"))["output"]
    await bare.close()
