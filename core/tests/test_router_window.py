"""Which context window an AgentLoop is built for: the first model its router calls, not the smallest in the chain.

One 128k fallback model in the chain used to shrink in-turn elision (and the request budget) of a 4M active model to
50% of 128k. SubQ Savant has a family window too, so an id without an explicit ``models.<id>.context_window`` entry
is no longer assumed to be 128k.
"""

from __future__ import annotations

from types import SimpleNamespace

from k3code.context_budget import ELIDE_AT_RATIO, elide_threshold, family_window, router_window


def _cfg(models=None, context_windows=None):
    return SimpleNamespace(models=models or {}, context={}, context_windows=context_windows or {})


def _router(*models):
    return SimpleNamespace(chain=[SimpleNamespace(model=m) for m in models])


def test_subq_savant_has_a_family_window():
    assert family_window("subq-savant-latest") == 4_000_000
    assert family_window("some-gateway/subq-savant-1.4") == 4_000_000


def test_router_window_is_the_first_models_window():
    """One 128k fallback in the chain must not start elision at 50% of 128k for a 4M active model."""
    cfg = _cfg(models={"small-cheap": {"context_window": 128_000}})
    assert router_window(cfg, _router("subq-savant-latest", "small-cheap"), "fallback") == 4_000_000


def test_router_window_of_a_small_first_model_stays_small():
    cfg = _cfg(models={"big": {"context_window": 4_000_000}})
    assert router_window(cfg, _router("small-cheap", "big"), "fallback") == 128_000


def test_router_window_falls_back_without_a_chain():
    assert router_window(_cfg(), _router(), "subq-savant-latest") == 4_000_000


def test_elision_on_a_four_million_window_starts_at_two_million():
    assert elide_threshold(4_000_000, ELIDE_AT_RATIO, 8192) == 2_000_000
