import pytest

from app.experiments.scenarios import Scenario, ScenarioGenerator, ScenarioRunner, apply_scenario
from app.simulation.examples import demo_model


def test_generator_creates_two_alternatives_with_common_seed():
    baseline = Scenario(name="demo", seed=17)

    scenarios = ScenarioGenerator().generate(baseline)

    assert len(scenarios) == 2
    assert {scenario.seed for scenario in scenarios} == {baseline.seed}
    assert scenarios[0].overrides == {"resource_capacity_delta": 1}
    assert scenarios[1].overrides == {"activity_start_shift_min": 5}


def test_runner_compares_schedule_and_resource_results_reproducibly():
    ir = demo_model()
    scenarios = ScenarioGenerator().generate(Scenario(name="demo", seed=17))
    runner = ScenarioRunner()

    first = runner.run(ir, scenarios)
    second = runner.run(ir, scenarios)

    assert len(first) == 2
    assert [item.simulation.model_dump() for item in first] == [
        item.simulation.model_dump() for item in second
    ]
    assert [item.resource_capacity for item in first] == [item.resource_capacity for item in second]
    assert [item.resource_busy_min for item in first] == [item.resource_busy_min for item in second]
    assert first[0].simulation.seed == first[1].simulation.seed == 17
    assert first[0].resource_capacity["main_hall"] == 2
    assert first[1].simulation.makespan_min == first[0].simulation.makespan_min + 5
    assert first[1].resource_busy_min["main_hall"] == first[0].resource_busy_min["main_hall"]


def test_scenario_rejects_invalid_capacity_override():
    ir = demo_model()
    scenario = Scenario(name="invalid", seed=1, overrides={"resource_capacity_delta": -3})

    with pytest.raises(ValueError, match="capacity less than 1"):
        apply_scenario(ir, scenario)


def test_study_delays_every_activity_including_chained_ones():
    """編譯器把單線時程串成依賴鏈後，每個活動仍要有 stress-late 情境，且延誤會往後傳。"""
    from app.compiler.compiler import SimulationModelCompiler
    from app.contracts.schemas import EventSimIR
    from app.experiments.scenarios import study_scenarios
    from app.simulation.engine import WorldEngine
    from tests.test_documents_compiler import _timeline

    ir = SimulationModelCompiler().compile(
        _timeline(("報到", 0, 25), ("始業式", 25, 20), ("分組", 45, 30), ("午餐", 75, 60)))
    assert [a.depends_on for a in ir.activities][1:] == [["報到"], ["始業式"], ["分組"]]

    scenarios = study_scenarios(ir, Scenario("baseline", 42))
    late = {s.name: s for s in scenarios if "stress-late" in s.name}
    assert set(late) == {f"baseline-stress-late-{a.id}" for a in ir.activities}

    base = WorldEngine().run(ir, seed=42).makespan_min
    delayed = WorldEngine().run(apply_scenario(ir, late["baseline-stress-late-始業式"]), seed=42).makespan_min
    assert delayed == base + 15  # 中段延誤沿依賴鏈傳到最後一個活動
