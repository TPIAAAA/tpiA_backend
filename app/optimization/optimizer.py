"""學生 D：在限制下產生候選改善方案，並回到模擬引擎驗證。

搜尋「各資源增加多少容量」：組合數少時窮舉，多時用貪婪法。
搜尋與驗證使用不同的亂數 stream，避免挑到剛好在搜尋樣本上表現好的方案。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import product
from math import prod
from statistics import fmean

from app.contracts.schemas import EventSimIR
from app.experiments.kpi import EPS, KPI_NAMES, kpi_table, paired_compare
from app.experiments.monte_carlo import DurationNoise, run_replications
from app.experiments.scenarios import Scenario


@dataclass
class ImprovementProposal:
    changes: dict                              # 可直接作為 Scenario.overrides
    estimated_cost: float | None = None        # 沒提供單價時為 None
    validation: dict = field(default_factory=dict)  # 獨立樣本上的成對比較
    assumption_notes: list[str] = field(default_factory=list)


class ResourceOptimizer:
    def __init__(self, model: EventSimIR, seed: int = 42, replications: int = 200,
                 noise: DurationNoise = DurationNoise(), max_exhaustive: int = 200):
        self.model, self.seed, self.replications = model, seed, replications
        self.noise, self.max_exhaustive = noise, max_exhaustive

    def propose(self, constraints: dict, goals: dict) -> list[ImprovementProposal]:
        """constraints: max_added_capacity {資源: 上限}、cost_per_unit {資源: 單價}（選填）、budget（選填）
        goals: minimize（KPI 名稱，預設 total_delay_min）、min_improvement（預設 0）
        只回傳獨立驗證後改善的 95% 區間不含 0、且不被其他方案支配的方案。"""
        limits, cost, budget = self._constraints(constraints)
        kpi, min_gain = self._goals(goals)
        ids = sorted(limits)

        cache: dict[tuple[int, ...], float] = {}

        def score(c: tuple[int, ...]) -> float:
            if c not in cache:
                cache[c] = fmean(self._table(ids, c, "search")[kpi])
            return cache[c]

        def allowed(c: tuple[int, ...]) -> bool:
            return budget is None or self._cost(ids, c, cost) <= budget + EPS

        zero = (0,) * len(ids)
        if prod(limits[r] + 1 for r in ids) <= self.max_exhaustive:
            candidates = [c for c in product(*(range(limits[r] + 1) for r in ids)) if allowed(c)]
        else:
            candidates, current = [zero], zero
            while True:
                steps = [current[:i] + (current[i] + 1,) + current[i + 1:]
                         for i, r in enumerate(ids) if current[i] < limits[r]]
                steps = [c for c in steps if allowed(c)]
                best = min(steps, key=lambda c: (score(c), c), default=None)
                if best is None or score(best) >= score(current) - EPS:
                    break
                candidates.append(best)
                current = best
        better = [c for c in candidates if c != zero and score(c) < score(zero) - min_gain - EPS]
        price = {c: self._cost(ids, c, cost) if cost is not None else float(sum(c)) for c in better}
        front = [c for c in better if not any(
            price[o] <= price[c] + EPS and score(o) <= score(c) + EPS
            and (price[o] < price[c] - EPS or score(o) < score(c) - EPS) for o in better)]

        base = self._table(ids, zero, "validate")
        out = []
        for c in sorted(front, key=lambda c: (score(c), price[c], c)):
            comparison = paired_compare(base, self._table(ids, c, "validate"))
            if comparison[kpi]["ci_high"] >= -min_gain - EPS:
                continue
            out.append(ImprovementProposal(
                changes={"resource_capacity_deltas": {r: n for r, n in zip(ids, c) if n}},
                estimated_cost=self._cost(ids, c, cost) if cost is not None else None,
                validation=comparison,
                assumption_notes=[f"以 {self.replications} 次獨立重複驗證；時長分布未校準，僅為模型條件下的結果"]))
        return out

    def validate(self, constraints: dict, goals: dict) -> None:
        """只檢查 constraints 與 goals，不執行模擬；格式錯誤時丟出 ValueError（API 用來提早回 422）。"""
        self._constraints(constraints)
        self._goals(goals)

    @staticmethod
    def _goals(goals: dict) -> tuple[str, float]:
        unknown = set(goals) - {"minimize", "min_improvement"}
        if unknown:
            raise ValueError(f"不支援的 goals：{sorted(unknown)}")
        kpi = goals.get("minimize", "total_delay_min")
        if kpi not in KPI_NAMES:
            raise ValueError(f"minimize 必須是 {KPI_NAMES}")
        try:
            min_gain = float(goals.get("min_improvement", 0.0))
        except (TypeError, ValueError) as exc:
            raise ValueError("min_improvement 必須是數字") from exc
        return kpi, min_gain

    def _constraints(self, constraints: dict):
        if not isinstance(constraints, dict):
            raise ValueError("constraints 必須是物件")
        unknown = set(constraints) - {"max_added_capacity", "cost_per_unit", "budget"}
        if unknown:
            raise ValueError(f"不支援的 constraints：{sorted(unknown)}")
        limits, cost = constraints.get("max_added_capacity", {}), constraints.get("cost_per_unit")
        budget = constraints.get("budget")

        def is_number(v) -> bool:
            return isinstance(v, (int, float)) and not isinstance(v, bool)

        if not isinstance(limits, dict):
            raise ValueError("max_added_capacity 必須是 {資源: 上限} 物件")
        if cost is not None and not (isinstance(cost, dict) and all(is_number(v) for v in cost.values())):
            raise ValueError("cost_per_unit 必須是 {資源: 單價} 物件，單價為數字")
        if budget is not None and not is_number(budget):
            raise ValueError("budget 必須是數字")
        missing = set(limits) - {r.id for r in self.model.resources}
        if missing:
            raise ValueError(f"未定義的資源：{sorted(missing)}")
        if any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in limits.values()):
            raise ValueError("max_added_capacity 必須是非負整數")
        if cost is not None and (set(limits) - set(cost) or any(v < 0 for v in cost.values())):
            raise ValueError("cost_per_unit 必須涵蓋所有可增加的資源，且不可為負")
        if budget is not None and cost is None:
            raise ValueError("設定 budget 時必須提供 cost_per_unit")
        return limits, cost, budget

    @staticmethod
    def _cost(ids, counts, cost) -> float:
        return sum(cost[r] * n for r, n in zip(ids, counts))

    def _table(self, ids, counts, stream):
        deltas = {r: n for r, n in zip(ids, counts) if n}
        scenario = Scenario("candidate", self.seed, {"resource_capacity_deltas": deltas})
        return kpi_table(self.model, run_replications(self.model, scenario, self.replications, self.noise, stream))
