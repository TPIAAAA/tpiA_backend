from collections import Counter

import pytest

from app.agents.archetypes import Archetype, ArchetypeSet, assign_goals
from app.agents.runtime import AgentRuntime
from app.contracts.schemas import ActionProposal, ActionType, AgentProfile, AgentState, EventSimIR
from app.simulation.agent_world import AgentWorld, _Agent, main
from app.simulation.engine import WorldEngine
from app.simulation.examples import demo_model


def _run(model=None, seed=42, profiles=None, **kw):
    model = model or demo_model()
    return AgentWorld(model, AgentRuntime(model, seed=seed), **kw).run(profiles, seed=seed)


def _participant(agent_id="participant_0001", **attrs):
    base = {"arrival_offset_min": 0.0, "patience_min": 60.0, "participation_willingness": 1.0, "info_seeking": 0.0}
    return AgentProfile(agent_id=agent_id, role="participant", attributes={**base, **attrs})


def test_policies_and_validator_agree_on_the_payload():
    """整合測試：三種 policy 產生的行動都要能通過驗證器。"""
    model = EventSimIR.model_validate({**demo_model().model_dump(), "agents": [
        {"role": r, "count": n} for r, n in (("參與者", 60), ("工作人員", 8), ("講者", 3), ("保全", 2), ("志工", 2))]})
    r = _run(model)
    kinds = {(e.agent_id.split("_")[0], e.action) for e in r.events if e.accepted}
    assert {("participant", "MOVE"), ("participant", "JOIN"), ("participant", "ATTEND"),
            ("staff", "MOVE"), ("staff", "ATTEND"), ("speaker", "MOVE"), ("speaker", "ATTEND")} <= kinds
    assert r.rejected == {}


def test_same_seed_is_reproducible_and_inputs_are_not_modified():
    model = demo_model()
    profiles = AgentRuntime(model, seed=1).generate_population(1)
    before = [p.model_dump() for p in profiles]
    a, b = _run(seed=1, profiles=profiles), _run(seed=1, profiles=profiles)
    assert a == b and [p.model_dump() for p in profiles] == before
    assert _run(seed=2).events != a.events


def test_activity_timeline_is_not_affected_by_agents():
    assert _run().activities == WorldEngine().run(demo_model(), seed=42)


@pytest.mark.parametrize("seed", range(5))
def test_world_invariants(seed):
    r = _run(seed=seed)
    start = {e.activity_id: e.sim_time_min for e in r.activities.events if e.event_type == "ACTIVITY_STARTED"}
    end = {e.activity_id: e.sim_time_min for e in r.activities.events if e.event_type == "ACTIVITY_FINISHED"}
    left, location = set(), {}
    for e in r.events:
        if not e.accepted:
            continue
        if e.agent_id in left:
            assert e.action == "WAIT"                       # 離場後不再行動
        if e.action == "MOVE":
            assert e.sim_time_min < end[e.target]
            location[e.agent_id] = e.target                  # 抵達後才可能 JOIN
        elif e.action == "JOIN":
            assert location[e.agent_id] == e.target and e.sim_time_min < end[e.target]
        elif e.action == "ATTEND" and e.reason == "attending":
            assert e.sim_time_min >= start[e.target]         # 活動開始前不算參加
        elif e.action == "LEAVE":
            left.add(e.agent_id)
    for i in r.joined:
        assert 0 <= r.completed[i] <= r.joined[i] <= 200
    for s in r.states.values():
        done = s.beliefs.get("completed", [])
        assert len(done) == len(set(done))
        assert not {"workshop_A", "workshop_B"} <= set(done)  # 平行活動不能都參加
    assert left == set(r.states) and sum(r.leave_reasons.values()) == len(left)


def test_staff_stay_at_a_delayed_activity():
    """keynote 預定 45 分結束，實際 50 分；工作人員不可提早離開。"""
    r = _run()
    moves = [e for e in r.events if e.agent_id.startswith("staff") and e.action == "MOVE"
             and e.target.startswith("workshop")]
    assert moves and min(e.sim_time_min for e in moves) >= 50


def test_late_arrival_after_required_activity_closed_leaves():
    r = _run(profiles=[_participant(arrival_offset_min=25.0)])
    assert r.leave_reasons == {"required_closed": 1} and sum(r.joined.values()) == 0


