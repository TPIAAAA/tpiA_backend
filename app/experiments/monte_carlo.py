"""Monte Carlo：執行前抽樣活動時長，再交給確定性的 WorldEngine。

共同亂數（CRN）：每個倍率只由 (seed, stream, replication, activity_id) 決定，
所以不同情境的同一次重複遇到同樣的時長擾動，可以成對比較。
"""
from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass

from app.contracts.schemas import EventSimIR, SimulationResult
from app.experiments.scenarios import Scenario, apply_scenario
from app.simulation.engine import WorldEngine


@dataclass(frozen=True)
class DurationNoise:
    """時長倍率 ~ lognormal(median=1, sigma)，截斷在 [low, high]。預設值未經實測校準。"""
    sigma: float = 0.2
    low: float = 0.5
    high: float = 2.0

    def __post_init__(self):
        if self.sigma < 0 or not 0 < self.low <= 1 <= self.high:
            raise ValueError("需要 sigma >= 0 且 0 < low <= 1 <= high")

    def provenance(self) -> dict:
        return {"distribution": "lognormal", "median": 1.0, "sigma": self.sigma,
                "clip": [self.low, self.high], "calibrated": False, "source": "研究假設，待實測資料"}


@dataclass
class ScenarioRuns:
    scenario: Scenario
    models: list[EventSimIR]          # 每次重複實際執行的模型（時長已抽樣）
    results: list[SimulationResult]


def _key(*parts) -> int:
    return int.from_bytes(hashlib.sha256("|".join(map(str, parts)).encode()).digest()[:8], "big")


def sample_model(model: EventSimIR, seed: int, replication: int, noise: DurationNoise,
                 stream: str = "main") -> EventSimIR:
    data = model.model_dump(mode="python")
    for a in data["activities"]:
        rng = random.Random(_key(seed, stream, replication, a["id"]))
        a["duration_min"] *= max(noise.low, min(noise.high, rng.lognormvariate(0.0, noise.sigma)))
    return EventSimIR.model_validate(data)


def run_replications(model: EventSimIR, scenario: Scenario, replications: int = 200,
                     noise: DurationNoise = DurationNoise(), stream: str = "main") -> ScenarioRuns:
    if replications < 2:
        raise ValueError("replications 至少要 2")
    changed = apply_scenario(model, scenario)
    models = [sample_model(changed, scenario.seed, i, noise, stream) for i in range(replications)]
    return ScenarioRuns(scenario, models, [WorldEngine().run(m, seed=scenario.seed) for m in models])
