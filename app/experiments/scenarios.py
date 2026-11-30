"""Small, reproducible scenario variations for paired simulation runs."""

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from app.contracts.schemas import EventSimIR, SimulationResult
from app.simulation.engine import WorldEngine


@dataclass
class Scenario:
    name: str
    seed: int
    overrides: dict[str, Any] = field(default_factory=dict)
    injected_events: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ScenarioRunResult:
    """Simulation output plus resource metrics for comparing scenarios."""

    scenario: Scenario
    simulation: SimulationResult
    resource_capacity: dict[str, int]
    resource_busy_min: dict[str, float]
    resource_peak_concurrency: dict[str, int]


class ScenarioGenerator:
    """Generate two controlled alternatives using the baseline's common seed."""

    def generate(self, baseline: Scenario) -> list[Scenario]:
        """Return capacity-buffer and schedule-shift alternatives.

        Overrides are relative to the input model, so the generated scenarios
        can be reused against different EventSimIR models. Both preserve the
        baseline seed, enabling paired comparisons.
        """
        return [
            Scenario(
                name=f"{baseline.name}-capacity-plus-one",
                seed=baseline.seed,
                overrides={**baseline.overrides, "resource_capacity_delta": 1},
                injected_events=deepcopy(baseline.injected_events),
            ),
            Scenario(
                name=f"{baseline.name}-start-plus-five-minutes",
                seed=baseline.seed,
                overrides={**baseline.overrides, "activity_start_shift_min": 5},
                injected_events=deepcopy(baseline.injected_events),
            ),
        ]


def apply_scenario(ir: EventSimIR, scenario: Scenario) -> EventSimIR:
    """Apply supported, deterministic scenario overrides to an IR copy.

    Supported overrides:
      * ``resource_capacity_delta``: integer added to every resource capacity.
      * ``activity_start_shift_min``: minutes added to every planned start.
    """
    model = ir.model_dump(mode="python")
    capacity_delta = scenario.overrides.get("resource_capacity_delta", 0)
    start_shift = scenario.overrides.get("activity_start_shift_min", 0)
    if isinstance(capacity_delta, bool) or not isinstance(capacity_delta, int):
        raise ValueError("resource_capacity_delta must be an integer")
    if isinstance(start_shift, bool) or not isinstance(start_shift, (int, float)):
        raise ValueError("activity_start_shift_min must be a number")
    if start_shift < 0:
        raise ValueError("activity_start_shift_min cannot be negative")

    for resource in model["resources"]:
        resource["capacity"] += capacity_delta
        if resource["capacity"] < 1:
            raise ValueError(f"Scenario makes resource {resource['id']} capacity less than 1")
    for activity in model["activities"]:
        activity["planned_start_min"] += start_shift
    return EventSimIR.model_validate(model)


class ScenarioRunner:
    """Run scenarios against one IR and report comparable resource metrics."""

    def run(self, ir: EventSimIR, scenarios: list[Scenario]) -> list[ScenarioRunResult]:
        results: list[ScenarioRunResult] = []
        for scenario in scenarios:
            scenario_ir = apply_scenario(ir, scenario)
            simulation = WorldEngine().run(scenario_ir, seed=scenario.seed)
            capacities = {resource.id: resource.capacity for resource in scenario_ir.resources}
            busy: dict[str, float] = {resource_id: 0.0 for resource_id in capacities}
            peak: dict[str, int] = {resource_id: 0 for resource_id in capacities}
            active: dict[str, int] = {resource_id: 0 for resource_id in capacities}

            event_by_activity: dict[str, dict[str, Any]] = {}
            for event in simulation.events:
                if event.resource_id is None:
                    continue
                activity_events = event_by_activity.setdefault(
                    event.activity_id, {"resource_id": event.resource_id}
                )
                activity_events[event.event_type] = event.sim_time_min
            for activity_events in event_by_activity.values():
                started = activity_events.get("ACTIVITY_STARTED")
                finished = activity_events.get("ACTIVITY_FINISHED")
                # Completed runs have both timestamps. Keep this defensive so
                # future partial-run events do not count as completed usage.
                if started is None or finished is None:
                    continue
                resource_id = activity_events["resource_id"]
                busy[resource_id] += finished - started

            # Sweep the event log in its deterministic order to find peak usage.
            for event in simulation.events:
                if event.resource_id is None:
                    continue
                if event.event_type == "ACTIVITY_FINISHED":
                    active[event.resource_id] -= 1
                elif event.event_type == "ACTIVITY_STARTED":
                    active[event.resource_id] += 1
                    peak[event.resource_id] = max(peak[event.resource_id], active[event.resource_id])

            results.append(
                ScenarioRunResult(
                    scenario=scenario,
                    simulation=simulation,
                    resource_capacity=capacities,
                    resource_busy_min={key: round(value, 3) for key, value in busy.items()},
                    resource_peak_concurrency=peak,
                )
            )
        return results