def test_queue_before_start_then_join():
    """提早到的人排隊，活動一開始就算參加。"""
    model = EventSimIR.model_validate({"name": "m", "activities": [
        {"id": "開幕", "planned_start_min": 10, "duration_min": 5}]})
    r = _run(model, profiles=[_participant(arrival_offset_min=-5.0)])
    reasons = [(e.sim_time_min, e.action) for e in r.events]
    assert (7.0, "JOIN") in reasons and r.completed == {"開幕": 1}


def test_activity_shorter_than_a_tick_is_still_completed():
    model = EventSimIR.model_validate({"name": "m", "activities": [
        {"id": "合照", "planned_start_min": 10.2, "duration_min": 0.3},
        {"id": "散場", "planned_start_min": 12, "duration_min": 5}]})
    r = _run(model, profiles=[_participant(arrival_offset_min=-10.0)])
    assert r.completed == {"合照": 1, "散場": 1}


def test_group_members_follow_the_leader():
    attrs = {"group_id": "g", "group_size": 3, "participation_willingness": 1.0}
    profiles = [_participant("participant_0001", group_role="leader", **attrs)] + [
        _participant(f"participant_000{i}", group_role="member", **attrs) for i in (2, 3)]
    profiles[0] = profiles[0].model_copy(update={"goals": ["workshop_B"]})
    for p in profiles[1:]:
        p.goals.append("workshop_A")                         # 自己想去 A，仍跟著 leader
    r = _run(profiles=profiles)
    assert r.completed["workshop_B"] == 3 and r.completed["workshop_A"] == 0


def test_interests_change_attendance():
    model = demo_model()
    profiles = AgentRuntime(model, seed=3).generate_population(3)
    archetypes = ArchetypeSet(event="e", archetypes={"participant": [
        Archetype(label="類", goals=["參加活動"], interests=["workshop_B"])]})
    plain = _run(seed=3, profiles=profiles).completed
    keen = _run(seed=3, profiles=assign_goals(profiles, archetypes, 3)).completed
    assert keen["workshop_B"] > plain["workshop_B"] * 1.5
    assert keen["checkin"] == plain["checkin"]


def test_rejected_actions_do_not_change_state():
    class Bad:
        behaviors = {None: "participant"}

        def role_of(self, profile):
            return None

        def decide(self, profile, state, observation):
            from app.contracts.schemas import ActionProposal
            return ActionProposal(agent_id=profile.agent_id, action_type="MOVE", payload={"target": "不存在"})

    r = AgentWorld(demo_model(), Bad(), horizon_after_min=0).run([_participant()])
    s = r.states["participant_0001"]
    assert s.status == "IDLE" and s.location is None and r.rejected["MOVE"] == 76
    assert Counter(e.accepted for e in r.events) == {False: 1}  # 重複的不重複記錄


def test_bad_arguments():
    with pytest.raises(ValueError):
        AgentWorld(demo_model(), tick_min=0)
    with pytest.raises(ValueError, match="重複"):
        _run(profiles=[_participant(), _participant()])


def test_cli(capsys):
    assert main(["--seed", "1"]) == 0
    assert "208 位 Agent" in capsys.readouterr().out


def test_late_request_is_recorded_separately_from_questions():
    r = _run(profiles=[_participant(arrival_offset_min=600.0)], horizon_after_min=700.0)
    asks = [e for e in r.events if e.action == "ASK"]
    assert [e.reason for e in asks] == ["required_closed_ask"]
    assert r.states["participant_0001"].beliefs["late_requested"] == "checkin"
    assert r.leave_reasons == {"required_closed": 1}


def test_queue_question_does_not_set_late_requested():
    model = demo_model()
    world = AgentWorld(model)
    world.run([])
    agent = _Agent(_participant(), AgentState(agent_id="participant_0001"), True)
    world._apply(agent, ActionProposal(agent_id="participant_0001", action_type=ActionType.ASK, payload={
        "target": "checkin", "reason": "impatient_ask", "trace": {"waited_min": 9}}), 5.0, set())
    assert agent.state.beliefs == {"asked_about": "checkin"}
