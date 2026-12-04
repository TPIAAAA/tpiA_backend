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
    r = _run(profiles=[_participant(arrival_offset_min=25.0)], grant_late_required=False)
    assert r.leave_reasons == {"required_closed": 1} and sum(r.joined.values()) == 0


def test_late_arrival_gets_late_checkin_and_continues():
    """補辦預設受理：遲到者補報到後繼續參加後面的活動。"""
    r = _run(profiles=[_participant(arrival_offset_min=25.0)])
    assert r.late_granted == {"checkin": 1} and r.joined["checkin"] == 0
    assert r.completed["keynote"] == 1 and "required_closed" not in r.leave_reasons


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
    r = _run(profiles=[_participant(arrival_offset_min=600.0)], horizon_after_min=700.0,
             grant_late_required=False)
    asks = [e for e in r.events if e.action == "ASK"]
    assert [e.reason for e in asks] == ["required_closed_ask"]
    assert r.states["participant_0001"].beliefs["late_requested"] == "checkin"
    assert r.leave_reasons == {"required_closed": 1}


def test_queue_question_does_not_set_late_requested():
    model = demo_model()
    world = AgentWorld(model)
    world.run([])
    agent = _Agent(_participant(), AgentState(agent_id="participant_0001"), "participant")
    world._apply(agent, ActionProposal(agent_id="participant_0001", action_type=ActionType.ASK, payload={
        "target": "checkin", "reason": "impatient_ask", "trace": {"waited_min": 9}}), 5.0)
    assert agent.state.beliefs == {"asked_about": "checkin"}


# ======================================================== 由 sandbox 整合進來的規則
from app.agents.population_config import PopulationConfig  # noqa: E402
from app.contracts.schemas import AgentTemplate  # noqa: E402


def _with_agents(model=None, **counts):
    model = model or demo_model()
    return model.model_copy(update={"agents": [AgentTemplate(role=r, count=n) for r, n in counts.items()]})


def _run_cfg(model, config, seed=1, **kw):
    return AgentWorld(model, AgentRuntime(model, config=config, seed=seed), **kw).run(seed=seed)


@pytest.fixture(scope="module", params=["engine", "agents"])
def demo_by_mode(request):
    return request.param, _run(seed=1, schedule=request.param)


def test_demo_runs_cleanly_in_both_modes(demo_by_mode):
    mode, r = demo_by_mode
    assert r.warnings == [] and r.rejected == {}
    assert r.activities.completed_activities == 4
    assert all(s.status == "LEFT" for s in r.states.values())
    participants = [k for k in r.states if k.startswith("participant")]
    for k in participants:  # 每位參與者都完成（或補辦）了報到才參加其他活動
        done = r.states[k].beliefs.get("completed", [])
        if len(done) > 1:
            assert done[0] == "checkin"


def test_early_arrivals_get_a_lead_in_clock():
    """demo 的參與者最早提早 30 分到：時鐘往前延伸，事件時間換算回原議程（可能是負數）。"""
    r = _run(seed=1)
    assert r.lead_in_min == 30.0
    assert min(e.sim_time_min for e in r.events) < 0
    assert r.activities == WorldEngine().run(demo_model(), seed=1)
    with pytest.raises(ValueError, match="lead_in_min"):
        AgentWorld(demo_model(), lead_in_min=-1)


def test_checkin_is_a_service_queue_served_by_staff():
    r = _run(seed=1)
    st = r.activity_stats["checkin"]
    assert st.kind == "service" and st.max_queue > 50 and st.mean_service_wait_min > 0
    staffed = _run_cfg(_with_agents(participant=200, staff=20), "conference")
    assert staffed.activity_stats["checkin"].mean_service_wait_min < st.mean_service_wait_min
    assert staffed.joined["checkin"] > r.joined["checkin"]


def test_engine_mode_unserved_queue_goes_to_late_checkin():
    """engine 模式：報到照預定 20 分結束，沒排到的人請求補辦。"""
    r = _run(seed=1)
    assert r.late_granted["checkin"] > 0
    assert r.joined["checkin"] + r.late_granted["checkin"] <= 200


def test_agents_mode_understaffed_checkin_cascades_delay():
    """agents 模式：報到要等隊伍清空才結束，依賴它的 keynote 跟著延後。"""
    r = _run(seed=1, schedule="agents")
    start = {e.activity_id: e.sim_time_min for e in r.activities.events if e.event_type == "ACTIVITY_STARTED"}
    end = {e.activity_id: e.sim_time_min for e in r.activities.events if e.event_type == "ACTIVITY_FINISHED"}
    assert end["checkin"] > 20 + 20 and start["keynote"] >= end["checkin"]
    assert r.activities.delays_min["keynote"] >= 20
    assert r.activities.makespan_min > WorldEngine().run(demo_model(), seed=1).makespan_min


