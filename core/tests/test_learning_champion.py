import json
import os
import random
import stat

import pytest

from k3code.learning.champion import ChampionRegistry
from learn_helpers import FakeClock


class FixedRng:
    """random() returns scripted values; choices() picks by cumulative weight against the same script."""

    def __init__(self, *values):
        self.values = list(values)

    def random(self):
        return self.values.pop(0)


def reg(tmp_path, rng=None):
    return ChampionRegistry(tmp_path / "champions.json", rng=rng or random.Random(1), clock=FakeClock())


def test_first_variant_becomes_champion_and_persists(tmp_path):
    r = reg(tmp_path)
    r.register("lint", "bugfix", "v1", {"t1": 0.5})
    assert r.champion("lint", "bugfix") == "v1"
    assert reg(tmp_path).champion("lint", "bugfix") == "v1"  # reloaded from disk
    assert reg(tmp_path).champion("lint", "refactor") is None  # per task type


def test_store_is_private_and_atomic(tmp_path):
    r = reg(tmp_path)
    r.register("lint", "bugfix", "v1", {"t1": 0.5})
    path = tmp_path / "champions.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text())["skills"]["lint"]["bugfix"]["champion"] == "v1"
    assert [p.name for p in tmp_path.iterdir()] == ["champions.json"]  # no temp leftovers


def test_default_path_is_under_k3code_home(tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path))
    ChampionRegistry().register("s", "t", "v1", {"a": 1.0})
    assert os.path.exists(tmp_path / "learning" / "champions.json")


def test_corrupt_store_reads_as_empty(tmp_path):
    (tmp_path / "champions.json").write_text("{not json")
    assert reg(tmp_path).champion("lint", "bugfix") is None


def test_choose_base_empty_is_none(tmp_path):
    assert reg(tmp_path).choose_base("lint", "bugfix") is None


def test_choose_base_champion_with_probability_p(tmp_path):
    r = reg(tmp_path, FixedRng(0.69, 0.71, 0.0))
    r.register("lint", "bugfix", "v1", {"t": 0.9})
    r.register("lint", "bugfix", "v2", {"t": 0.4}, parent="v1")
    assert r.choose_base("lint", "bugfix", p=0.7) == "v1"  # 0.69 < p: champion
    assert r.choose_base("lint", "bugfix", p=0.7) == "v2"  # 0.71 >= p: explore among the others


def test_exploration_is_weighted_by_score_and_never_picks_champion(tmp_path):
    r = reg(tmp_path)
    r.register("lint", "bugfix", "champ", {"t": 1.0})
    r.register("lint", "bugfix", "good", {"t": 0.8})
    r.register("lint", "bugfix", "bad", {"t": 0.0})
    picks = [r.choose_base("lint", "bugfix", p=0.0) for _ in range(300)]
    assert "champ" not in picks
    assert picks.count("good") > picks.count("bad")
    assert "bad" in picks  # weighted, not greedy: a poor variant keeps a small chance


def test_exploration_falls_back_to_champion_when_alone(tmp_path):
    r = reg(tmp_path)
    r.register("lint", "bugfix", "v1", {"t": 0.5})
    assert r.choose_base("lint", "bugfix", p=0.0) == "v1"


def test_promote_when_no_regression_and_some_gain(tmp_path):
    r = reg(tmp_path)
    r.register("lint", "bugfix", "v1", {"a": 0.5, "b": 0.7})
    r.register("lint", "bugfix", "v2", {"a": 0.9, "b": 0.7})
    res = r.promote("lint", "bugfix", "v2")
    assert res.promoted and r.champion("lint", "bugfix") == "v2"
    assert reg(tmp_path).champion("lint", "bugfix") == "v2"


def test_promote_refused_on_any_regression_even_with_higher_mean(tmp_path):
    r = reg(tmp_path)
    r.register("lint", "bugfix", "v1", {"a": 0.5, "b": 0.7})
    r.register("lint", "bugfix", "v2", {"a": 1.0, "b": 0.6})
    res = r.promote("lint", "bugfix", "v2")
    assert not res.promoted and res.regressions == ["b"]
    assert r.champion("lint", "bugfix") == "v1"


def test_promote_refused_on_tie_or_no_shared_scope(tmp_path):
    r = reg(tmp_path)
    r.register("lint", "bugfix", "v1", {"a": 0.5})
    r.register("lint", "bugfix", "same", {"a": 0.5})
    r.register("lint", "bugfix", "other", {"z": 1.0})
    assert not r.promote("lint", "bugfix", "same").promoted
    assert not r.promote("lint", "bugfix", "other").promoted
    assert r.champion("lint", "bugfix") == "v1"


def test_promote_scores_candidate_on_champion_scope_with_injected_scorer(tmp_path):
    r = reg(tmp_path)
    r.register("lint", "bugfix", "v1", {"a": 0.5, "b": 0.7})
    r.register("lint", "bugfix", "v2", {})
    seen = []

    def scorer(version, task):
        seen.append((version, task))
        return {"a": 0.6, "b": 0.7}[task]

    res = r.promote("lint", "bugfix", "v2", scorer=scorer)
    assert res.promoted and sorted(seen) == [("v2", "a"), ("v2", "b")]
    assert r.champion("lint", "bugfix") == "v2"


def test_promote_unknown_candidate_raises(tmp_path):
    r = reg(tmp_path)
    r.register("lint", "bugfix", "v1", {"a": 0.5})
    with pytest.raises(KeyError):
        r.promote("lint", "bugfix", "nope")


def test_specialist_archive_keeps_variants_per_task_type(tmp_path):
    r = reg(tmp_path)
    r.register("lint", "bugfix", "b1", {"a": 0.5})
    r.register("lint", "bugfix", "b2", {"a": 0.9})
    r.register("lint", "refactor", "r1", {"x": 0.5})
    r.promote("lint", "bugfix", "b2")
    assert sorted(r.variants("lint", "bugfix")) == ["b1", "b2"]  # the loser stays archived
    assert r.variants("lint", "refactor") == ["r1"]
    assert r.specialists("lint") == {"bugfix": "b2", "refactor": "r1"}
