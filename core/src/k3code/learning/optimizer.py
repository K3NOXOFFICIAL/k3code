"""Self-optimizer: metrics → config/prompt overlay proposals → A/B experiment → keep or auto-rollback.

How an experiment is judged
---------------------------
Only one experiment runs at a time (:meth:`Experiments.start` refuses a second): the score is one global
measurement, so two overlays live at once would each be judged on the other's effect.

Every session is one sample: its score is :func:`session_score` over that session's turns and usage rows. The headline
is the turn success rate (issue #140): a turn succeeded when it finished, was not undone (/undo, /retry) and not
stopped by the user, its last test/check did not fail and the goal judge did not call it blocked
(``decisions.turn_passed``). A turn still waiting for a possible /undo is not scored. Merely finishing used to count as
success (``turn_completion_rate``, kept as a secondary metric only). The rest of the score: escalation rate, loop
guards, approval prompts, and tokens per turn against the control arm's tokens per turn, rewarded as well as
penalised. The two arms are:

- ``concurrent`` (prompt overlays, and config overlays whose every key is in ``PER_SESSION_PATHS``): each session is
  assigned to ``treatment`` or ``control`` by a hash of the experiment id and the session id (:func:`arm`, 50/50).
  Control sessions are built without the overlay: a prompt overlay is left out of their system prompt
  (:func:`overlay_prompt`), and a config overlay is not written to the shared config at all; a treatment session's
  build reads its settings through :func:`session_settings`, which adds the patch. Both arms see the same period. A
  config overlay that is kept is then written to the config for every session.
- ``before_after`` (config overlays with a key outside ``PER_SESSION_PATHS``): such a key is read by something every
  session shares (the tier routers, side calls outside any session, the per-project ranker), so it cannot be held
  back from some sessions. The overlay rewrites the shared config and the live settings; control is the sessions of
  the week before the start, treatment the sessions since; a session seen in both is left out of the treatment. The
  experiment records why (``design_note``).

After ``target_sessions`` counted sessions the difference ``mean(treatment) - mean(control)`` gets a 95% percentile
bootstrap interval (:func:`bootstrap_ci`, ``BOOTSTRAP_RESAMPLES`` resamples, seeded from the experiment id, so the
judgement is reproducible). The rule (:func:`decide`), in this order:

1. Fewer than ``MIN_SESSIONS_PER_ARM`` sessions in either arm: no decision; the experiment keeps running. Still too
   few after ``MAX_WINDOW_FACTOR`` times its target: ``inconclusive``.
2. Upper bound below 0 (the overlay is clearly worse): ``rolled_back``.
3. Lower bound above ``-ROLLBACK_MARGIN`` (worse by less than the margin at most): ``kept``.
4. Otherwise ``inconclusive``: the data cannot tell, so the old value is restored (the conservative choice).
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
import math
import os
import random
import re
import secrets
import time
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from k3code import confio
from k3code.autonomy import autonomy_cfg
from k3code.autonomy.proposals import Proposal, ProposalStore, dedup_key
from k3code.learning import learning_cfg
from k3code.learning.decisions import DecisionLog
from k3code.learning.updateconfig import PatchRejected, check_patch, merge_patch
from k3code.paths import ensure_private_dir, home, private_file

log = logging.getLogger(__name__)

#: Non-inferiority margin: an overlay is kept only when it is, with 95% confidence, at most this much worse.
ROLLBACK_MARGIN = 0.02
#: Sessions each arm needs before an experiment is judged at all.
MIN_SESSIONS_PER_ARM = 10
#: An experiment that still lacks the minimum after this many times its target sessions ends inconclusive.
MAX_WINDOW_FACTOR = 3
BOOTSTRAP_RESAMPLES = 1000
CONFIDENCE = 0.95
#: Turn outcomes the scope gate's verdicts are checked against: "done" (the turn completed) and "error" (it failed).
#: This is turn completion, not success (an undone or test-failing turn still "completed"): it feeds the scope accuracy
#: and the secondary ``turn_completion_rate`` only; the score reads ``turn_success_rate``. "outage" (providers
#: unreachable), "interrupted" (the user stopped it) and "needs_input" (a budget or loop guard paused it) say nothing
#: either way, so they are not judged.
VERIFIED_OUTCOMES = ("done", "error")
#: Weight of the turn failure rate (1 - turn success rate) in the score: a session whose every turn was undone loses a
#: full point, as much as one whose every call escalated.
SUCCESS_WEIGHT = 1.0
#: Kinds never moved down a tier by the optimizer (the user's own work), and the calls a kind needs first.
TIER_DOWN_EXCLUDED = frozenset({"interactive_turn", "subagent", "plan", "review", "advisor"})
TIER_DOWN_MIN_CALLS = 10
#: Cost term: a change must buy this many quality points (as a fraction: 0.005 = half a point) per percent of extra
#: tokens. +1 point for +30% tokens is rejected (0.01 < 0.15); +10 points for +5% tokens is kept (0.10 >= 0.025).
COST_WEIGHT = 0.5
#: An experiment still active after this many days is rolled back as ``expired``: its A/B window never filled, and
#: it must not block every later experiment (one runs at a time).
EXPERIMENT_MAX_DAYS = 14.0
#: Finished experiments (rolled back, inconclusive, expired, not applied) kept in experiments.json; older ones are
#: dropped when a new one starts. Active and kept ones are never dropped: a kept one holds what its rollback restores.
MAX_FINISHED_EXPERIMENTS = 200


def check_prices(prices: Any) -> None:
    """Raise ValueError, starting with the bad key, unless ``prices`` has the shape :func:`call_cost` reads."""
    if not isinstance(prices, dict):
        raise ValueError(": must be a mapping {model: {in: USD per 1M input tokens, out: ..., cache_read: ...}}")
    for model, price in prices.items():
        if not isinstance(price, dict):
            raise ValueError(f".{model}: must be a mapping with in and out")
        for key in ("in", "out"):
            if key not in price:
                raise ValueError(f".{model}.{key}: missing (USD per 1M tokens)")
        for key, val in price.items():
            if key not in ("in", "out", "cache_read"):
                raise ValueError(f".{model}.{key}: unknown key (known: cache_read, in, out)")
            if isinstance(val, bool) or not isinstance(val, int | float) or not 0 <= val < math.inf:
                raise ValueError(f".{model}.{key}: must be a finite number >= 0")


def call_cost(row: dict[str, Any], prices: dict[str, Any] | None) -> float | None:
    """USD cost of one call row: what the provider reported, else priced from ``prices``
    (``learning.optimizer.prices``: ``{model: {"in": USD per 1M input tokens, "out": ..., "cache_read": ...}}``,
    ``cache_read`` optional); None when neither is known. There is no built-in price table: a model nobody priced is
    compared by tokens."""
    if row.get("cost_usd") is not None:
        return float(row["cost_usd"])
    price = (prices or {}).get(row.get("model") or "")
    if not isinstance(price, dict) or "in" not in price or "out" not in price:
        return None
    tokens_in, tokens_out = int(row.get("tokens_in") or 0), int(row.get("tokens_out") or 0)
    cached = min(int(row.get("cache_read") or 0), tokens_in)  # prompt tokens include the cached ones
    cache_rate = float(price.get("cache_read", price["in"]))
    return ((tokens_in - cached) * float(price["in"]) + cached * cache_rate + tokens_out * float(price["out"])) / 1e6


#: What the optimizer may change: an allowlist of settings it tunes. Every config overlay must stay inside it.
TUNABLE_PATHS = (
    "task_tiers",
    "learning.rank_threshold",
    "router.max_inline_wait",
    "autonomy.gate_modes",
    "context.tool_output_chars",
    "context.memory_chars",
    "context.skill_prompt_limit",
    "context.compact_input_chars",
)
#: Tunable settings a session's own build reads (its agent loop, system prompt, compaction and scope gate), so a config
#: overlay on them alone can be given to the treatment arm only (:func:`session_settings`). The other tunables are read
#: by what every session shares: ``task_tiers`` by the tier routers and by side calls made outside any session,
#: ``router.*`` by routers built once for all sessions, ``learning.rank_threshold`` by the per-project ranker.
PER_SESSION_PATHS = (
    "context.tool_output_chars",
    "context.memory_chars",
    "context.skill_prompt_limit",
    "context.compact_input_chars",
    "autonomy.gate_modes",
)
#: Hard exclusions, checked first and never overridden: permissions, the sandbox, halt, spend and turn caps and
#: deadlines, notification channels, and the optimizer's own gates (learning.optimizer.*, learning.enabled).
EXCLUDED_SEGMENTS = frozenset(
    {
        "permissions",
        "permission_mode",
        "headless_permission",
        "hardline",
        "sandbox",
        "daemon",
        "halt",
        "budget",
        "budgets",
        "max_turns",
        "deadline",
        "reliability",
        "notify",
        "notification",
        "notifications",
        "channel",
        "ntfy",
        "telegram",
        "optimizer",
        "enabled",
    }
)


# ── metrics ────────────────────────────────────────────────────────────────


def collect(
    usage_rows: list[dict[str, Any]],
    log: DecisionLog,
    scope_rows: list[dict[str, Any]],
    *,
    since: float = 0.0,
    until: float | None = None,
    prices: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Aggregate raw rows in [since, until) into rates. ``usage_rows`` are dicts with the usage ``events`` columns;
    ``prices`` is ``learning.optimizer.prices`` (see :func:`call_cost`)."""
    until = until if until is not None else float("inf")
    ev = [r for r in usage_rows if since <= r["ts"] < until]
    outcomes = _turn_outcomes(log, since, until)
    sessions = {r["session"] for r in ev if r["session"]}
    n_sess = max(1, len(sessions))
    calls = [r for r in ev if r["kind"] == "call"]
    by_tier: dict[str, dict[str, int]] = {}
    for r in calls:
        by_tier.setdefault(r["tier"] or "main", _tier_row())["calls"] += 1
    esc_kinds: dict[str, int] = {}
    for r in ev:
        # "escalated" is a quality signal (the attempt stalled); a provider outage is its own kind and not counted here
        if r["kind"] == "escalated":
            esc_kinds[r["task_kind"]] = esc_kinds.get(r["task_kind"], 0) + 1
            src = (r["detail"] or "").split("->")[0]
            by_tier.setdefault(src or "cheap", _tier_row())["escalated"] += 1
        elif r["kind"] == "loop_guard":  # on every tier; rows from before the tier was recorded came from cheap starts
            by_tier.setdefault(r.get("tier") or "cheap", _tier_row())["loop_guard"] += 1
    for t in by_tier.values():
        t["rate"] = round(t["escalated"] / t["calls"], 3) if t["calls"] else 0.0
        t["loop_guard_rate"] = round(t["loop_guard"] / t["calls"], 3) if t["calls"] else 0.0
    total_calls = max(1, len(calls))
    # M1: tokens per tier, per task kind and per turn (every call row counts, whatever the provider reported)
    tokens_by_tier: dict[str, int] = {}
    tokens_by_kind: dict[str, int] = {}
    kind_tier: dict[str, dict[str, dict[str, int]]] = {}  # kind -> tier -> {"calls", "tokens"}
    turns: set[str] = set()
    for r in calls:
        n = int(r.get("tokens_in") or 0) + int(r.get("tokens_out") or 0)
        tier = r["tier"] or "main"
        tokens_by_tier[tier] = tokens_by_tier.get(tier, 0) + n
        if r["task_kind"]:
            tokens_by_kind[r["task_kind"]] = tokens_by_kind.get(r["task_kind"], 0) + n
            cell = kind_tier.setdefault(r["task_kind"], {}).setdefault(tier, {"calls": 0, "tokens": 0})
            cell["calls"] += 1
            cell["tokens"] += n
        if r.get("turn"):
            turns.add(r["turn"])
    call_tokens = sum(tokens_by_tier.values())
    costs = [call_cost(r, prices) for r in calls]
    # dollars only when every call is priced: a partly priced total would make the unpriced model look free
    cost = sum(c for c in costs if c is not None) if calls and None not in costs else None
    props = [d for d in log.query("proposal", since=since) if d["ts"] < until]
    acc = sum(1 for d in props if d["choice"] == "accept")
    verdicts: dict[str, dict[str, Any]] = {}
    for r in scope_rows:
        if not (since <= r.get("ts", 0) < until):
            continue
        if r["type"] == "verdict":
            verdicts[r["hash"]] = r
        elif r["type"] == "outcome" and r["hash"] in verdicts:
            verdicts[r["hash"]]["outcome"] = r["outcome"]
    judged = [v for v in verdicts.values() if v.get("outcome") in VERIFIED_OUTCOMES]
    passed = sum(1 for v in judged if v["outcome"] == "done")
    wrong = sum(1 for v in judged if v["verdict"].get("scope") in ("trivial", "small") and v["outcome"] != "done")
    return {
        "sessions": len(sessions),
        "calls": len(calls),
        "escalation_rate": round(sum(1 for r in ev if r["kind"] == "escalated") / total_calls, 3),
        "failure_rate": round(sum(1 for r in ev if r["kind"] in ("failover",)) / total_calls, 3),
        "approval_prompts_per_session": round(sum(1 for r in ev if r["kind"] == "approval") / n_sess, 2),
        # GOAL D2 reads this one: prompts per turn, whose fall (>= 40 %) after learned rules were accepted is the goal
        "approvals_per_turn": round(sum(1 for r in ev if r["kind"] == "approval") / len(turns), 3) if turns else None,
        "loop_guard_per_session": round(sum(1 for r in ev if r["kind"] == "loop_guard") / n_sess, 3),
        "waits_per_session": round(sum(1 for r in ev if r["kind"] in ("retry", "pause")) / n_sess, 2),
        "proposals_decided": len(props),
        "proposal_accept_rate": round(acc / len(props), 3) if props else None,
        "scope_judged": len(judged),
        "scope_accuracy": round(1 - wrong / len(judged), 3) if judged else None,
        # secondary: the share of gated tasks that merely finished; the score reads turn_success_rate
        "turn_completion_rate": round(passed / len(judged), 3) if judged else None,
        **_success_metrics(outcomes),
        "outage_rate": round(sum(1 for r in ev if r["kind"] == "outage") / total_calls, 3),
        "tiers": by_tier,
        "escalated_kinds": esc_kinds,
        "tokens": call_tokens,
        "turns": len(turns),
        "tokens_per_turn": round(call_tokens / len(turns), 1) if turns else None,
        "cost_usd": round(cost, 6) if cost is not None else None,
        "cost_per_turn": round(cost / len(turns), 6) if cost is not None and turns else None,
        "cost_basis": "usd" if cost is not None else "tokens",
        "tokens_by_tier": tokens_by_tier,
        "tokens_by_kind": tokens_by_kind,
        "kind_tier": kind_tier,
        "per_session": _per_session(ev, outcomes, prices),
    }


