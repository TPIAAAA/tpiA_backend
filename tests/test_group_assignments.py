"""營隊分組闖關：group_assignments 讓指定小隊去指定的平行活動（app/agents/student_participant_policy.py）。"""
from collections import defaultdict

import pytest
from fastapi.testclient import TestClient

from app.agents.population_config import PopulationConfig
from app.agents.runtime import AgentRuntime
from app.agents.student_participant_policy import ParticipantPolicy
from app.contracts.schemas import ActivitySpec, EventSimIR
from app.main import app
from app.simulation.agent_world import AgentWorld

# 報到 → 時段一（A、B 兩關同時）→ 時段二（兩關對調）→ 結業
ROUNDS = {"時段一A": ("時段一", "教室A", [1, 2]), "時段一B": ("時段一", "教室B", [3, 4]),
          "時段二A": ("時段二", "教室A", [3, 4]), "時段二B": ("時段二", "教室B", [1, 2])}


def _model() -> EventSimIR:
    acts = [{"id": "報到", "planned_start_min": 0, "duration_min": 10, "resource_id": "中廊"}]
    for aid, (slot, room, _) in ROUNDS.items():
        start, prev = (10, ["報到"]) if slot == "時段一" else (50, ["時段一A", "時段一B"])
        acts.append({"id": aid, "planned_start_min": start, "duration_min": 40, "resource_id": room,
                     "depends_on": prev})
    acts.append({"id": "結業", "planned_start_min": 90, "duration_min": 10, "resource_id": "中廊",
                 "depends_on": ["時段二A", "時段二B"]})
    return EventSimIR.model_validate({
        "name": "分組闖關", "activities": acts,
        "resources": [{"id": r, "capacity": 1} for r in ("中廊", "教室A", "教室B")],
        "agents": [{"role": "小隊員", "count": 16}]})


def _camp(assignments) -> PopulationConfig:
    return PopulationConfig.preset("camp").with_overrides({
        "group_size_weights": {4: 1.0},
        "roles": {"participant": {"behavior_params": {"group_assignments": assignments}}}})


def test_each_team_goes_only_to_its_assigned_room():
    model = _model()
    assignments = {aid: teams for aid, (_, _, teams) in ROUNDS.items()}
    runtime = AgentRuntime(model, config=_camp(assignments), seed=7)
    profiles = runtime.generate_population(7)
    team_of = {p.agent_id: int(p.attributes["group_id"].rsplit("_", 1)[-1]) + 1 for p in profiles}
    assert sorted(set(team_of.values())) == [1, 2, 3, 4]

    result = AgentWorld(model, runtime, seats={aid: 8 for aid in ROUNDS}).run(profiles, seed=7)

    went = defaultdict(set)
    for agent_id, state in result.states.items():
        for aid in state.beliefs.get("completed", []):
            if aid in ROUNDS:
                went[aid].add(team_of[agent_id])
    for aid, (_, _, teams) in ROUNDS.items():
        assert went[aid] == set(teams), aid
        assert result.joined[aid] == 8
    assert all(s.max_overflow == 0 for aid, s in result.activity_stats.items() if aid in ROUNDS)


def test_group_id_strings_work_and_unlisted_activities_stay_open():
    model = _model()
    runtime = AgentRuntime(model, config=_camp({"時段一A": [1, 2]}), seed=3)
    profiles = runtime.generate_population(3)
    first_two = sorted({p.attributes["group_id"] for p in profiles})[:2]
    by_id = AgentRuntime(model, config=_camp({"時段一A": first_two}), seed=3)
    a = AgentWorld(model, runtime, seats={aid: 8 for aid in ROUNDS}).run(profiles, seed=3)
    b = AgentWorld(model, by_id, seats={aid: 8 for aid in ROUNDS}).run(profiles, seed=3)
    assert a.joined == b.joined and a.joined["時段一A"] == 8 and a.joined["時段一B"] == 8


@pytest.mark.parametrize("assignments, match", [
    ({"不存在": [1]}, "未定義的活動"),
    ({"時段一A": []}, "至少一個小隊"),
    ({"時段一A": [0]}, "至少一個小隊"),
    ({"時段一A": [True]}, "至少一個小隊"),
])
def test_invalid_assignments_are_rejected(assignments, match):
    acts = [ActivitySpec(id="時段一A", planned_start_min=0, duration_min=10)]
    with pytest.raises(ValueError, match=match):
        ParticipantPolicy(acts, group_assignments=assignments)


def test_agent_run_api_accepts_assignments_through_population_overrides():
    model = _model().model_dump(mode="json")
    overrides = {"group_size_weights": {"4": 1.0},
                 "roles": {"participant": {"behavior_params": {
                     "group_assignments": {aid: teams for aid, (_, _, teams) in ROUNDS.items()}}}}}
    with TestClient(app) as client:
        r = client.post("/api/v1/agent-runs", json={"model": model, "seed": 7, "population": "camp",
                                                    "population_overrides": overrides,
                                                    "seats": {aid: 8 for aid in ROUNDS}})
        assert r.status_code == 202, r.text
        result = client.get(f"/api/v1/agent-runs/{r.json()['id']}").json()["result"]
        assert all(result["joined"][aid] == 8 for aid in ROUNDS)
        assert all(result["activity_stats"][aid]["max_overflow"] == 0 for aid in ROUNDS)

        bad = {"roles": {"participant": {"behavior_params": {"group_assignments": {"不存在": [1]}}}}}
        r = client.post("/api/v1/agent-runs", json={"model": model, "population": "camp",
                                                    "population_overrides": bad})
        assert r.status_code == 422 and "未定義的活動" in r.text
