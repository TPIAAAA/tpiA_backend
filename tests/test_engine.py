import pytest
from pydantic import ValidationError
from app.simulation.examples import demo_model
from app.simulation.engine import WorldEngine
from app.contracts.schemas import EventSimIR, AgentProfile, AgentState, Observation, ActionType
from app.agents.base import NoOpPolicy


def test_demo_runs_all_activities_and_dependencies():
    result = WorldEngine().run(demo_model())
    assert result.completed_activities == result.total_activities == 4
    assert result.delays_min["keynote"] >= 5
    assert result.delays_min["workshop_A"] >= 10
    assert len(result.events) == 8


def test_same_input_repeatable():
    a = WorldEngine().run(demo_model(), seed=42)
    b = WorldEngine().run(demo_model(), seed=42)
    assert a.model_dump() == b.model_dump()


def test_resource_capacity_one_serializes_events():
    ir = EventSimIR.model_validate({
        "name": "single-room", "resources": [{"id": "room", "capacity": 1}],
        "activities": [
            {"id": "A", "planned_start_min": 0, "duration_min": 5, "resource_id": "room"},
            {"id": "B", "planned_start_min": 0, "duration_min": 3, "resource_id": "room"},
        ],
    })
    result = WorldEngine().run(ir)
    assert result.delays_min["B"] == 5
    assert result.makespan_min == 8


def test_two_resource_types_run_in_parallel_and_respect_dependencies():
    ir = EventSimIR.model_validate({
        "name": "two-resources-and-dependency",
        "resources": [
            {"id": "room", "capacity": 1},
            {"id": "equipment", "capacity": 1},
        ],
        "activities": [
            {"id": "prepare-room", "planned_start_min": 0, "duration_min": 5,
             "resource_id": "room"},
            {"id": "prepare-equipment", "planned_start_min": 0, "duration_min": 3,
             "resource_id": "equipment"},
            {"id": "session", "planned_start_min": 0, "duration_min": 4,
             "resource_id": "room", "depends_on": ["prepare-room"]},
        ],
    })

    result = WorldEngine().run(ir, seed=23)
    starts = {
        event.activity_id: event.sim_time_min
        for event in result.events
        if event.event_type == "ACTIVITY_STARTED"
    }

    assert starts == {
        "prepare-room": 0,
        "prepare-equipment": 0,
        "session": 5,
    }
    assert result.makespan_min == 9


def test_invalid_ir_rejected():
    with pytest.raises(ValidationError):
        EventSimIR.model_validate({"name": "bad", "activities": [
            {"id": "A", "planned_start_min": 0, "duration_min": 1,
             "depends_on": ["B"]},
            {"id": "B", "planned_start_min": 0, "duration_min": 1,
             "depends_on": ["A"]},
        ]})


def test_agent_contract_is_separate():
    profile = AgentProfile(agent_id="p1", role="participant")
    state = AgentState(agent_id="p1")
    observation = Observation(agent_id="p1", sim_time_min=0)
    proposal = NoOpPolicy().decide(profile, state, observation)
    assert proposal.action_type == ActionType.WAIT


def test_compressible_activity_shrinks_only_when_late():
    from app.simulation.engine import effective_duration
    ir = EventSimIR.model_validate({
        "name": "break", "resources": [],
        "activities": [
            {"id": "A", "planned_start_min": 0, "duration_min": 20},
            {"id": "rest", "planned_start_min": 10, "duration_min": 10, "depends_on": ["A"], "min_duration_min": 4},
            {"id": "B", "planned_start_min": 20, "duration_min": 5, "depends_on": ["rest"]},
        ],
    })
    started = {e.activity_id: e.sim_time_min for e in WorldEngine().run(ir).events if e.event_type == "ACTIVITY_STARTED"}
    assert started == {"A": 0, "rest": 20, "B": 24}  # 休息晚 10 分，縮到最短 4 分
    assert effective_duration(10, 4, 3) == 7 and effective_duration(10, 4, 0) == 10
    assert effective_duration(10, None, 30) == 10 and effective_duration(3, 4, 5) == 3  # 比最短還短時不動