def _turn_outcomes(log: Any, since: float, until: float) -> list[dict[str, Any]]:
    """The decision log's turn outcomes in [since, until) (``DecisionLog.turn_outcomes``); none from a log without
    them."""
    read = getattr(log, "turn_outcomes", None)
    if read is None:
        return []
    return read(since=since, until=None if until == float("inf") else until)


#: Why a scored turn failed, in the order :func:`failure_reason` checks them.
FAILURE_REASONS = ("interrupted", "undone", "unfinished", "test_failed", "blocked")


def failure_reason(row: dict[str, Any]) -> str:
    """The first reason a failed turn failed (one of ``FAILURE_REASONS``)."""
    if row.get("interrupted"):
        return "interrupted"
    if row.get("undone"):
        return "undone"
    if row.get("status") != "done":
        return "unfinished"
    if (row.get("gate") or row.get("test")) == "failed":
        return "test_failed"
    return "blocked"


def _success_metrics(outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    """The headline success rate over the scored turns, how many are still pending, and why the others failed."""
    scored = [o for o in outcomes if o["passed"] is not None]
    failures = dict.fromkeys(FAILURE_REASONS, 0)
    for o in scored:
        if not o["passed"]:
            failures[failure_reason(o)] += 1
    return {
        "turn_success_rate": round(sum(1 for o in scored if o["passed"]) / len(scored), 3) if scored else None,
        "turns_scored": len(scored),
        "turns_pending": sum(1 for o in outcomes if o["pending"]),
        "turn_failures": failures,
        "approval_denials": sum(int(o.get("denials") or 0) for o in outcomes),
    }


def _tier_row() -> dict[str, int]:
    return {"calls": 0, "escalated": 0, "loop_guard": 0}


def _session_row() -> dict[str, int]:
    return dict.fromkeys(("calls", "escalated", "loop_guard", "approvals", "tokens", "turns", "scored", "passed"), 0)


def _per_session(
    ev: list[dict[str, Any]], outcomes: list[dict[str, Any]] | None = None, prices: dict[str, Any] | None = None
) -> dict[str, dict[str, Any]]:
    """Counts per session id (the A/B samples): calls, escalations, loop guards, approvals, call tokens, turns, and the
    scored turns (``scored``) of which ``passed`` succeeded. A session whose calls have a known USD cost also gets
    ``cost`` (the sum) and ``priced`` (how many calls had one); both are absent when nothing is priced."""
    out: dict[str, dict[str, Any]] = {}
    turns: dict[str, set[str]] = {}
    for r in ev:
        if not r["session"]:
            continue
        s = out.setdefault(r["session"], _session_row())
        if r["kind"] == "call":
            s["calls"] += 1
            s["tokens"] += int(r.get("tokens_in") or 0) + int(r.get("tokens_out") or 0)
            if (c := call_cost(r, prices)) is not None:
                s["cost"] = s.get("cost", 0.0) + c
                s["priced"] = s.get("priced", 0) + 1
            if r.get("turn"):
                turns.setdefault(r["session"], set()).add(r["turn"])
        elif r["kind"] == "escalated":
            s["escalated"] += 1
        elif r["kind"] == "loop_guard":
            s["loop_guard"] += 1
        elif r["kind"] == "approval":
            s["approvals"] += 1
    for sid, ts in turns.items():
        out[sid]["turns"] = len(ts)
    for o in outcomes or []:
        if o["passed"] is None or not o["session"]:
            continue
        s = out.setdefault(o["session"], _session_row())
        s["scored"] += 1
        s["passed"] += bool(o["passed"])
    return out


def accept_change(quality_gain: float, token_increase_pct: float) -> bool:
    """A tier-up or a gate-widening is kept only when its quality gain beats its cost.

    ``quality_gain`` is a fraction (0.10 = ten points); ``token_increase_pct`` is the extra tokens in percent.
    """
    return quality_gain >= COST_WEIGHT * max(0.0, token_increase_pct) / 100.0


def quality(m: dict[str, Any]) -> float:
    """Quality part of the score (higher is better), from the headline rates: the turn failure rate first (weighted
    ``SUCCESS_WEIGHT``; left out while no turn is scored), then escalations, loop guards and approval prompts.
    ``failure_rate`` (provider failovers) is an availability event, not quality, and is left out like the outage rate.
    ``turn_completion_rate`` is not read: finishing is not succeeding."""
    s = 1.0 - m["escalation_rate"] - 0.5 * min(1.0, m["loop_guard_per_session"])
    if m.get("turn_success_rate") is not None:
        s -= SUCCESS_WEIGHT * (1.0 - m["turn_success_rate"])
    s -= 0.02 * min(10.0, m["approval_prompts_per_session"])
    if m.get("proposal_accept_rate") is not None:
        s += 0.2 * (m["proposal_accept_rate"] - 0.5)
    if m.get("scope_accuracy") is not None:
        s += 0.2 * (m["scope_accuracy"] - 0.5)
    return s


def score(m: dict[str, Any], baseline: dict[str, Any] | None = None) -> float:
    """One comparable number (higher is better): the quality, minus a cost term against ``baseline``.

    The cost term is ``COST_WEIGHT`` for every 100% that tokens per turn grew over the baseline, and the same credit
    for every 100% they shrank; without a baseline (or without token data) the score is quality alone.
    """
    s = quality(m)
    if baseline is not None and m.get("cost_per_turn") and baseline.get("cost_per_turn"):
        # dollars when both sides are fully priced: a cheaper tier with more tokens can still be the cheaper run
        s -= COST_WEIGHT * (m["cost_per_turn"] / baseline["cost_per_turn"] - 1.0)
    elif baseline is not None and m.get("tokens_per_turn") and baseline.get("tokens_per_turn"):
        growth = m["tokens_per_turn"] / baseline["tokens_per_turn"] - 1.0
        s -= COST_WEIGHT * growth
    return round(s, 4)


# ── A/B judgement ──────────────────────────────────────────────────────────


def arm(xid: str, session_id: str) -> str:
    """The arm of ``session_id`` in experiment ``xid``: a stable 50/50 split (not ``hash()``, which is per process)."""
    digest = hashlib.sha256(f"{xid}:{session_id}".encode()).digest()
    return "treatment" if digest[0] & 1 else "control"


def _tokens_per_turn(stats: list[dict[str, int]]) -> float | None:
    turns = sum(s["turns"] for s in stats)
    tokens = sum(s["tokens"] for s in stats if s["turns"])
    return tokens / turns if turns and tokens else None


def _cost_per_turn(stats: list[dict[str, Any]]) -> float | None:
    turns = sum(s["turns"] for s in stats)
    cost = sum(s.get("cost", 0.0) for s in stats if s["turns"])
    return cost / turns if turns and cost else None


def arms_priced(treatment: list[dict[str, Any]], control: list[dict[str, Any]]) -> bool:
    """Both arms' sessions have a USD cost for every call, so the cost term can be dollars; if any call is unpriced the
    whole comparison stays in tokens (a model nobody priced must not look free)."""
    sessions = [s for s in (*treatment, *control) if s["calls"]]
    return bool(treatment and control) and all(s.get("priced", 0) == s["calls"] and s.get("cost") for s in sessions)


def session_score(
    s: dict[str, Any], ref_tokens_per_turn: float | None, ref_cost_per_turn: float | None = None
) -> float:
    """One session's score (higher is better): the per-session part of :func:`quality` (its turn failure rate, when
    it has scored turns, and its escalations, loop guards and approvals), minus ``COST_WEIGHT`` per 100% its tokens
    per turn lie above ``ref_tokens_per_turn`` (plus the same credit below it, capped at +100%).

    Proposal accept rate and scope accuracy are not per session (their rows carry no session id), so they stay out.
    A control arm stored before turn outcomes were recorded has no ``scored`` count: its sessions score as before.
    """
    calls = max(1, s["calls"])
    q = 1.0 - min(1.0, s["escalated"] / calls) - 0.5 * min(1.0, s["loop_guard"])
    if s.get("scored"):
        q -= SUCCESS_WEIGHT * (1.0 - s.get("passed", 0) / s["scored"])
    q -= 0.02 * min(10.0, s["approvals"])
    if ref_cost_per_turn and s["turns"] and s.get("cost"):  # the caller checked both arms are fully priced
        q -= COST_WEIGHT * min(1.0, s["cost"] / s["turns"] / ref_cost_per_turn - 1.0)
    elif ref_tokens_per_turn and s["turns"] and s["tokens"]:
        q -= COST_WEIGHT * min(1.0, s["tokens"] / s["turns"] / ref_tokens_per_turn - 1.0)
    return q


def success_rate(stats: list[dict[str, int]]) -> float | None:
    """The turn success rate over an arm's sessions (pooled over their scored turns); None when none is scored."""
    scored = sum(s.get("scored", 0) for s in stats)
    return round(sum(s.get("passed", 0) for s in stats) / scored, 3) if scored else None


def arm_scores(treatment: list[dict[str, int]], control: list[dict[str, int]]) -> tuple[list[float], list[float]]:
    """Per-session scores of both arms (sessions without a model call say nothing and are left out), with tokens per
    turn measured against the control arm's for both.

    The turn success term counts only when both arms have scored turns: a control arm stored before turn outcomes were
    recorded (a before/after experiment started by an older version) has none, and scoring only the treatment's
    failures would bias the judgement toward a rollback."""
    treatment = [s for s in treatment if s["calls"]]
    control = [s for s in control if s["calls"]]
    if not (any(s.get("scored") for s in treatment) and any(s.get("scored") for s in control)):
        treatment = [{**s, "scored": 0} for s in treatment]
        control = [{**s, "scored": 0} for s in control]
    ref = _tokens_per_turn(control)
    ref_cost = _cost_per_turn(control) if arms_priced(treatment, control) else None
    return [session_score(s, ref, ref_cost) for s in treatment], [session_score(s, ref, ref_cost) for s in control]


def bootstrap_ci(
    treatment: list[float], control: list[float], *, seed: int, resamples: int = BOOTSTRAP_RESAMPLES
) -> tuple[float, float]:
    """Percentile bootstrap interval (``CONFIDENCE``) of ``mean(treatment) - mean(control)``; deterministic per seed."""
    rng = random.Random(seed)
    nt, nc = len(treatment), len(control)
    diffs = sorted(
        sum(rng.choices(treatment, k=nt)) / nt - sum(rng.choices(control, k=nc)) / nc for _ in range(resamples)
    )
    cut = int((1.0 - CONFIDENCE) / 2 * resamples)
    return diffs[cut], diffs[resamples - 1 - cut]


def decide(treatment: list[float], control: list[float], *, seed: int) -> dict[str, Any]:
    """The decision rule of the module docstring. ``decision`` is None while either arm is below the minimum."""
    out: dict[str, Any] = {"n_treatment": len(treatment), "n_control": len(control), "decision": None}
    if min(len(treatment), len(control)) < MIN_SESSIONS_PER_ARM:
        return out
    lo, hi = bootstrap_ci(treatment, control, seed=seed)
    out["diff"] = round(sum(treatment) / len(treatment) - sum(control) / len(control), 4)
    out["ci"] = [round(lo, 4), round(hi, 4)]
    if hi < 0:
        out["decision"] = "rolled_back"
    elif lo > -ROLLBACK_MARGIN:
        out["decision"] = "kept"
    else:
        out["decision"] = "inconclusive"
    return out


# ── candidates ─────────────────────────────────────────────────────────────


def _tier_up_gain_and_cost(m: dict[str, Any], kind: str, escalated: int) -> tuple[float | None, float]:
    """Quality gain and token cost of moving ``kind`` from the cheap tier to main, from measured calls.

    Gain: the share of the kind's cheap-tier calls that stalled and would be rescued. Cost: the extra tokens the
    kind's cheap calls would cost at the main tier's measured tokens per call, as a share of all tokens. Without main-
    tier calls for the kind there is nothing measured to weigh, so the change is not proposed (None).
    """
    cells = (m.get("kind_tier") or {}).get(kind, {})
    cheap, main = cells.get("cheap"), cells.get("main")
    if not cheap or not main or not cheap["calls"] or not main["calls"]:
        return None, 0.0
    total = m.get("tokens") or 0
    if not total:
        return None, 0.0
    cheap_per = cheap["tokens"] / cheap["calls"]
    main_per = main["tokens"] / main["calls"]
    extra = cheap["calls"] * max(0.0, main_per - cheap_per)
    return min(1.0, escalated / cheap["calls"]), 100.0 * extra / total


def _planning_cost_pct(m: dict[str, Any]) -> float | None:
    """Share of all tokens spent on planning (the plan task kind); None when no planning was measured."""
    plan = (m.get("tokens_by_kind") or {}).get("plan", 0)
    total = m.get("tokens") or 0
    return 100.0 * plan / total if plan and total else None


def suggest(m: dict[str, Any], config: Any) -> list[dict[str, Any]]:
    """Overlay candidates ``{title, patch|prompt, evidence}`` from the metrics."""
    out: list[dict[str, Any]] = []
    cfg = learning_cfg(config)
    if m["escalation_rate"] >= 0.25 and m["escalated_kinds"]:
        kind, n = max(m["escalated_kinds"].items(), key=lambda kv: kv[1])
        gain, cost_pct = _tier_up_gain_and_cost(m, kind, n)
        if kind and gain is not None and accept_change(gain, cost_pct):
            out.append(
                {
                    "title": f"Route {kind} to the main tier (cheap tier escalated {n}×; quality "
                    f"+{gain:.0%} for +{cost_pct:.0f}% tokens)",
                    "patch": {"task_tiers": {kind: "main"}},
                    "evidence": {
                        "escalation_rate": m["escalation_rate"],
                        "kind": kind,
                        "count": n,
                        "quality_gain": round(gain, 3),
                        "token_increase_pct": round(cost_pct, 1),
                    },
                }
            )
    if m["proposals_decided"] >= 10 and (m["proposal_accept_rate"] or 0) < 0.2:
        cur = float(cfg["rank_threshold"])
        out.append(
            {
                "title": f"Raise the proposer threshold {cur} → {round(min(0.6, cur + 0.1), 2)} "
                f"(accept rate {m['proposal_accept_rate']})",
                "patch": {"learning": {"rank_threshold": round(min(0.6, cur + 0.1), 2)}},
                "evidence": {"accept_rate": m["proposal_accept_rate"], "decided": m["proposals_decided"]},
            }
        )
    acc = m["scope_accuracy"]
    if m["scope_judged"] >= 10 and acc is not None and acc < 0.7:
        gain = 1.0 - float(acc)  # share of judged verdicts the gate got wrong
        cost_pct = _planning_cost_pct(m)  # planning tokens today; widening the gate roughly adds that much again
        acfg = autonomy_cfg(config)
        modes = acfg["gate_modes"]
        if (
            cost_pct is not None
            and accept_change(gain, cost_pct)
            and acfg["plan_first"]
            and isinstance(modes, list)
            and "default" not in modes
        ):
            out.append(
                {
                    "title": "Plan more often: also run the scope gate in default mode "
                    f"(scope verdict accuracy {acc}; quality +{gain:.0%} for "
                    f"+{cost_pct:.0f}% tokens)",
                    "patch": {"autonomy": {"gate_modes": [*modes, "default"]}},
                    "evidence": {
                        "scope_accuracy": acc,
                        "judged": m["scope_judged"],
                        "quality_gain": round(gain, 3),
                        "token_increase_pct": round(cost_pct, 1),
                    },
                }
            )
    # a task kind that ran on the main tier without a single escalation can run one tier down (a human accepts it: a
    # lower tier saves cost, not tokens, so the replay gate never applies it automatically)
    for kind, cells in sorted((m.get("kind_tier") or {}).items()):
        main = cells.get("main")
        if kind in TIER_DOWN_EXCLUDED or not main or m["escalated_kinds"].get(kind):
            continue
        if main["calls"] < TIER_DOWN_MIN_CALLS:
            continue
        out.append(
            {
                "title": f"Run {kind} on the cheap tier ({main['calls']} main-tier calls, no escalation)",
                "patch": {"task_tiers": {kind: "cheap"}},
                "evidence": {"kind": kind, "main_calls": main["calls"], "escalations": 0},
            }
        )
    if m["waits_per_session"] >= 3:
        cur_wait = float((getattr(config, "router", None) or {}).get("max_inline_wait", 20))
        out.append(
            {
                "title": f"Raise router.max_inline_wait {cur_wait:g}s → {cur_wait * 2:g}s "
                f"({m['waits_per_session']} waits/session)",
                "patch": {"router": {"max_inline_wait": cur_wait * 2}},
                "evidence": {"waits_per_session": m["waits_per_session"]},
            }
        )
    if m["loop_guard_per_session"] >= 0.3:
        out.append(
            {
                "title": "Add a prompt overlay against repeating identical tool calls "
                f"(loop guard fired {m['loop_guard_per_session']}/session)",
                "prompt": "If a tool call fails twice with the same arguments, change the approach or ask the "
                "user instead of retrying it.",
                "name": "no-repeat-calls",
                "evidence": {"loop_guard_per_session": m["loop_guard_per_session"]},
            }
        )
    return out


# ── experiments ────────────────────────────────────────────────────────────


class ExperimentBusy(RuntimeError):
    """Another experiment is still active: they share one score, so only one runs at a time."""


def _pct(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate:.0%}"


def _describe(result: dict[str, Any]) -> str:
    """One line for a judged experiment: the score difference, its interval, the arm sizes and each arm's turn
    success rate."""
    arms = f"{result['n_treatment']} treatment / {result['n_control']} control sessions"
    success = result.get("success")
    if success:
        arms += f"; turn success {_pct(success.get('treatment'))} vs {_pct(success.get('control'))}"
    if result.get("cost_basis") == "usd":
        arms += "; cost in USD"
    if "ci" not in result:
        return f"too few sessions to judge ({arms}; {MIN_SESSIONS_PER_ARM} per arm needed)"
    lo, hi = result["ci"]
    return f"score {result['diff']:+.3f} vs control ({CONFIDENCE:.0%} interval {lo:+.3f} to {hi:+.3f}; {arms})"


#: How each design is named where an experiment is shown.
DESIGN_LABELS = {"concurrent": "concurrent A/B", "before_after": "before/after", "": "baseline score (legacy)"}


def config_design(patch: dict[str, Any]) -> tuple[str, str]:
    """The A/B design a config overlay gets, and a note on why: ``concurrent`` when every key it patches is in
    ``PER_SESSION_PATHS``, otherwise ``before_after`` (the note names the keys that cannot be applied per session)."""
    shared = [p for p in _leaf_paths(patch) if not any(p == t or p.startswith(t + ".") for t in PER_SESSION_PATHS)]
    if not shared:
        return "concurrent", "applied per session: the treatment arm's sessions get it, the control arm's do not"
    return "before_after", f"{', '.join(shared)} cannot be applied per session: compared with the week before"


def describe_design(x: dict[str, Any]) -> str:
    """The experiment's design for display, with its note when it has one."""
    label = DESIGN_LABELS.get(str(x.get("design") or ""), str(x.get("design")))
    return f"{label}: {x['design_note']}" if x.get("design_note") else label


def describe_success(m: dict[str, Any]) -> str:
    """The headline metrics in one line: turn success (scored turns, pending ones, why the others failed) and, as a
    secondary number, the share of tasks that merely finished."""
    rate = m.get("turn_success_rate")
    pending = m.get("turns_pending") or 0
    wait = f", {pending} pending" if pending else ""
    head = f"turn success {_pct(rate)} of {m.get('turns_scored') or 0} scored turns{wait}"
    failed = {k: v for k, v in (m.get("turn_failures") or {}).items() if v}
    if failed:
        head += " (failed: " + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in failed.items()) + ")"
    if m.get("turn_completion_rate") is not None:
        head += f"; finished {_pct(m['turn_completion_rate'])} (secondary)"
    return head


