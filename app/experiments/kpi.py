"""KPI、統計摘要與成對比較。

延誤一律相對於「參考模型（原計畫）」的預定開始時間，而不是情境自己的預定時間；
否則把活動整體往後排的情境會看起來沒有延誤。
"""
from __future__ import annotations

from statistics import NormalDist, fmean, stdev

from app.contracts.schemas import EventSimIR, SimulationResult
from app.experiments.monte_carlo import ScenarioRuns

KPI_NAMES = ("makespan_min", "total_delay_min", "max_delay_min", "delayed_activities")
EPS = 1e-6


def event_times(result: SimulationResult) -> tuple[dict[str, float], dict[str, float]]:
    started, finished = {}, {}
    for e in result.events:
        if e.event_type == "ACTIVITY_STARTED":
            started[e.activity_id] = e.sim_time_min
        elif e.event_type == "ACTIVITY_FINISHED":
            finished[e.activity_id] = e.sim_time_min
    return started, finished


def compute_kpis(reference: EventSimIR, result: SimulationResult) -> dict[str, float]:
    started, _ = event_times(result)
    late = [max(0.0, started[a.id] - a.planned_start_min) for a in reference.activities]
    return {"makespan_min": result.makespan_min, "total_delay_min": sum(late),
            "max_delay_min": max(late, default=0.0),
            "delayed_activities": float(sum(x > EPS for x in late))}


def utilization(model: EventSimIR, result: SimulationResult) -> dict[str, float]:
    """資源忙碌時間 ÷（容量 × 總時長）。"""
    started, finished = event_times(result)
    busy = {r.id: 0.0 for r in model.resources}
    for a in model.activities:
        if a.resource_id:
            busy[a.resource_id] += finished[a.id] - started[a.id]
    return {r.id: busy[r.id] / (r.capacity * result.makespan_min) if result.makespan_min else 0.0
            for r in model.resources}


def _quantile(values: list[float], q: float) -> float:
    xs = sorted(values)
    pos = (len(xs) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def mean_ci(values: list[float], confidence: float = 0.95) -> tuple[float, float, float]:
    """平均與常態近似信賴區間；樣本少於 30 時區間偏窄。"""
    m = fmean(values)
    half = NormalDist().inv_cdf(0.5 + confidence / 2) * stdev(values) / len(values) ** 0.5
    return m, m - half, m + half


def kpi_table(reference: EventSimIR, runs: ScenarioRuns) -> dict[str, list[float]]:
    rows = [compute_kpis(reference, r) for r in runs.results]
    return {k: [row[k] for row in rows] for k in KPI_NAMES}


def summarize(table: dict[str, list[float]]) -> dict[str, dict[str, float]]:
    out = {}
    for name, values in table.items():
        m, lo, hi = mean_ci(values)
        out[name] = {"mean": m, "ci_low": lo, "ci_high": hi, "sd": stdev(values),
                     "p50": _quantile(values, 0.5), "p95": _quantile(values, 0.95)}
    return out


def paired_compare(base: dict[str, list[float]], other: dict[str, list[float]]) -> dict[str, dict[str, float]]:
    """other − base；負值代表減少。兩邊必須用相同 seed／stream／重複次數產生。"""
    out = {}
    for name in base:
        if len(base[name]) != len(other[name]):
            raise ValueError("成對比較需要相同的重複次數")
        diff = [b - a for a, b in zip(base[name], other[name])]
        m, lo, hi = mean_ci(diff)
        out[name] = {"mean_diff": m, "ci_low": lo, "ci_high": hi,
                     "share_lower": sum(d < -EPS for d in diff) / len(diff)}
    return out
