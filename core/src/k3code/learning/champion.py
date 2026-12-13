"""Champion gate for skill versions: which version the next edit starts from, and who may become champion.

One registry per ``$K3CODE_HOME/learning/champions.json``, keyed by skill and task type. Every variant ever
registered stays in that task type's archive (the specialists); one of them is the champion. The next edit starts
from the champion with probability ``p`` and otherwise from a score-weighted pick of the other variants. A
candidate replaces the champion only when it loses on no task both were scored on, and wins on at least one."""

from __future__ import annotations

import json
import os
import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from k3code.paths import home, private_file

CHAMPION_P = 0.7
#: Added to a variant's mean score so a zero-scoring variant keeps a small chance of being explored.
EXPLORE_FLOOR = 0.05
EPS = 1e-9


@dataclass
class PromotionResult:
    promoted: bool
    reason: str
    shared: list[str] = field(default_factory=list)
    regressions: list[str] = field(default_factory=list)


def default_path() -> Path:
    return home() / "learning" / "champions.json"


class ChampionRegistry:
    def __init__(
        self,
        path: Path | None = None,
        *,
        rng: random.Random | Any | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = path or default_path()
        self.rng = rng or random.Random()
        self.clock = clock

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"skills": {}}
        return data if isinstance(data, dict) and isinstance(data.get("skills"), dict) else {"skills": {}}

    def _save(self, data: dict[str, Any]) -> None:
        # temp file + rename: a crash mid-write must not leave a truncated registry that reads back as empty
        tmp = private_file(self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp"))
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    @staticmethod
    def _slot(data: dict[str, Any], skill: str, task_type: str) -> dict[str, Any]:
        return data["skills"].setdefault(skill, {}).setdefault(task_type, {"champion": None, "variants": {}})

    def register(
        self, skill: str, task_type: str, version: str, scores: Mapping[str, float], *, parent: str | None = None
    ) -> None:
        """Archive ``version`` with its per-task scores; the first variant of a task type becomes its champion."""
        data = self._load()
        slot = self._slot(data, skill, task_type)
        slot["variants"][version] = {"scores": dict(scores), "parent": parent, "picks": 0, "created": self.clock()}
        if slot["champion"] is None:
            slot["champion"] = version
        self._save(data)

    def champion(self, skill: str, task_type: str) -> str | None:
        return self._load()["skills"].get(skill, {}).get(task_type, {}).get("champion")

    def variants(self, skill: str, task_type: str) -> list[str]:
        return list(self._load()["skills"].get(skill, {}).get(task_type, {}).get("variants", {}))

    def specialists(self, skill: str) -> dict[str, str]:
        """The champion per task type: the specialist archive's front line."""
        return {t: s["champion"] for t, s in self._load()["skills"].get(skill, {}).items() if s["champion"]}

    def choose_base(self, skill: str, task_type: str, p: float = CHAMPION_P) -> str | None:
        """The version the next edit starts from: the champion with probability ``p``, else a score-weighted
        pick among the other variants (the champion again when there are none)."""
        data = self._load()
        slot = data["skills"].get(skill, {}).get(task_type)
        if not slot or slot["champion"] is None:
            return None
        champ = slot["champion"]
        others = [v for v in slot["variants"] if v != champ]
        if not others or self.rng.random() < p:
            return champ
        weights = [self._weight(slot["variants"][v]) for v in others]
        point = self.rng.random() * sum(weights)
        chosen = others[-1]
        for v, w in zip(others, weights, strict=True):
            point -= w
            if point < 0:
                chosen = v
                break
        slot["variants"][chosen]["picks"] += 1
        self._save(data)
        return chosen

    @staticmethod
    def _weight(variant: dict[str, Any]) -> float:
        scores = list(variant["scores"].values())
        mean = sum(scores) / len(scores) if scores else 0.0
        return (max(mean, 0.0) + EXPLORE_FLOOR) / (1 + variant.get("picks", 0))

    def promote(
        self,
        skill: str,
        task_type: str,
        candidate: str,
        *,
        scorer: Callable[[str, str], float] | None = None,
    ) -> PromotionResult:
        """Make ``candidate`` champion if it scores no worse than the champion on every task both were scored on
        and better on at least one. ``scorer(version, task)`` fills in scores the candidate lacks for the
        champion's tasks (a replay); without it only already-recorded scores count."""
        data = self._load()
        slot = self._slot(data, skill, task_type)
        if candidate not in slot["variants"]:
            raise KeyError(candidate)
        champ = slot["champion"]
        if champ is None or champ == candidate:
            return PromotionResult(False, "already champion" if champ == candidate else "no champion")
        champ_scores = slot["variants"][champ]["scores"]
        cand_scores = slot["variants"][candidate]["scores"]
        if scorer is not None:
            for task in champ_scores:
                if task not in cand_scores:
                    cand_scores[task] = scorer(candidate, task)
        shared = sorted(set(champ_scores) & set(cand_scores))
        if not shared:
            return PromotionResult(False, "no shared tasks")
        regressions = [t for t in shared if cand_scores[t] < champ_scores[t] - EPS]
        if regressions:
            self._save(data)  # keep the replayed scores
            return PromotionResult(False, "regression", shared, regressions)
        if not any(cand_scores[t] > champ_scores[t] + EPS for t in shared):
            self._save(data)
            return PromotionResult(False, "no improvement", shared)
        slot["champion"] = candidate
        self._save(data)
        return PromotionResult(True, "promoted", shared)