class Experiments:
    """A/B experiments persisted in ``$K3CODE_HOME/learning/experiments.json``.

    ``live`` is the running :class:`~k3code.config.Settings`: a config overlay changes it when it starts and the
    rollback restores it, so the running process and the YAML never disagree (before, only the YAML was restored).

    The file is bounded: when a new experiment starts, finished ones beyond :data:`MAX_FINISHED_EXPERIMENTS` (oldest
    first) are dropped; active and kept ones never are, and ids continue from the highest one (never reused).
    """

    def __init__(self, home_: Path | None = None, clock: Callable[[], float] = time.time, live: Any = None) -> None:
        self.home = Path(home_ or home())
        self.path = self.home / "learning" / "experiments.json"
        self.overlays = self.home / "overlays"
        self.clock = clock
        self.live = live
        #: an active experiment older than this many days is rolled back as ``expired`` (see :meth:`expire_stale`)
        self.max_age_days = EXPERIMENT_MAX_DAYS
        #: called with the experiment after a config rollback rewrote the file (the hub syncs the live config)
        self.on_config_rollback: Callable[[dict[str, Any]], None] | None = None

    def _locked(self) -> contextlib.AbstractContextManager[None]:
        """Serialise a read-modify-write of experiments.json between k3code processes and threads.

        Reentrant per thread (``confio.locked``), so one outer ``with`` covers the nested ``_save``/``_adopt`` calls.
        Lock order: **experiments lock first, config lock second**; never call into ``Experiments`` while holding the
        config lock. Do not call ``current_metrics`` or ``notify`` under it (they may block the daemon's event loop).
        Readers (:meth:`all`, :meth:`get`, ...) stay lock-free.
        """
        with contextlib.suppress(OSError):  # a lock file left loose by an older umask is tightened like its siblings
            (self.path.parent / f".{self.path.name}.lock").chmod(0o600)
        return confio.locked(self.path)

    def all(self) -> list[dict[str, Any]]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as e:
            # #511: a torn file is not "no experiments" — keep it for inspection and say so; the next _save would
            # otherwise overwrite the evidence with an empty list and the rollback data would be gone for good.
            bad = self.path.with_suffix(".json.bad")
            with contextlib.suppress(OSError):
                self.path.replace(bad)
                private_file(bad)  # the torn file may hold rollback data: kept, but not world-readable
            log.warning("experiments file %s did not parse (%s); kept as %s", self.path, e, bad)
            return []

    def _save(self, items: list[dict[str, Any]]) -> None:
        """#511: written to a private temp file, fsynced, then renamed over the old one — a crash mid-write used to
        leave a torn file, and :meth:`all` then read nothing (the whole experiment history was lost)."""
        ensure_private_dir(self.path.parent)
        tmp = self.path.with_name(f".{self.path.name}.tmp-{secrets.token_hex(4)}")
        try:
            private_file(tmp).write_text(json.dumps(items, indent=1), encoding="utf-8")  # 0600 whatever the umask
            with open(tmp, "rb+") as f:
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)

    def get(self, xid: str) -> dict[str, Any] | None:
        return next((x for x in self.all() if x["id"] == xid), None)

    def active(self) -> list[dict[str, Any]]:
        return [x for x in self.all() if x["status"] == "active"]

    def expire_stale(self, config_path: Path | None = None) -> list[dict[str, Any]]:
        """Roll back every active experiment older than ``max_age_days`` as ``expired``: its A/B window never filled
        (too few sessions), and one experiment at a time means it would otherwise block every later one. The old
        value comes back through :meth:`rollback`. Returns the experiments expired."""
        stale = [x for x in self.active() if self.clock() - x["started"] > self.max_age_days * 86400.0]
        return [x for x in stale if self.rollback(x["id"], status="expired", config_path=config_path)]

    def start(
        self, overlay: dict[str, Any], baseline: dict[str, Any], *, sessions: int = 20, config_path: Path | None = None
    ) -> dict[str, Any]:
        """Apply an accepted overlay. Config overlays patch the user config (old values kept for rollback).

        ``overlay["auto"]`` marks a change the optimizer made by itself (replay gate); it is logged and rolled back
        like any experiment when the A/B window says it made things worse. Refused (:class:`ExperimentBusy`) while
        another experiment is active: one at a time (an expired one is rolled back first, see :meth:`expire_stale`).
        """
        with self._locked():
            return self._start_locked(overlay, baseline, sessions, config_path)

    def _start_locked(
        self, overlay: dict[str, Any], baseline: dict[str, Any], sessions: int, config_path: Path | None
    ) -> dict[str, Any]:
        self.expire_stale(config_path)
        items = self.all()
        if busy := [x["id"] for x in items if x["status"] == "active"]:
            raise ExperimentBusy(
                f"experiment {busy[0]} is still running; one experiment at a time (wait for its A/B window or "
                f"/optimizer rollback {busy[0]})"
            )
        per_session = baseline.get("per_session") or {}
        design, note = config_design(overlay["patch"]) if "patch" in overlay else ("concurrent", "")
        if design == "before_after" and len(per_session) < MIN_SESSIONS_PER_ARM:
            raise ValueError(
                f"not enough history for a before/after test: {len(per_session)} control sessions, "
                f"{MIN_SESSIONS_PER_ARM} needed"
            )
        xid = _next_id(items)
        exp: dict[str, Any] = {
            "id": xid,
            "title": overlay.get("title", ""),
            "status": "active",
            "started": self.clock(),
            "target_sessions": sessions,
            "sessions_done": 0,
            "baseline": {k: v for k, v in baseline.items() if k != "per_session"},
            "baseline_score": score(baseline),
            "evidence": overlay.get("evidence", {}),
            "auto": bool(overlay.get("auto")),
            "design": design,
        }
        if note:
            exp["design_note"] = note
        if design == "before_after":  # the week before is the control arm
            exp["control"] = per_session
        if "patch" in overlay:
            path = config_path or self.home / "config.yaml"
            with confio.locked(path):
                cur = confio.read_yaml(path)
                check_patch(overlay["patch"], cur)
                check_optimizer_patch(overlay["patch"])
                _check_no_overlap(overlay["patch"], items)
                merged = merge_patch(cur, overlay["patch"])
                confio.validate(merged)  # a treatment session must be able to run with it, whichever design
                exp.update(kind="config", patch=overlay["patch"])
                if design == "before_after":  # the shared config changes now; a concurrent one only when kept
                    exp["prev"] = _prev_values(cur, overlay["patch"])
                    confio.write_yaml(path, merged)
            if design == "before_after":
                self._sync_live(merged, overlay["patch"])
        else:
            exp.update(kind="prompt", name=overlay["name"])
            ensure_private_dir(self.overlays)
            private_file(self.overlays / f"{xid}-{overlay['name']}.md").write_text(
                overlay["prompt"].strip() + "\n", encoding="utf-8"
            )
        items.append(exp)
        self._save(_trim_finished(items))
        return exp

    def rollback(self, xid: str, *, status: str = "rolled_back", config_path: Path | None = None) -> bool:
        with self._locked():
            exp = self._rollback_locked(xid, status, config_path)
        if exp is None:
            return False
        if self.on_config_rollback is not None and exp.get("kind") == "config" and "prev" in exp:
            self.on_config_rollback(exp)  # resets routers in the hub; needs no ledger lock
        return True

    def _rollback_locked(self, xid: str, status: str, config_path: Path | None) -> dict[str, Any] | None:
        items = self.all()
        exp = next((x for x in items if x["id"] == xid), None)
        if exp is None or exp["status"] not in ("active", "kept"):
            return None
        if exp["kind"] == "config" and "prev" in exp:  # written to the config (before/after, or a kept concurrent one)
            path = config_path or self.home / "config.yaml"
            with confio.locked(path):
                cur = confio.read_yaml(path)
                _hand_over(items, exp, cur)
                restored = _restore(cur, exp["patch"], exp["prev"])
                confio.write_yaml(path, restored)
            self._sync_live(restored, exp["patch"])
        elif exp["kind"] != "config":  # a prompt overlay (a concurrent config overlay not yet kept wrote nothing)
            f = self.overlays / f"{xid}-{exp['name']}.md"
            if f.is_file():
                f.unlink()
        exp["status"] = status
        exp["ended"] = self.clock()
        self._save(items)
        return exp

    def _sync_live(self, data: dict[str, Any], patch: dict[str, Any]) -> None:
        """Copy the patched top-level keys from a config mapping onto the live settings (defaults where absent)."""
        if self.live is None:
            return
        from k3code.config import Settings  # local: learning is imported by the gateway before config is needed

        validated = Settings.model_validate(data)
        for key in patch:
            new, cur = getattr(validated, key), getattr(self.live, key, None)
            if isinstance(cur, dict) and isinstance(new, dict):
                cur.clear()  # in place, like the hub's rollback hook: holders of the dict see the new values
                cur.update(new)
            else:
                setattr(self.live, key, new)

    def session_done(
        self,
        current_metrics: Callable[[float], dict[str, Any]],
        notify: Callable[[str], None] | None = None,
        config_path: Path | None = None,
        ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Count one finished session for every active experiment (or only ``ids``); judge the ones that reached
        their target (see the module docstring). Returns the experiments that were decided. An experiment that is too
        old is expired only after this session is counted and judged, so the session that fills its window still
        counts."""
        with self._locked():
            items = self.all()
            due = []
            for x in items:
                if x["status"] != "active" or (ids is not None and x["id"] not in ids):
                    continue
                x["sessions_done"] += 1
                if x["sessions_done"] >= x["target_sessions"]:
                    due.append(x)
            self._save(items)
        finished = []
        for x in due:
            m = current_metrics(x["started"])  # outside the lock: reads the decision log
            if "design" not in x:  # started before the A/B design: judge it by the old rule
                if done := self._judge_legacy(x, m, notify, config_path):
                    finished.append(done)
                continue
            # F2: the window only holds events since exp["started"] (session_done calls
            # current_metrics(x["started"])), so every sample here ran under the treatment.
            per_session = m.get("per_session") or {}
            if x.get("design") == "concurrent":
                treatment = [s for sid, s in per_session.items() if arm(x["id"], sid) == "treatment"]
                control = [s for sid, s in per_session.items() if arm(x["id"], sid) == "control"]
            else:
                before = x.get("control") or {}
                treatment = [s for sid, s in per_session.items() if sid not in before]
                control = list(before.values())
            t_scores, c_scores = arm_scores(treatment, control)
            result = decide(t_scores, c_scores, seed=zlib.crc32(x["id"].encode()))
            result["success"] = {"treatment": success_rate(treatment), "control": success_rate(control)}
            result["cost_basis"] = "usd" if arms_priced(treatment, control) else "tokens"
            if result["decision"] is None:
                if x["sessions_done"] < MAX_WINDOW_FACTOR * x["target_sessions"]:
                    continue  # too few sessions in an arm yet: keep collecting
                result["decision"] = "inconclusive"
            x["after"] = {k: v for k, v in m.items() if k != "per_session"}
            x["after_score"], x["result"] = score(m, x.get("baseline")), result
            status = result["decision"]
            with self._locked():
                fresh = self.get(x["id"])
                if fresh is None or fresh["status"] != "active":
                    continue  # another process decided it or rolled it back meanwhile
                self._store_result(x, status)
                adopt_error = ""
                if status == "kept" and x.get("kind") == "config" and x.get("design") == "concurrent":
                    adopt_error = self._adopt(x["id"], config_path)
                if adopt_error:
                    msg = (
                        f"Optimizer experiment {x['id']} ({x['title']}) won its A/B but could not be written to the "
                        f"config ({adopt_error}); nothing changed: {_describe(result)}."
                    )
                elif status == "kept":
                    everyone = " and applied to every session" if x.get("kind") == "config" else ""
                    msg = f"Optimizer experiment {x['id']} ({x['title']}) kept{everyone}: {_describe(result)}."
                else:
                    self.rollback(x["id"], status=status, config_path=config_path)
                    msg = (
                        f"Optimizer experiment {x['id']} ({x['title']}) rolled back automatically: {_describe(result)}."
                        if status == "rolled_back"
                        else f"Optimizer experiment {x['id']} ({x['title']}) inconclusive, the old value is "
                        f"restored: {_describe(result)}."
                    )
                finished.append(self.get(x["id"]) or x)
            if notify:
                notify(msg)
        for x in self.expire_stale(config_path):
            if notify:
                notify(
                    f"Optimizer experiment {x['id']} ({x['title']}) expired after {self.max_age_days:g} days without "
                    f"enough sessions to judge it; the old value is restored."
                )
        return finished

    def _adopt(self, xid: str, config_path: Path | None) -> str:
        """A concurrent config overlay won its A/B: write it to the shared config and the live settings, keeping the
        old values for a later rollback, like a before/after one at its start. Returns "" or why it could not be
        written (the status is then ``not_applied`` and nothing changed)."""
        with self._locked():
            items = self.all()
            exp = next((x for x in items if x["id"] == xid), None)
            if exp is None or exp["status"] != "kept" or "prev" in exp:
                return ""  # gone, decided otherwise, or already adopted: a second adopt would lose the true old value
            path = config_path or self.home / "config.yaml"
            try:
                with confio.locked(path):
                    cur = confio.read_yaml(path)
                    check_patch(exp["patch"], cur)
                    check_optimizer_patch(exp["patch"])
                    merged = merge_patch(cur, exp["patch"])
                    confio.validate(merged)
                    prev = _prev_values(cur, exp["patch"])
                    confio.write_yaml(path, merged)
            except Exception as e:  # noqa: BLE001 - the config is left as it was
                exp["status"], exp["adopt_error"] = "not_applied", str(e)[:200]
                self._save(items)
                return exp["adopt_error"]
            exp["prev"], exp["adopted"] = prev, self.clock()
            self._save(items)
        self._sync_live(merged, exp["patch"])
        return ""

    def _judge_legacy(
        self, x: dict[str, Any], m: dict[str, Any], notify: Callable[[str], None] | None, config_path: Path | None
    ) -> dict[str, Any] | None:
        """Experiments without a ``design`` field: compare the window's score to the stored baseline score. That
        baseline was scored before turn success was part of the score, so the window is scored without it too.
        Returns the stored experiment, or ``None`` when another process had already decided it."""
        after = score({**m, "turn_success_rate": None}, x.get("baseline"))
        x["after"], x["after_score"] = {k: v for k, v in m.items() if k != "per_session"}, after
        with self._locked():
            fresh = self.get(x["id"])
            if fresh is None or fresh["status"] != "active":
                return None
            if after < x["baseline_score"] - ROLLBACK_MARGIN:
                x["result"] = {"decision": "rolled_back"}
                self._store_result(x, "rolled_back")
                self.rollback(x["id"], config_path=config_path)
                msg = (
                    f"Optimizer experiment {x['id']} ({x['title']}) rolled back automatically: score "
                    f"{x['baseline_score']} → {after}."
                )
            else:
                x["result"] = {"decision": "kept"}
                self._store_result(x, "kept")
                msg = f"Optimizer experiment {x['id']} ({x['title']}) kept: score {x['baseline_score']} → {after}."
            done = self.get(x["id"]) or x
        if notify:
            notify(msg)
        return done

    def _store_result(self, exp: dict[str, Any], status: str) -> None:
        with self._locked():
            items = self.all()
            for x in items:
                if x["id"] == exp["id"]:
                    x.update(after=exp["after"], after_score=exp["after_score"], result=exp["result"])
                    x["status"] = "kept" if status == "kept" else "active"  # rollback() sets the final status after
                    x["ended"] = self.clock()
            self._save(items)

    def format_status(self) -> str:
        items = self.all()
        if not items:
            return "No optimizer experiments yet. /optimizer run analyses the metrics."
        lines = []
        for x in items:
            if x["status"] == "active":
                extra = ""
            elif "n_treatment" in (x.get("result") or {}):
                extra = f"  {_describe(x['result'])}"
            else:  # judged by the baseline rule (no design field): the result holds only the decision
                extra = f"  score {x['baseline_score']} → {x.get('after_score', '?')}"
            lines.append(
                f"{x['id']} [{x['status']}] {x['title']}  ({x['sessions_done']}/{x['target_sessions']} sessions; "
                f"{describe_design(x)}){extra}"
            )
        return "\n".join(lines)


def _prev_values(cur: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    prev: dict[str, Any] = {}
    for k, v in patch.items():
        if isinstance(v, dict):
            prev[k] = _prev_values(cur.get(k) if isinstance(cur.get(k), dict) else {}, v)
        else:
            prev[k] = cur.get(k)
    return prev


def _restore(cur: dict[str, Any], patch: dict[str, Any], prev: dict[str, Any]) -> dict[str, Any]:
    """Undo ``patch`` in ``cur``. A leaf goes back to its ``prev`` value only while it still holds the patch's value:
    any other value belongs to a later experiment or a hand edit, and is left alone."""
    out = dict(cur)
    for k, v in patch.items():
        old = prev.get(k)
        if isinstance(v, dict) and isinstance(old, dict):
            sub = _restore(out[k] if isinstance(out.get(k), dict) else {}, v, old)
            if sub:
                out[k] = sub
            else:
                out.pop(k, None)
        elif out.get(k) != v:
            continue
        elif old is None:
            out.pop(k, None)
        else:
            out[k] = old
    return out


def _next_id(items: list[dict[str, Any]]) -> str:
    """``x<n+1>`` where n is the highest numeric id in ``items`` (ids stay unique after old entries are dropped)."""
    nums = [int(m.group(1)) for x in items if (m := re.fullmatch(r"x(\d+)", str(x.get("id", ""))))]
    return f"x{max(nums, default=0) + 1}"


def _trim_finished(items: list[dict[str, Any]], keep: int | None = None) -> list[dict[str, Any]]:
    """``items`` without the oldest finished entries beyond ``keep`` (default :data:`MAX_FINISHED_EXPERIMENTS`);
    active and kept entries are never dropped."""
    keep = MAX_FINISHED_EXPERIMENTS if keep is None else keep
    finished = [x for x in items if x["status"] not in ("active", "kept")]
    if len(finished) <= keep:
        return items
    drop = {id(x) for x in finished[: len(finished) - keep]}
    return [x for x in items if id(x) not in drop]


def _paths_overlap(a: str, b: str) -> bool:
    return a == b or a.startswith(b + ".") or b.startswith(a + ".")


def _check_no_overlap(patch: dict[str, Any], items: list[dict[str, Any]]) -> None:
    """Raise :class:`PatchRejected` when ``patch`` changes a setting that an active experiment is still judging.

    Two live experiments on one key would each hold the other's value as the one to restore, so the later rollback
    would write a value nobody wants any more.
    """
    for x in items:
        if x.get("kind") != "config" or x["status"] != "active":
            continue
        for mine in _leaf_paths(patch):
            for theirs in _leaf_paths(x["patch"]):
                if _paths_overlap(mine, theirs):
                    raise PatchRejected(
                        f"{mine}: experiment {x['id']} is still judging {theirs}; wait for its A/B window or "
                        f"roll it back first"
                    )


def _leaf_value(data: Any, path: str) -> Any:
    for segment in path.split("."):
        data = data.get(segment) if isinstance(data, dict) else None
    return data


def _hand_over(items: list[dict[str, Any]], exp: dict[str, Any], cur: dict[str, Any]) -> None:
    """Pass what ``exp`` would restore on to the next experiment that changed the same setting again.

    ``_restore`` leaves such a setting alone; when that experiment is rolled back it must restore what the setting
    held before ``exp``, not the value ``exp`` set.
    """
    later = [
        x
        for x in items[items.index(exp) + 1 :]
        if x.get("kind") == "config" and x["status"] in ("active", "kept") and "prev" in x
    ]
    for path in _leaf_paths(exp["patch"]):
        if _leaf_value(cur, path) == _leaf_value(exp["patch"], path):
            continue
        owner = next((x for x in later if path in _leaf_paths(x["patch"])), None)
        if owner is None:
            continue
        *parents, leaf = path.split(".")
        holder = owner["prev"]
        for segment in parents:
            holder = holder.get(segment) if isinstance(holder, dict) else None
        if isinstance(holder, dict):
            holder[leaf] = _leaf_value(exp["prev"], path)


def check_optimizer_patch(patch: dict[str, Any]) -> None:
    """Raise :class:`PatchRejected` unless every leaf of ``patch`` is a tunable setting and none is excluded."""
    for path in _leaf_paths(patch):
        segments = path.split(".")
        if EXCLUDED_SEGMENTS.intersection(segments):
            raise PatchRejected(
                f"{path}: the optimizer may not change permissions, the sandbox, halt, caps, "
                "notification channels or its own gates"
            )
        if not any(path == t or path.startswith(t + ".") for t in TUNABLE_PATHS):
            raise PatchRejected(f"{path}: not a setting the optimizer may tune")


def _leaf_paths(patch: Any, prefix: str = "") -> list[str]:
    if isinstance(patch, dict):
        out: list[str] = []
        for k, v in patch.items():
            out += _leaf_paths(v, f"{prefix}.{k}" if prefix else str(k))
        return out or ([prefix] if prefix else [])
    return [prefix]


def propose(m: dict[str, Any], config: Any, store: ProposalStore) -> list[Proposal]:
    out = []
    for c in suggest(m, config):
        try:
            if "patch" in c:
                check_patch(c["patch"], {})
                check_optimizer_patch(c["patch"])
        except PatchRejected:
            continue
        p = store.add(
            "optimizer",
            c["title"],
            "apply overlay as an A/B experiment",
            payload={"overlay": c},
            key=dedup_key("optimizer", json.dumps(c.get("patch") or c.get("name"), sort_keys=True)),
        )
        if p:
            out.append(p)
    return out


def propose_replayed(candidates: list[dict[str, Any]], store: ProposalStore) -> list[Proposal]:
    """Proposals (human accept) for replayed candidates that did not pass the auto-apply gate."""
    out = []
    for c in candidates:
        try:
            check_patch(c["patch"], {})
            check_optimizer_patch(c["patch"])
        except PatchRejected:
            continue
        p = store.add(
            "optimizer",
            c["title"],
            "apply overlay as an A/B experiment",
            payload={"overlay": {"title": c["title"], "patch": c["patch"], "evidence": c["evidence"]}},
            key=dedup_key("optimizer", json.dumps(c["patch"], sort_keys=True)),
        )
        if p:
            out.append(p)
    return out


def _per_session_only(patch: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """The part of ``patch`` inside ``PER_SESSION_PATHS``; everything else is dropped."""
    out: dict[str, Any] = {}
    for key, value in patch.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if any(path == t or path.startswith(t + ".") for t in PER_SESSION_PATHS):
            out[key] = value
        elif (
            isinstance(value, dict)
            and any(t.startswith(path + ".") for t in PER_SESSION_PATHS)
            and (sub := _per_session_only(value, path))
        ):
            out[key] = sub
    return out


def treatment_patch(session_id: str) -> dict[str, Any]:
    """The config patch ``session_id`` runs with: the patches of the active concurrent config experiments whose
    treatment arm it is in (by the same hash as the prompt overlays, :func:`arm`), merged; {} for every other
    session. Read from ``experiments.json`` on every session build, so it is cut to ``PER_SESSION_PATHS`` here too:
    a record edited by hand (or by a future version) never puts another setting into a session."""
    patch: dict[str, Any] = {}
    for x in Experiments(home()).active():
        if x.get("kind") == "config" and x.get("design") == "concurrent" and arm(x["id"], session_id) == "treatment":
            patch = merge_patch(patch, _per_session_only(x.get("patch") or {}))
    return patch


def session_settings(config: Any, session_id: str | None) -> Any:
    """The settings one session's build reads: ``config`` with :func:`treatment_patch` merged on top, as a shallow
    copy (``config`` itself, which every session shares, is never changed). ``config`` as it is without a session,
    for a session in no treatment arm, and while learning is off (an experiment is not judged then, so no session
    runs a change nobody will judge). Only keys in ``PER_SESSION_PATHS`` ever reach a concurrent experiment."""
    if not session_id or not learning_cfg(config)["enabled"]:
        return config
    patch = treatment_patch(session_id)
    if not patch:
        return config
    out = copy.copy(config)
    for key, value in patch.items():
        cur = getattr(config, key, None)
        setattr(out, key, merge_patch(cur, value) if isinstance(cur, dict) and isinstance(value, dict) else value)
    return out


#: The most overlay files, and overlay chars in total, the system prompt carries; the rest is named in a note.
MAX_OVERLAY_FILES = 10
MAX_OVERLAY_CHARS = 4000


def overlay_prompt(session_id: str | None = None) -> str:
    """Active prompt overlays (``$K3CODE_HOME/overlays/*.md``) for the system prompt, capped at
    MAX_OVERLAY_FILES files and MAX_OVERLAY_CHARS chars (every overlay used to be injected, re-sent on every call).

    With ``session_id``, the overlay of an active experiment is left out of a session in its control arm."""
    d = home() / "overlays"
    files = sorted(d.glob("*.md")) if d.is_dir() else []
    if session_id is not None and files:
        control = {
            x["id"]
            for x in Experiments(home()).active()
            if x.get("design") == "concurrent" and arm(x["id"], session_id) == "control"
        }
        files = [f for f in files if f.name.split("-", 1)[0] not in control]
    texts = [f.read_text(encoding="utf-8").strip() for f in files]
    texts = [t for t in texts if t]
    kept: list[str] = []
    used = 0
    for text in texts:
        if len(kept) >= MAX_OVERLAY_FILES or used + len(text) > MAX_OVERLAY_CHARS:
            break
        kept.append(text)
        used += len(text)
    if not texts:
        return ""
    lines = [f"- {t}" for t in kept]
    if skipped := len(texts) - len(kept):
        lines.append(
            f"({skipped} more overlay{'s' if skipped != 1 else ''} not included: the cap is "
            f"{MAX_OVERLAY_FILES} files / {MAX_OVERLAY_CHARS} chars)"
        )
    return "## Learned guidance (overlay)\n" + "\n".join(lines)


SELF_IMPROVE_DIR = ".k3code/self-improve"


def write_issue_draft(cwd: Path, title: str, body: str, clock: Callable[[], float] = time.time) -> Path:
    d = Path(cwd) / SELF_IMPROVE_DIR
    d.mkdir(parents=True, exist_ok=True)
    slug = "".join(c if c.isalnum() else "-" for c in title.lower()).strip("-")[:40] or "issue"
    path = d / f"{int(clock())}-{slug}.md"
    path.write_text(f"# {title}\n\n{body}\n\n_(draft; opening a PR is not automated yet)_\n", encoding="utf-8")
    return path
