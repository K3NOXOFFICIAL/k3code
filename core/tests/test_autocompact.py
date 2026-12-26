"""/autocompact: set when a session compacts on its own (auto, off, a token limit or a share of the window)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from k3code import confio
from k3code.commands.autocompact_cmd import AutoCompactError, parse_changes
from k3code.config import Settings
from k3code.context_budget import AutoCompact, autocompact_policy, compact_threshold
from k3code.paths import user_config_path
from m1cmd_helpers import cmd, make_server
from test_auto_compaction import Recording, seed

# ── the setting words ─────────────────────────────────────────────────


def test_the_words_a_user_types_become_context_keys():
    auto = {"autocompact": None, "compact_at_tokens": None, "compact_at_ratio": None}
    assert parse_changes("auto") == auto
    assert parse_changes("AUTO") == auto
    assert parse_changes("off") == {"autocompact": False}
    assert parse_changes("on") == {"autocompact": None}  # on again at the limit it had
    assert parse_changes("120k")["compact_at_tokens"] == 120_000
    assert parse_changes("1.5m")["compact_at_tokens"] == 1_500_000
    assert parse_changes("150,000")["compact_at_tokens"] == 150_000
    assert parse_changes("60%") == {"autocompact": None, "compact_at_tokens": None, "compact_at_ratio": 0.6}
    assert parse_changes("reset") is None


@pytest.mark.parametrize("word", ["soon", "12x", "-5", "", "k"])
def test_an_unknown_word_is_refused(word):
    with pytest.raises(AutoCompactError):
        parse_changes(word)


def test_limits_that_would_compact_every_turn_or_never_are_refused():
    with pytest.raises(AutoCompactError, match="at least 2,000"):
        parse_changes("500")
    with pytest.raises(AutoCompactError, match="write 60%"):  # a bare small number is most likely a percentage
        parse_changes("60")
    for pct in ("5%", "99%", "0%"):
        with pytest.raises(AutoCompactError, match="between 10% and 95%"):
            parse_changes(pct)


# ── the policy ────────────────────────────────────────────────────────


def test_the_policy_reads_the_config_and_a_session_overrides_it_as_a_whole():
    cfg = SimpleNamespace(models={}, context={})
    assert autocompact_policy(cfg) == AutoCompact()
    assert compact_threshold(cfg, "claude-x") == 140_000
    cfg.context = {"autocompact": False, "compact_at_tokens": 50_000}
    assert autocompact_policy(cfg) == AutoCompact(enabled=False, tokens=50_000)
    cfg.context = {"compact_at_ratio": 0.5}
    assert compact_threshold(cfg, "claude-x") == 100_000
    session = {"enabled": True, "tokens": 30_000, "ratio": None}
    assert compact_threshold(cfg, "claude-x", autocompact_policy(cfg, session)) == 30_000
    assert autocompact_policy(cfg, {"enabled": False, "tokens": None, "ratio": None}).mode == "off"


def test_a_value_that_is_no_positive_number_counts_as_unset():
    cfg = SimpleNamespace(models={}, context={"compact_at_tokens": "lots", "compact_at_ratio": 7})
    assert autocompact_policy(cfg) == AutoCompact()


def test_the_config_refuses_bad_values_when_it_loads_not_inside_a_turn():
    Settings(context={"autocompact": False, "compact_at_tokens": 90_000})
    Settings(context={"compact_at_ratio": 0.6, "keep_messages": 8})
    Settings(context={"compact_at_tokens": 0})  # "not set", as it always was
    for bad in (
        {"autocompact": "no"},
        {"compact_at_tokens": "150k"},
        {"compact_at_tokens": -5},
        {"compact_at_ratio": 0},
        {"compact_at_ratio": 1.5},
        {"compact_at_ratio": "high"},
        {"keep_messages": 0},
        {"compact_input_chars": "60k"},
    ):
        with pytest.raises(ValueError, match="context\\."):
            Settings(context=bad)


# ── the command ───────────────────────────────────────────────────────


async def test_status_says_when_the_session_compacts(tmp_path, monkeypatch):
    server, live = await seed(tmp_path, monkeypatch, Recording())
    out = (await cmd(server, "/autocompact", live.session_id))["output"]
    assert "Auto-compact is on, auto: at 70% of the window" in out
    assert "left before it compacts" in out
    await server.close()


async def test_a_limit_is_saved_in_the_user_config_and_applies_at_once(tmp_path, monkeypatch):
    server, live = await seed(tmp_path, monkeypatch, Recording(), context={"keep_messages": 6})
    res = await cmd(server, "/autocompact 3k --global", live.session_id)
    assert "Saved in" in res["output"] and "at 3,000 tokens" in res["output"]
    assert confio.read_yaml(user_config_path())["context"] == {"compact_at_tokens": 3000}
    assert res["autocompact"]["mode"] == "tokens" and res["autocompact"]["threshold"] == 3000
    assert server.config.context["compact_at_tokens"] == 3000  # the running gateway took it
    assert await server._maybe_compact(live) > 0  # the seeded history is ~8k tokens
    await server.close()


async def test_the_other_context_keys_survive_a_change(tmp_path, monkeypatch):
    server, live = await seed(tmp_path, monkeypatch, Recording())
    user_config_path().parent.mkdir(parents=True, exist_ok=True)
    user_config_path().write_text("context:\n  keep_messages: 5\n  compact_at_ratio: 0.5\nmodels: {}\n")
    await cmd(server, "/autocompact 200k --global", live.session_id)
    assert confio.read_yaml(user_config_path())["context"] == {"keep_messages": 5, "compact_at_tokens": 200_000}
    await cmd(server, "/autocompact auto --global", live.session_id)
    assert confio.read_yaml(user_config_path())["context"] == {"keep_messages": 5}
    await cmd(server, "/autocompact off --global", live.session_id)
    assert confio.read_yaml(user_config_path())["context"] == {"keep_messages": 5, "autocompact": False}
    await server.close()


async def test_off_compacts_nothing_on_its_own_and_on_restores_the_limit(tmp_path, monkeypatch):
    server, live = await seed(tmp_path, monkeypatch, Recording())
    await cmd(server, "/autocompact 3k", live.session_id)
    await cmd(server, "/autocompact off", live.session_id)
    before = len(live.stored.messages)
    assert await server._maybe_compact(live) == 0 and len(live.stored.messages) == before
    out = (await cmd(server, "/autocompact", live.session_id))["output"]
    assert out.startswith("Auto-compact is off")
    res = await cmd(server, "/autocompact on", live.session_id)
    assert "at 3,000 tokens" in res["output"]
    assert await server._maybe_compact(live) > 0
    await server.close()


async def test_a_session_setting_is_not_saved_and_reset_drops_it(tmp_path, monkeypatch):
    server, live = await seed(tmp_path, monkeypatch, Recording(), context={"compact_at_tokens": 3000})
    res = await cmd(server, "/autocompact off --session", live.session_id)
    assert "For this session only" in res["output"] and res["autocompact"]["session_only"]
    assert not user_config_path().exists() or "autocompact" not in confio.read_yaml(user_config_path()).get(
        "context", {}
    )
    assert live.stored.meta["autocompact"]["enabled"] is False
    assert await server._maybe_compact(live) == 0
    # a session setting built on the session's own: the limit it had stays
    await cmd(server, "/autocompact 40% --session", live.session_id)
    assert live.stored.meta["autocompact"] == {"enabled": True, "tokens": None, "ratio": 0.4}
    await cmd(server, "/autocompact reset --session", live.session_id)
    assert "autocompact" not in live.stored.meta
    assert await server._maybe_compact(live) > 0  # the config's 3000 again
    await server.close()


async def test_bad_input_prints_the_usage_and_changes_nothing(tmp_path, monkeypatch):
    server, live = await seed(tmp_path, monkeypatch, Recording())
    for line in (
        "/autocompact soon",
        "/autocompact 10",
        "/autocompact 1 2",
        "/autocompact --bogus",
        "/autocompact reset --global",
    ):
        out = (await cmd(server, line, live.session_id))["output"]
        assert "/autocompact" in out, line
    assert not user_config_path().exists()
    await server.close()
    bare, _ = make_server(tmp_path / "bare", monkeypatch)  # no session was ever created in this gateway
    assert "No active session" in (await cmd(bare, "/autocompact 60% --session"))["output"]
    await bare.close()


# ── /compact ──────────────────────────────────────────────────────────


# ── what a summarizer reads ───────────────────────────────────────────


# ── what the clients are told ─────────────────────────────────────────


async def test_session_usage_reports_the_context_the_status_bar_draws(tmp_path, monkeypatch):
    from m1cmd_helpers import rpc

    server, live = await seed(tmp_path, monkeypatch, Recording(), context={"compact_at_tokens": 5000})
    res = (await rpc(server, "session.usage", {"session_id": live.session_id}))["result"]
    assert res["context_max"] == 128_000 and res["context_estimated"] is True
    assert res["autocompact_at"] == 5000
    await cmd(server, "/autocompact off --session", live.session_id)
    assert (await rpc(server, "session.usage", {"session_id": live.session_id}))["result"]["autocompact_at"] is None
    await server.close()


# ── what the status says ──────────────────────────────────────────────


def test_a_share_with_a_decimal_is_shown_as_typed_and_a_typo_of_a_limit_is_refused():
    from k3code.commands.autocompact_cmd import describe

    cfg = SimpleNamespace(models={}, context={"compact_at_ratio": 0.605})
    assert "at 60.5% of the window" in describe(autocompact_policy(cfg), cfg, "claude-x")  # not "60%" or "61%"
    assert parse_changes("60.5%")["compact_at_ratio"] == 0.605
    assert parse_changes("10m")["compact_at_tokens"] == 10_000_000
    for word in ("120000k", "11m", "99999999999"):  # 120k with the k typed in front of the zeros, and so on
        with pytest.raises(AutoCompactError, match="at most 10,000,000"):
            parse_changes(word)


async def test_a_change_is_for_this_session_and_global_is_for_it_and_new_ones(tmp_path, monkeypatch):
    server, live = await seed(tmp_path, monkeypatch, Recording())
    res = await cmd(server, "/autocompact 3k", live.session_id)
    assert "For this session only" in res["output"] and res["autocompact"]["session_only"]
    assert not user_config_path().exists()
    res = await cmd(server, "/autocompact 4k --global", live.session_id)
    assert "Saved in" in res["output"] and "at 4,000 tokens" in res["output"]
    assert "your other sessions keep their own setting" in res["output"]
    await cmd(server, "/autocompact reset", live.session_id)  # back to the default, which is now 4k
    assert "at 4,000 tokens" in (await cmd(server, "/autocompact", live.session_id))["output"]
    await server.close()
