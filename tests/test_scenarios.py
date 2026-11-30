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