def test_agents_mode_respects_resource_capacity():
    """classrooms 容量 1：兩個 workshop 不能同時進行（與 WorldEngine 同規則）。"""
    model = demo_model()
    model = model.model_copy(update={"resources": [
        r.model_copy(update={"capacity": 1}) if r.id == "classrooms" else r for r in model.resources]})
    r = _run(model, seed=1, schedule="agents")
    ev = {(e.activity_id, e.event_type): e.sim_time_min for e in r.activities.events}
    a = (ev["workshop_A", "ACTIVITY_STARTED"], ev["workshop_A", "ACTIVITY_FINISHED"])
    b = (ev["workshop_B", "ACTIVITY_STARTED"], ev["workshop_B", "ACTIVITY_FINISHED"])
    assert a[1] <= b[0] or b[1] <= a[0]


def test_seats_limit_attendance_and_create_overflow():
    seats = {"workshop_A": 30, "workshop_B": 30}
    model = _with_agents(participant=200, staff=20)
    r = AgentWorld(model, AgentRuntime(model, seed=4), seats=seats).run(seed=4)
    assert r.warnings == []
    for ws in seats:
        assert r.activity_stats[ws].attendance <= 30 and r.completed[ws] <= 30
    assert max(r.activity_stats[ws].max_overflow for ws in seats) > 0


def test_speaker_overrun_only_extends_sessions_in_agents_mode():
    cfg = PopulationConfig.preset("conference").with_overrides(
        {"roles": {"speaker": {"behavior_params": {"activities": ["keynote", "workshop_A", "workshop_B"]}}}})
    model = _with_agents(participant=100, staff=20, speaker=3)
    two_way = _run_cfg(model, cfg, seed=2, schedule="agents")
    keynote = two_way.activity_stats["keynote"]
    assert keynote.speaker_overrun_min > 0
    ev = {(e.activity_id, e.event_type): e.sim_time_min for e in two_way.activities.events}
    length = ev["keynote", "ACTIVITY_FINISHED"] - ev["keynote", "ACTIVITY_STARTED"]
    assert 30 + keynote.speaker_overrun_min <= length < 30 + keynote.speaker_overrun_min + 1
    one_way = _run_cfg(model, cfg, seed=2)
    assert one_way.activity_stats["keynote"].speaker_overrun_min == 0
    assert one_way.leave_reasons.get("schedule_done") == 3


def test_staff_leads_dispatch_teams_to_the_overloaded_checkin():
    r = _run(seed=1)
    assert r.dispatches > 0
    staff = [s for k, s in r.states.items() if k.startswith("staff")]
    assert any(s.beliefs.get("dispatched_to") == "checkin" for s in staff)
    quiet = AgentWorld(demo_model(), AgentRuntime(demo_model(), seed=1), coordinator=False).run(seed=1)
    assert quiet.dispatches == 0


def test_no_service_desk_without_staff():
    r = _run_cfg(_with_agents(participant=30), "conference")
    assert r.activity_stats["checkin"].kind == "session" and r.completed["checkin"] > 0


def test_agents_mode_is_reproducible_and_rerun_starts_fresh():
    world = AgentWorld(demo_model(), AgentRuntime(demo_model(), seed=3), schedule="agents", seats={"workshop_A": 20})
    first = world.run(seed=3)
    assert world.run(seed=3) == first
    assert AgentWorld(demo_model(), AgentRuntime(demo_model(), seed=3), schedule="agents").run(seed=4) != first


def test_empty_population_still_runs_the_agenda():
    r = _run(profiles=[], schedule="agents")
    assert r.states == {} and r.activities.completed_activities == 4 and r.warnings == []


@pytest.mark.parametrize("kwargs", [{"schedule": "both"}, {"seats": {"nowhere": 1}},
                                    {"service_activities": ["nowhere"]}, {"tick_min": float("nan")},
                                    {"horizon_after_min": float("inf")}])
def test_invalid_world_arguments(kwargs):
    with pytest.raises(ValueError):
        AgentWorld(demo_model(), **kwargs)


def test_custom_runtime_cannot_be_shifted():
    class Fixed:
        behaviors = {None: "participant"}

        def role_of(self, profile):
            return None

    with pytest.raises(ValueError, match="lead_in_min=0"):
        AgentWorld(demo_model(), Fixed()).run([_participant(arrival_offset_min=-10.0)])


def test_cli_agents_mode(capsys):
    assert main(["--seed", "1", "--schedule", "agents", "--config", "campus_open_day"]) == 0
    out = capsys.readouterr().out
    assert "208 位 Agent" in out and "警告：無" in out


def test_agents_mode_shortens_a_late_compressible_activity():
    """agents 模式與 WorldEngine 同規則：晚開始的可壓縮活動（休息）縮短，最短到 min_duration_min。"""
    model = demo_model()
    model = model.model_copy(update={"activities": [
        a.model_copy(update={"min_duration_min": 10}) if a.id == "keynote" else a for a in model.activities]})
    r = _run(model, seed=1, schedule="agents")
    ev = {(e.activity_id, e.event_type): e.sim_time_min for e in r.activities.events}
    late = r.activities.delays_min["keynote"]
    planned = next(a.duration_min for a in model.activities if a.id == "keynote")
    assert late > 0
    assert ev["keynote", "ACTIVITY_FINISHED"] - ev["keynote", "ACTIVITY_STARTED"] == pytest.approx(
        max(10, planned - late), abs=1)  # 逐分鐘推進，誤差 1 分內
