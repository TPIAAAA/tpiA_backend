"""針對組員審查意見補的測試：活動延遲、遲到與報到、depends_on、重疊時段、中文角色名等。"""
from collections import Counter, defaultdict
from statistics import mean

import pytest

from app.agents.agenda import build_slots
from app.agents.population import GROUP_RHO, PopulationGenerator
from app.agents.staff_policy import StaffPolicy
from app.agents.student_participant_policy import ParticipantPolicy
from app.contracts.schemas import (
    ActionType, ActivitySpec, AgentProfile, AgentState, AgentTemplate, Observation,
)
from app.simulation.examples import demo_model

PID = "participant_0001"


def _participant(**attrs):
    base = {"arrival_offset_min": 0.0, "patience_min": 10.0, "participation_willingness": 0.9,
            "info_seeking": 0.0, "topic_preferences": {"lecture": 0.3, "workshop": 0.4, "social": 0.3}}
    base.update(attrs)
    return AgentProfile(agent_id=PID, role="participant", attributes=base)


def _staff(agent_id, **attrs):
    base = {"team_id": "staff_t1_00", "team_role": "member", "responsiveness": 0.5,
            "service_time_mean_min": 2.0}
    base.update(attrs)
    return AgentProfile(agent_id=agent_id, role="staff", attributes=base)


def _obs(t, agent_id=PID, **waits):
    return Observation(agent_id=agent_id, sim_time_min=t, perceived_waits=waits)


def _pp():
    return ParticipantPolicy.from_model(demo_model())


def _sp():
    return StaffPolicy.from_model(demo_model())


# demo 實際情況：checkin 0~20、keynote 20~50、workshop_A 50~75（皆比預定晚）
AT_46 = {"started_activities": ["checkin", "keynote"], "finished_activities": ["checkin"]}
AT_66 = {"started_activities": ["checkin", "keynote", "workshop_A", "workshop_B"],
         "finished_activities": ["checkin", "keynote", "workshop_B"]}


# ======================================================== A1 活動延遲
def test_participant_keeps_queuing_for_delayed_workshop():
    st = AgentState(agent_id=PID, location="workshop_A", status="QUEUING", active_goal="workshop_A",
                    beliefs={"completed": ["checkin", "keynote"], "queue_since_min": 60.0, **AT_66})
    out = _pp().decide(_participant(), st, _obs(66))
    assert out.action_type == ActionType.WAIT and out.payload["reason"] == "queuing"


def test_participant_without_actual_status_keeps_current_queue():
    st = AgentState(agent_id=PID, location="workshop_A", status="QUEUING", active_goal="workshop_A",
                    beliefs={"completed": ["checkin", "keynote"], "queue_since_min": 60.0})
    out = _pp().decide(_participant(), st, _obs(66))
    assert out.payload["reason"] == "queuing"


def test_participant_skips_activity_that_actually_finished():
    st = AgentState(agent_id=PID, location="keynote", status="IDLE",
                    beliefs={"completed": ["checkin", "keynote"],
                             "started_activities": AT_66["started_activities"],
                             "finished_activities": ["checkin", "keynote", "workshop_A"]})
    assert _pp().decide(_participant(), st, _obs(45)).payload["target"] == "workshop_B"


def _all_staff(t, beliefs, location="keynote"):
    staff = PopulationGenerator().generate([AgentTemplate(role="staff", count=8)], 3)
    return [_sp().decide(s, AgentState(agent_id=s.agent_id, location=location, status="ATTENDING",
                                       beliefs=beliefs), _obs(t, s.agent_id)) for s in staff]


def test_staff_stay_at_delayed_keynote():
    outs = _all_staff(46, AT_46)
    assert all(o.payload.get("target") == "keynote" for o in outs)
    assert all(o.action_type != ActionType.LEAVE for o in outs)


def test_staff_cover_delayed_workshop_instead_of_no_station():
    outs = _all_staff(66, AT_66, location="workshop_A")
    assert {o.payload.get("target") for o in outs} == {"workshop_A"}


def test_staff_no_early_shift_end_while_activity_runs():
    st = lambda b: AgentState(agent_id="staff_0001", location="workshop_A", status="ATTENDING",
                              beliefs=b)
    out = _sp().decide(_staff("staff_0001"), st(AT_66), _obs(90, "staff_0001"))
    assert out.action_type != ActionType.LEAVE
    done = {**AT_66, "finished_activities": ["checkin", "keynote", "workshop_A", "workshop_B"]}
    out = _sp().decide(_staff("staff_0001"), st(done), _obs(90, "staff_0001"))
    assert out.action_type == ActionType.LEAVE


# ======================================================== A2 必要的報到
def test_late_arrival_checks_in_first():
    out = _pp().decide(_participant(arrival_offset_min=25.0), AgentState(agent_id=PID), _obs(26))
    assert out.action_type == ActionType.MOVE and out.payload["target"] == "checkin"
    assert out.payload["reason"] == "required_first"


def test_checkin_queue_does_not_jump_to_keynote():
    st = AgentState(agent_id=PID, location="checkin", status="QUEUING", active_goal="checkin",
                    beliefs={"queue_since_min": 15.0})
    out = _pp().decide(_participant(), st, _obs(21))
    assert out.action_type == ActionType.WAIT and out.payload["target"] == "checkin"


