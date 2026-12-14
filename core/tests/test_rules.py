"""Tests for the permission rule engine (evaluate/from_config/expand)."""

from __future__ import annotations

from k3code.permissions import rules


def _r(tool: str, pattern: str, action: str) -> rules.Rule:
    return rules.Rule(tool=tool, pattern=pattern, action=action)  # type: ignore[arg-type]


def test_default_when_nothing_matches() -> None:
    assert rules.evaluate("bash", "rm -rf x", []).action == "ask"
    assert rules.evaluate("bash", "rm -rf x", [], default="deny").action == "deny"


def test_simple_match() -> None:
    rs = [_r("bash", "git status*", "allow")]
    assert rules.evaluate("bash", "git status -s", rs).action == "allow"
    assert rules.evaluate("bash", "git push", rs).action == "ask"


def test_most_specific_wins() -> None:
    rs = [_r("bash", "git*", "deny"), _r("bash", "git status*", "allow")]
    assert rules.evaluate("bash", "git status -s", rs).action == "allow"
    rs_rev = [_r("bash", "git status*", "allow"), _r("bash", "git*", "deny")]
    assert rules.evaluate("bash", "git status -s", rs_rev).action == "allow"


def test_deny_beats_allow_at_same_specificity() -> None:
    rs = [_r("bash", "git push*", "allow"), _r("bash", "git push*", "deny")]
    assert rules.evaluate("bash", "git push origin", rs).action == "deny"


def test_later_ruleset_wins_same_action() -> None:
    rs = [_r("bash", "git push*", "ask"), _r("bash", "git push*", "ask")]
    assert rules.evaluate("bash", "git push origin", rs) is rs[1]


def test_tool_wildcard_matches() -> None:
    rs = [_r("*", "*", "ask")]
    assert rules.evaluate("anything", "whatever", rs).action == "ask"


def test_tool_name_is_matched_as_pattern() -> None:
    rs = [_r("read", "*", "deny")]
    assert rules.evaluate("read", "/etc/passwd", rs).action == "deny"
    assert rules.evaluate("write", "/etc/passwd", rs).action == "ask"


def test_invalid_action_rejected() -> None:
    try:
        _r("bash", "*", "sometimes")
    except ValueError:
        return
    raise AssertionError("expected ValueError")


def test_from_config_string_and_object() -> None:
    parsed = rules.from_config({"bash": "ask", "edit": {"/a/**": "allow"}})
    assert parsed == [_r("bash", "*", "ask"), _r("edit", "/a/**", "allow")]


def test_merge_preserves_order() -> None:
    a = [_r("bash", "*", "ask")]
    b = [_r("bash", "git*", "allow")]
    assert rules.merge(a, b) == a + b


def test_expand_tilde_and_home() -> None:
    assert rules.expand("~") == rules.expand("$HOME")
    assert rules.expand("~/docs/*").endswith("/docs/*")
    assert rules.expand("$HOME/docs/*").endswith("/docs/*")
    assert rules.expand("docs/*") == "docs/*"
    assert rules.expand("~/x") != "~/x"
    assert rules.expand("/abs/*") == "/abs/*"


def test_from_config_expands_paths() -> None:
    parsed = rules.from_config({"edit": {"~/proj/**": "allow"}})
    assert len(parsed) == 1
    assert parsed[0].pattern.endswith("/proj/**")


def _evaluate_by_regex(tool: str, pattern: str, ruleset: list[rules.Rule]) -> rules.Rule:
    """rules.evaluate as it was before the exact-tool-name shortcut: every tool name goes through wildcard.match."""
    from k3code.permissions import wildcard

    best, best_key, vetoes = None, (-1, -1, -1, -1), []
    for index, rule in enumerate(ruleset):
        if not wildcard.match(tool, rule.tool):
            continue
        if rule.tool == "*" and rule.pattern == "*":
            specificity = 0
        elif rule.tool == "*":
            specificity = len(rule.pattern)
        else:
            specificity = 100_000 + len(rule.pattern)
        if not wildcard.match(pattern, rule.pattern):
            continue
        key = (specificity, rule.layer, rules.ACTION_RANK[rule.action], index)
        if rule.action == "deny" and rule.layer in (rules.USER_LAYER, rules.SESSION_LAYER):
            vetoes.append((key, rule))
        if key >= best_key:
            best, best_key = rule, key
    if best is None:
        return rules.Rule(tool=tool, pattern="*", action="ask")
    if best.action == "allow" and best.layer == rules.PROJECT_LAYER and vetoes:
        return max(vetoes, key=lambda v: v[0])[1]
    return best


def test_evaluate_tool_fast_path_picks_the_same_rule() -> None:
    """evaluate's exact-tool-name shortcut picks the rule the wildcard match alone picks: random rulesets of exact,
    wildcard and catch-all tool names over every layer and action, against tools that equal, match or miss them."""
    import random

    rng = random.Random(20261214)
    tools = ["bash", "read", "edit", "mcp__fs__read", "*", "mcp__fs__*", "b?sh", "bash *", "re*", "a\\b"]
    patterns = ["*", "ls *", "git status*", "ls", "/etc/*", "a?c"]
    for _ in range(5_000):
        ruleset = [
            rules.Rule(rng.choice(tools), rng.choice(patterns), rng.choice(["allow", "ask", "deny"]), rng.randint(0, 3))
            for _ in range(rng.randint(0, 8))
        ]
        tool = rng.choice(["bash", "read", "edit", "mcp__fs__read", "b?sh", "*", "a/b", "bash\n"])
        value = rng.choice(["ls", "ls -la", "git status", "/etc/x", "abc", "*"])
        fast = rules.evaluate(tool, value, ruleset)
        slow = _evaluate_by_regex(tool, value, ruleset)
        assert (fast, fast.layer) == (slow, slow.layer), (tool, value, ruleset)
