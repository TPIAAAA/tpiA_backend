"""完整研究流程：情境 → Monte Carlo → KPI／成對比較 → 風險 → 最佳化，輸出可重現的 JSON。

    python -m app.experiments.study --seed 42 --replications 200 --out report.json
    python -m app.experiments.study --model my_ir.json --out report.json
"""
from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path
from statistics import fmean

from app.contracts.schemas import EventSimIR
from app.experiments.kpi import kpi_table, paired_compare, summarize, utilization
from app.experiments.monte_carlo import DurationNoise, run_replications
from app.experiments.scenarios import Scenario, study_scenarios
from app.optimization.optimizer import ResourceOptimizer
from app.risks.analyzer import RiskAnalyzer
from app.simulation.examples import demo_model


def run_study(model: EventSimIR, seed: int = 42, replications: int = 200,
              noise: DurationNoise = DurationNoise(), constraints: dict | None = None,
              goals: dict | None = None) -> dict:
    used = sorted({a.resource_id for a in model.activities if a.resource_id})
    constraints = constraints if constraints is not None else {"max_added_capacity": {r: 1 for r in used}}
    goals = goals if goals is not None else {"minimize": "total_delay_min"}
    runs = [run_replications(model, s, replications, noise)
            for s in study_scenarios(model, Scenario("baseline", seed))]
    tables = [kpi_table(model, r) for r in runs]
    base = runs[0]
    scenarios = []
    for i, (r, table) in enumerate(zip(runs, tables)):
        use = [utilization(m, x) for m, x in zip(r.models, r.results)]
        scenarios.append({
            **asdict(r.scenario), "kpi": summarize(table),
            "mean_utilization": {k: fmean(u[k] for u in use) for k in use[0]},
            "vs_baseline": None if i == 0 else paired_compare(tables[0], table)})
    return {
        "schema_version": "plan2sim.study.v1", "model": model.model_dump(mode="json"), "seed": seed,
        "replications": replications, "duration_noise": noise.provenance(),
        "scenarios": scenarios,
        "risks": [asdict(f) for f in RiskAnalyzer(base.models).analyze(base.results)],
        "optimization": {"constraints": constraints, "goals": goals, "proposals": [
            asdict(p) for p in ResourceOptimizer(model, seed, replications, noise).propose(constraints, goals)]},
        "limitations": ["時長分布未校準；結果只在指定模型與假設下成立",
                        "候選因果與反事實不等於真實因果",
                        "尚未包含 Agent 行為；注入事件整場有效，不支援中途變動",
                        "信賴區間用常態近似，未做多重比較校正"],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="學生 D：情境、風險與最佳化研究")
    ap.add_argument("--model", help="EventSimIR JSON；省略時用 demo")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--replications", type=int, default=200)
    ap.add_argument("--sigma", type=float, default=0.2, help="時長擾動（lognormal sigma）")
    ap.add_argument("--constraints", help="最佳化限制（JSON 字串）")
    ap.add_argument("--goals", help="最佳化目標（JSON 字串）")
    ap.add_argument("--out", required=True)
    ap.add_argument("--overwrite", action="store_true")
    args = ap.parse_args(argv)
    out = Path(args.out)
    if out.exists() and not args.overwrite:
        ap.error(f"{out} 已存在；要覆蓋請加 --overwrite")
    model = (EventSimIR.model_validate_json(Path(args.model).read_text(encoding="utf-8"))
             if args.model else demo_model())
    report = run_study(model, args.seed, args.replications, DurationNoise(sigma=args.sigma),
                       json.loads(args.constraints) if args.constraints else None,
                       json.loads(args.goals) if args.goals else None)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    for s in report["scenarios"]:
        k = s["kpi"]
        print(f"{s['name']:45} 總時長 {k['makespan_min']['mean']:7.1f}  總延誤 {k['total_delay_min']['mean']:7.1f}")
    print(f"風險 {len(report['risks'])} 項、改善方案 {len(report['optimization']['proposals'])} 項 → {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
