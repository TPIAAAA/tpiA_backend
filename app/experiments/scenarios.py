"""Small, reproducible scenario variations for paired simulation runs."""

from copy import deepcopy
import math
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
                overrides={**baseline.overrides, "resource_capacity_delta":
                           baseline.overrides.get("resource_capacity_delta", 0) + 1},
                injected_events=deepcopy(baseline.injected_events),
            ),
            Scenario(
                name=f"{baseline.name}-start-plus-five-minutes",
                seed=baseline.seed,
                overrides={**baseline.overrides, "activity_start_shift_min":
                           baseline.overrides.get("activity_start_shift_min", 0) + 5},
                injected_events=deepcopy(baseline.injected_events),
            ),
        ]


_OVERRIDES = {
    "resource_capacity_delta", "activity_start_shift_min", "resource_capacity_deltas", "duration_scale",
}


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a number")
    return value


def _integer(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value


def _lookup(items: dict[str, dict], item_id: Any, kind: str) -> dict:
    if item_id not in items:
        raise ValueError(f"Unknown {kind}: {item_id!r}")
    return items[item_id]


def apply_scenario(ir: EventSimIR, scenario: Scenario) -> EventSimIR:
    """Apply deterministic scenario changes to an IR copy; unknown keys raise ValueError.

    Overrides:
      * ``resource_capacity_delta``: integer added to every resource capacity.
      * ``resource_capacity_deltas``: {resource_id: integer} added per resource.
      * ``activity_start_shift_min``: minutes added to every planned start.
      * ``duration_scale``: factor applied to every duration.

    Injected events (they hold for the whole run; the engine has no mid-run changes yet):
      * ``{"type": "ACTIVITY_DELAY", "activity_id", "minutes"}``
      * ``{"type": "DURATION_SCALE", "activity_id", "factor"}``
      * ``{"type": "CAPACITY_LOSS", "resource_id", "amount"}``
    """
    unknown = set(scenario.overrides) - _OVERRIDES
    if unknown:
        raise ValueError(f"Unsupported overrides: {sorted(unknown)}")
    model = ir.model_dump(mode="python")
    resources = {r["id"]: r for r in model["resources"]}
    activities = {a["id"]: a for a in model["activities"]}

    capacity_delta = _integer(scenario.overrides.get("resource_capacity_delta", 0), "resource_capacity_delta")
    start_shift = _number(scenario.overrides.get("activity_start_shift_min", 0), "activity_start_shift_min")
    scale = _number(scenario.overrides.get("duration_scale", 1), "duration_scale")
    if start_shift < 0:
        raise ValueError("activity_start_shift_min cannot be negative")
    if scale <= 0:
        raise ValueError("duration_scale must be positive")
    for resource in resources.values():
        resource["capacity"] += capacity_delta
    for resource_id, delta in scenario.overrides.get("resource_capacity_deltas", {}).items():
        _lookup(resources, resource_id, "resource")["capacity"] += _integer(delta, "resource_capacity_deltas")
    for activity in activities.values():
        activity["planned_start_min"] += start_shift
        activity["duration_min"] *= scale

    for event in scenario.injected_events:
        kind = event.get("type")
        if kind == "ACTIVITY_DELAY":
            minutes = _number(event.get("minutes"), "minutes")
            if minutes < 0:
                raise ValueError("minutes cannot be negative")
            _lookup(activities, event.get("activity_id"), "activity")["planned_start_min"] += minutes
        elif kind == "DURATION_SCALE":
            factor = _number(event.get("factor"), "factor")
            if factor <= 0:
                raise ValueError("factor must be positive")
            _lookup(activities, event.get("activity_id"), "activity")["duration_min"] *= factor
        elif kind == "CAPACITY_LOSS":
            amount = _integer(event.get("amount"), "amount")
            if amount < 1:
                raise ValueError("amount must be at least 1")
            _lookup(resources, event.get("resource_id"), "resource")["capacity"] -= amount
        else:
            raise ValueError(f"Unsupported injected event type: {kind!r}")

    for resource in resources.values():
        if resource["capacity"] < 1:
            raise ValueError(f"Scenario makes resource {resource['id']} capacity less than 1")
    return EventSimIR.model_validate(model)


def study_scenarios(ir: EventSimIR, baseline: Scenario) -> list[Scenario]:
    """Baseline, stress and alternative scenarios; all share the baseline seed."""

    def variant(name: str, overrides: dict | None = None, events: list[dict] | None = None) -> Scenario:
        return Scenario(f"{baseline.name}-{name}", baseline.seed,
                        {**deepcopy(baseline.overrides), **(overrides or {})},
                        deepcopy(baseline.injected_events) + (events or []))

    out = [baseline, variant("stress-duration-x1.25",
                             {"duration_scale": baseline.overrides.get("duration_scale", 1) * 1.25})]
    current = apply_scenario(ir, baseline)
    # 每個活動都測延後開始，包含有前置活動的：串成單線的時程裡，延誤要能沿依賴往後傳才看得出影響
    for activity in current.activities:
        out.append(variant(f"stress-late-{activity.id}",
                           events=[{"type": "ACTIVITY_DELAY", "activity_id": activity.id, "minutes": 15}]))
    used = {a.resource_id for a in current.activities if a.resource_id}
    for resource in current.resources:
        if resource.id not in used:
            continue
        if resource.capacity > 1:
            out.append(variant(f"stress-lose-{resource.id}",
                               events=[{"type": "CAPACITY_LOSS", "resource_id": resource.id, "amount": 1}]))
        deltas = dict(baseline.overrides.get("resource_capacity_deltas", {}))
        deltas[resource.id] = deltas.get(resource.id, 0) + 1
        out.append(variant(f"alternative-add-{resource.id}", {"resource_capacity_deltas": deltas}))
    return out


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
