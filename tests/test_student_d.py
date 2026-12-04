import json

import pytest

from app.contracts.schemas import EventSimIR
from app.experiments.kpi import compute_kpis, kpi_table, mean_ci, paired_compare, utilization
from app.experiments.monte_carlo import DurationNoise, run_replications, sample_model
from app.experiments.scenarios import Scenario, ScenarioGenerator, apply_scenario, study_scenarios
from app.experiments.study import main, run_study
from app.optimization.optimizer import ResourceOptimizer
from app.risks.analyzer import (DEPENDENCY_PROPAGATION, RESOURCE_CONTENTION, SCHEDULE_DELAY, RiskAnalyzer,
                                candidate_edges)
from app.simulation.engine import WorldEngine
from app.simulation.examples import demo_model


def contention():
    """A、B 搶同一間房；C 依賴 B；spare 資源不是瓶頸。"""
    return EventSimIR.model_validate({
        "name": "c", "resources": [{"id": "room", "capacity": 1}, {"id": "spare", "capacity": 2}],
        "activities": [
            {"id": "A", "planned_start_min": 0, "duration_min": 20, "resource_id": "room"},
            {"id": "B", "planned_start_min": 0, "duration_min": 20, "resource_id": "room"},
            {"id": "C", "planned_start_min": 20, "duration_min": 10, "resource_id": "spare", "depends_on": ["B"]},
        ]})


# ---------------------------------------------------------------- scenarios
def test_injected_events_and_overrides_take_effect():
    m = apply_scenario(contention(), Scenario("s", 1, {"resource_capacity_deltas": {"room": 2}, "duration_scale": 2},
                                              [{"type": "ACTIVITY_DELAY", "activity_id": "A", "minutes": 7},
                                               {"type": "DURATION_SCALE", "activity_id": "B", "factor": 0.5},
                                               {"type": "CAPACITY_LOSS", "resource_id": "spare", "amount": 1}]))
    assert {r.id: r.capacity for r in m.resources} == {"room": 3, "spare": 1}
    assert [(a.planned_start_min, a.duration_min) for a in m.activities] == [(7, 40), (0, 20), (20, 20)]


@pytest.mark.parametrize("overrides,events", [
    ({"resource_capacty_delta": 1}, []),
    ({"resource_capacity_deltas": {"nope": 1}}, []),
    ({"duration_scale": 0}, []),
    ({}, [{"type": "BOOM"}]),
    ({}, [{"type": "ACTIVITY_DELAY", "activity_id": "nope", "minutes": 1}]),
    ({}, [{"type": "CAPACITY_LOSS", "resource_id": "room", "amount": 1}]),  # 容量變 0
])
def test_invalid_scenarios_are_rejected(overrides, events):
    with pytest.raises(ValueError):
        apply_scenario(contention(), Scenario("s", 1, overrides, events))


def test_generator_stacks_on_baseline():
    out = ScenarioGenerator().generate(Scenario("b", 1, {"resource_capacity_delta": 2}))
    assert out[0].overrides["resource_capacity_delta"] == 3


def test_study_scenarios_include_all_kinds_and_share_seed():
    out = study_scenarios(demo_model(), Scenario("baseline", 9))
    names = [s.name for s in out]
    assert names[0] == "baseline" and len(set(names)) == len(names)
    assert any("stress" in n for n in names) and any("alternative" in n for n in names)
    assert {s.seed for s in out} == {9}
    for s in out:
        apply_scenario(demo_model(), s)


# -------------------------------------------------------------- Monte Carlo
def test_monte_carlo_is_reproducible_and_varies():
    s = Scenario("b", 3)
    a, b = run_replications(demo_model(), s, 20), run_replications(demo_model(), s, 20)
    assert [r.model_dump() for r in a.results] == [r.model_dump() for r in b.results]
    assert len({r.makespan_min for r in a.results}) > 10


def test_common_random_numbers_across_scenarios():
    noise = DurationNoise()
    base = sample_model(demo_model(), 3, 5, noise)
    changed = sample_model(apply_scenario(demo_model(), Scenario("x", 3, {"duration_scale": 2})), 3, 5, noise)
    for a, b in zip(base.activities, changed.activities):
        assert b.duration_min == pytest.approx(2 * a.duration_min)


def test_zero_noise_equals_deterministic_engine():
    runs = run_replications(demo_model(), Scenario("b", 1), 2, DurationNoise(sigma=0))
    assert runs.results[0].model_dump() == WorldEngine().run(demo_model(), seed=1).model_dump()


# ---------------------------------------------------------------------- KPI
def test_kpis_measure_lateness_against_original_plan():
    m = contention()
    assert compute_kpis(m, WorldEngine().run(m)) == {
        "makespan_min": 50, "total_delay_min": 40, "max_delay_min": 20, "delayed_activities": 2}
    shifted = apply_scenario(m, Scenario("s", 1, {"activity_start_shift_min": 5}))
    assert compute_kpis(m, WorldEngine().run(shifted))["total_delay_min"] == 55
    assert utilization(m, WorldEngine().run(m))["room"] == pytest.approx(0.8)