def test_closed_required_activity_asks_then_leaves():
    st = AgentState(agent_id=PID, location="checkin", status="IDLE", beliefs=dict(AT_46))
    out = _pp().decide(_participant(), st, _obs(30))
    assert out.action_type == ActionType.ASK and out.payload["trace"]["request"] == "late_required"
    st2 = st.model_copy(update={"beliefs": {**AT_46, "late_requested": "checkin"}})
    out2 = _pp().decide(_participant(), st2, _obs(31))
    assert out2.action_type == ActionType.LEAVE and out2.payload["reason"] == "required_closed"


def test_queue_question_is_not_a_late_request():
    """排隊時問過（asked_about）不代表請求過補報到，仍要先 ASK 一次。"""
    st = AgentState(agent_id=PID, location="checkin", status="IDLE",
                    beliefs={**AT_46, "asked_about": "checkin"})
    out = _pp().decide(_participant(), st, _obs(30))
    assert out.action_type == ActionType.ASK and out.payload["trace"]["request"] == "late_required"


# ======================================================== A3 depends_on
def test_build_slots_respects_depends_on():
    a = ActivitySpec(id="A", planned_start_min=0, duration_min=10)
    b = ActivitySpec(id="B", planned_start_min=0, duration_min=10, depends_on=["A"])
    c = ActivitySpec(id="C", planned_start_min=0, duration_min=10)
    assert [s.ids for s in build_slots([b, a, c])] == [["A", "C"], ["B"]]


def test_dependent_activity_is_attended_after_prerequisite():
    a = ActivitySpec(id="A", planned_start_min=0, duration_min=10)
    b = ActivitySpec(id="B", planned_start_min=0, duration_min=10, depends_on=["A"])
    p = ParticipantPolicy([a, b], required_activities=[])
    st = AgentState(agent_id=PID, location="A", status="IDLE",
                    beliefs={"completed": ["A"], "started_activities": ["A"],
                             "finished_activities": ["A"]})
    out = p.decide(_participant(), st, _obs(12))
    assert out.action_type == ActionType.MOVE and out.payload["target"] == "B"


# ======================================================== B1 時段重疊
def test_overlapping_slots_split_staff():
    targets = Counter(
        _sp().decide(_staff(f"staff_{i:04d}"),
                     AgentState(agent_id=f"staff_{i:04d}", location="checkin"),
                     _obs(16, f"staff_{i:04d}")).payload["target"]
        for i in range(1, 9))
    assert targets == {"checkin": 4, "keynote": 4}


# ======================================================== B2 中文角色名
@pytest.mark.parametrize("role,prefix,attr", [
    ("參與者", "participant", "group_id"),
    ("觀眾", "participant", "group_id"),
    ("Participants", "participant", "group_id"),
    ("工作人員", "staff", "team_id"),
    ("Staff Members", "staff", "team_id"),
])
def test_role_aliases(role, prefix, attr):
    out = PopulationGenerator(strict_roles=True).generate([AgentTemplate(role=role, count=3)], 1)
    assert [p.agent_id for p in out] == [f"{prefix}_{i:04d}" for i in range(1, 4)]
    assert all(attr in p.attributes and p.role == role for p in out)
    assert out[0].attributes["population_meta"]["role_kind"] == prefix


def test_unknown_role_warns_or_raises():
    with pytest.warns(UserWarning):
        PopulationGenerator().generate([AgentTemplate(role="外星人", count=1)], 0)
    with pytest.raises(ValueError):
        PopulationGenerator(strict_roles=True).generate([AgentTemplate(role="外星人", count=1)], 0)


# ======================================================== B3 組內相關係數
def _pearson(xs, ys):
    mx, my = mean(xs), mean(ys)
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return cov / (sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys)) ** 0.5


@pytest.mark.parametrize("attr", ["walking_speed_mps", "arrival_offset_min"])
def test_member_correlation_matches_group_rho(attr):
    out = PopulationGenerator().generate([AgentTemplate(role="participant", count=8000)], 21)
    groups = defaultdict(list)
    for p in out:
        groups[p.attributes["group_id"]].append(p.attributes[attr])
    pairs = [(v[0], v[1]) for v in groups.values() if len(v) >= 2]
    r = _pearson([a for a, _ in pairs], [b for _, b in pairs])
    assert abs(r - GROUP_RHO[attr]) < 0.07


# ======================================================== B4 隊長處理自己站點過載
def test_lead_requests_backup_for_own_overloaded_station():
    sid = "staff_0001"
    lead = _staff(sid, team_role="lead")
    out = _sp().decide(lead, AgentState(agent_id=sid, location="checkin", status="ATTENDING"),
                       _obs(5, sid, checkin=40))
    assert out.action_type == ActionType.ASK and out.payload["trace"]["request"] == "backup"
    again = _sp().decide(lead, AgentState(agent_id=sid, location="checkin", status="ATTENDING",
                                          beliefs={"escalated_about": "checkin"}),
                         _obs(6, sid, checkin=40))
    assert again.action_type == ActionType.ATTEND


# ======================================================== C goals
def test_goals_bias_activity_choice():
    st = AgentState(agent_id=PID, location="keynote", status="IDLE",
                    beliefs={"completed": ["checkin", "keynote"]})
    for goal in ("workshop_A", "workshop_B"):
        prof = _participant().model_copy(update={"goals": [goal]})
        assert _pp().decide(prof, st, _obs(45)).payload["target"] == goal
