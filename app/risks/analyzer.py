"""學生 D：從已完成的世界事件與統計指標提出候選風險。

因果邊只是候選：依引擎規則找出「延誤的活動在等什麼」，再用反事實重跑檢查。
反事實成立只代表「在這個模型與假設下」有影響，不代表真實活動的因果。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from statistics import fmean

from app.contracts.schemas import EventSimIR, SimulationResult
from app.experiments.kpi import EPS, event_times
from app.simulation.engine import WorldEngine

SCHEDULE_DELAY = "SCHEDULE_DELAY"
DEPENDENCY_PROPAGATION = "DEPENDENCY_PROPAGATION"
RESOURCE_CONTENTION = "RESOURCE_CONTENTION"


@dataclass
class RiskFinding:
    risk_type: str
    supporting_event_ids: list[int]       # run_index 那次執行的 EventLog.sequence
    assumption_notes: list[str]
    activity_id: str | None = None
    cause_id: str | None = None           # 前置活動 id 或資源 id
    run_index: int | None = None          # 延誤最嚴重、作為證據的那次執行
    frequency: float = 0.0                # 出現在多少比例的執行
    mean_delay_min: float = 0.0           # 有出現時的平均延誤
    candidate_chain: list[str] = field(default_factory=list)  # 由源頭到此活動
    counterfactual_reduction_min: float | None = None  # 移除原因後，開始時間平均提早多少
    counterfactual_supported: bool | None = None


@dataclass(frozen=True)
class CausalEdge:
    kind: str
    cause_id: str
    blockers: tuple[str, ...]  # 完成後才讓此活動開始的活動
    target: str


def candidate_edges(model: EventSimIR, result: SimulationResult) -> list[CausalEdge]:
    started, finished = event_times(result)
    by_id = {a.id: a for a in model.activities}
    edges = []
    for a in model.activities:
        start = started[a.id]
        if start - a.planned_start_min <= EPS:
            continue
        ready = max([a.planned_start_min, *(finished[d] for d in a.depends_on)])
        if start - ready > EPS:  # 前置都好了還在等 → 等資源
            blockers = tuple(o for o, t in finished.items()
                             if o != a.id and by_id[o].resource_id == a.resource_id and abs(t - start) <= EPS)
            edges.append(CausalEdge(RESOURCE_CONTENTION, a.resource_id, blockers, a.id))
        else:
            edges.extend(CausalEdge(DEPENDENCY_PROPAGATION, d, (d,), a.id)
                         for d in a.depends_on if abs(finished[d] - start) <= EPS)
    return edges


def causal_chain(edges: list[CausalEdge], target: str) -> list[str]:
    """沿第一個候選阻擋者往回追；只呈現一條路徑。"""
    first = {}
    for e in edges:
        if e.blockers:
            first.setdefault(e.target, e.blockers[0])
    chain = [target]
    while chain[-1] in first and first[chain[-1]] not in chain:
        chain.append(first[chain[-1]])
    return chain[::-1]


def counterfactual_reduction(models: list[EventSimIR], runs: list[SimulationResult],
                             kind: str, cause_id: str, target: str) -> float:
    """資源：容量 +1；依賴：移除該依賴。回傳 target 開始時間平均提早的分鐘數。"""
    diffs = []
    for model, run in zip(models, runs):
        data = model.model_dump(mode="python")
        if kind == RESOURCE_CONTENTION:
            for r in data["resources"]:
                if r["id"] == cause_id:
                    r["capacity"] += 1
        else:
            for a in data["activities"]:
                if a["id"] == target:
                    a["depends_on"] = [d for d in a["depends_on"] if d != cause_id]
        changed = WorldEngine().run(EventSimIR.model_validate(data), seed=run.seed)
        diffs.append(event_times(run)[0][target] - event_times(changed)[0][target])
    return fmean(diffs)


class RiskAnalyzer:
    def __init__(self, models: list[EventSimIR] | None = None, delay_threshold_min: float = 5.0,
                 min_frequency: float = 0.1):
        """models[i] 是產生 runs[i] 的模型；沒提供時只能找出時程延誤，無法推原因。"""
        self.models = models
        self.threshold = delay_threshold_min
        self.min_frequency = min_frequency

    def analyze(self, runs: list[SimulationResult]) -> list[RiskFinding]:
        if self.models is not None and len(self.models) != len(runs):
            raise ValueError("models 與 runs 數量必須相同")
        if not runs:
            return []
        delays: dict[tuple, list[tuple[float, int]]] = defaultdict(list)
        edges_by_run = []
        for i, run in enumerate(runs):
            edges = candidate_edges(self.models[i], run) if self.models is not None else []
            edges_by_run.append(edges)
            for activity_id, d in run.delays_min.items():
                if d > self.threshold:
                    delays[(SCHEDULE_DELAY, None, activity_id)].append((d, i))
            for e in edges:
                if run.delays_min[e.target] > self.threshold:
                    delays[(e.kind, e.cause_id, e.target)].append((run.delays_min[e.target], i))

        findings = []
        for (kind, cause, target), seen in delays.items():
            frequency = len(seen) / len(runs)
            if frequency < self.min_frequency:
                continue
            _, worst = max(seen, key=lambda x: (x[0], -x[1]))
            edge = next((e for e in edges_by_run[worst]
                         if (e.kind, e.cause_id, e.target) == (kind, cause, target)), None)
            notes = [f"延誤門檻 {self.threshold:g} 分鐘；頻率是模型條件下的模擬結果，不是真實機率"]
            reduction = None
            if edge:
                reduction = counterfactual_reduction(self.models, runs, kind, cause, target)
                notes.append("候選因果：以" + ("資源容量 +1" if kind == RESOURCE_CONTENTION else "移除此依賴")
                             + "重跑檢查，僅在本模型與假設下成立")
            findings.append(RiskFinding(
                risk_type=kind, supporting_event_ids=self._evidence(runs[worst], target, edge),
                assumption_notes=notes, activity_id=target, cause_id=cause, run_index=worst,
                frequency=frequency, mean_delay_min=fmean(d for d, _ in seen),
                candidate_chain=causal_chain(edges_by_run[worst], target) if edge else [],
                counterfactual_reduction_min=reduction,
                counterfactual_supported=None if reduction is None else reduction > EPS))
        return sorted(findings, key=lambda f: (-f.frequency * f.mean_delay_min, f.risk_type,
                                               f.activity_id, f.cause_id or ""))

    @staticmethod
    def _evidence(run: SimulationResult, target: str, edge: CausalEdge | None) -> list[int]:
        blockers = edge.blockers if edge else ()
        return [e.sequence for e in run.events
                if (e.activity_id == target and e.event_type == "ACTIVITY_STARTED")
                or (e.activity_id in blockers and e.event_type == "ACTIVITY_FINISHED")]