def test_paired_compare_and_ci():
    assert mean_ci([2.0, 2.0, 2.0]) == (2.0, 2.0, 2.0)
    out = paired_compare({"k": [1.0, 2.0]}, {"k": [0.0, 1.0]})["k"]
    assert out["mean_diff"] == -1 and out["ci_high"] == -1 and out["share_lower"] == 1
    with pytest.raises(ValueError):
        paired_compare({"k": [1.0, 2.0]}, {"k": [1.0]})


# -------------------------------------------------------------------- risks
def test_candidate_edges_distinguish_resource_and_dependency():
    m = contention()
    edges = {(e.kind, e.cause_id, e.target) for e in candidate_edges(m, WorldEngine().run(m))}
    assert edges == {(RESOURCE_CONTENTION, "room", "B"), (DEPENDENCY_PROPAGATION, "B", "C")}


def test_risk_findings_have_evidence_and_counterfactual():
    m = contention()
    run = WorldEngine().run(m)
    found = {(f.risk_type, f.activity_id): f for f in RiskAnalyzer([m]).analyze([run])}
    b, c = found[(RESOURCE_CONTENTION, "B")], found[(DEPENDENCY_PROPAGATION, "C")]
    assert b.counterfactual_reduction_min == 20 and b.counterfactual_supported
    assert c.candidate_chain == ["A", "B", "C"]
    assert [run.events[i].activity_id for i in b.supporting_event_ids] == ["A", "B"]
    assert all(f.assumption_notes for f in found.values())


def test_counterfactual_can_reject_a_candidate():
    """兩個前置同時完成：只移除其中一個不會讓 C 提早。"""
    m = EventSimIR.model_validate({"name": "t", "activities": [
        {"id": "A", "planned_start_min": 0, "duration_min": 20},
        {"id": "B", "planned_start_min": 0, "duration_min": 20},
        {"id": "C", "planned_start_min": 5, "duration_min": 1, "depends_on": ["A", "B"]}]})
    causes = [f for f in RiskAnalyzer([m]).analyze([WorldEngine().run(m)]) if f.cause_id]
    assert len(causes) == 2 and not any(f.counterfactual_supported for f in causes)


def test_analyzer_without_models_only_reports_delay():
    out = RiskAnalyzer().analyze([WorldEngine().run(contention())])
    assert {f.risk_type for f in out} == {SCHEDULE_DELAY}
    assert RiskAnalyzer().analyze([]) == []


# ------------------------------------------------------------- optimization
def test_optimizer_finds_bottleneck_and_validates():
    opt = ResourceOptimizer(contention(), replications=40)
    out = opt.propose({"max_added_capacity": {"room": 2, "spare": 2},
                       "cost_per_unit": {"room": 100, "spare": 10}}, {"minimize": "total_delay_min"})
    assert [p.changes for p in out] == [{"resource_capacity_deltas": {"room": 1}}]
    assert out[0].estimated_cost == 100
    assert out[0].validation["total_delay_min"]["ci_high"] < 0
    apply_scenario(contention(), Scenario("x", 1, out[0].changes))


def test_optimizer_respects_budget_and_no_improvement():
    opt = ResourceOptimizer(contention(), replications=20)
    assert opt.propose({"max_added_capacity": {"room": 1}, "cost_per_unit": {"room": 100}, "budget": 50}, {}) == []
    assert opt.propose({"max_added_capacity": {"spare": 2}}, {}) == []


def test_greedy_matches_exhaustive_on_small_case():
    c = {"max_added_capacity": {"room": 2, "spare": 2}}
    greedy = ResourceOptimizer(contention(), replications=20, max_exhaustive=1).propose(c, {})
    full = ResourceOptimizer(contention(), replications=20).propose(c, {})
    assert [p.changes for p in greedy] == [p.changes for p in full]


@pytest.mark.parametrize("constraints,goals", [
    ({"max_added_capacity": {"nope": 1}}, {}),
    ({"max_added_capacity": {"room": 1}, "budget": 5}, {}),
    ({"max_added_capacity": {"room": -1}}, {}),
    ({"typo": 1}, {}),
    ({}, {"minimize": "nope"}),
])
def test_optimizer_rejects_bad_input(constraints, goals):
    with pytest.raises(ValueError):
        ResourceOptimizer(contention(), replications=2).propose(constraints, goals)


# -------------------------------------------------------------------- study
def test_study_is_reproducible_and_json_serializable(tmp_path):
    a = json.dumps(run_study(demo_model(), 7, 20), sort_keys=True)
    assert a == json.dumps(run_study(demo_model(), 7, 20), sort_keys=True)
    out = tmp_path / "r.json"
    assert main(["--replications", "5", "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["duration_noise"]["calibrated"] is False
    with pytest.raises(SystemExit):
        main(["--replications", "5", "--out", str(out)])


def test_study_reports_stress_as_worse():
    report = run_study(contention(), 1, 30)
    stress = next(s for s in report["scenarios"] if "duration" in s["name"])
    assert stress["vs_baseline"]["makespan_min"]["ci_low"] > 0
    assert report["optimization"]["proposals"]


def test_kpi_table_length_matches_replications():
    assert all(len(v) == 4 for v in kpi_table(demo_model(), run_replications(demo_model(), Scenario("b", 1), 4)).values())
