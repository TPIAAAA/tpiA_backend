"""參與者決策參數可設定，以及「每小時」離開模型（營隊情境回報的問題）。"""
import math

import pytest

from app.agents.population_config import PopulationConfig
from app.agents.runtime import AgentRuntime
from app.agents.sandbox import Sandbox
from app.agents.student_participant_policy import ParticipantPolicy, _hourly_probability
from app.contracts.schemas import (
    ActionType, ActivitySpec, AgentProfile, AgentState, AgentTemplate, EventSimIR, Observation,
)
from app.simulation.examples import demo_model

PID = "participant_0001"


def _profile(willingness=0.0):
    return AgentProfile(agent_id=PID, role="participant", attributes={
        "participation_willingness": willingness, "patience_min": 3.0, "info_seeking": 0.0})


def _after(policy, last, t):
    """剛完成 last、站在原地等下一步的狀態。"""
    st = AgentState(agent_id=PID, location=last, status="IDLE", beliefs={"completed": ["checkin", last]})
    return policy.decide(_profile(), st, Observation(agent_id=PID, sim_time_min=t))


def _chain(durations):
    acts, t, prev = [], 0.0, None
    for i, d in enumerate(durations):
        aid = "checkin" if i == 0 else f"act_{i:02d}"
        acts.append(ActivitySpec(id=aid, planned_start_min=t, duration_min=d,
                                 depends_on=[prev] if prev else []))
        prev, t = aid, t + d
    return acts


# ======================================================== 每小時模型
def test_total_leave_probability_depends_on_time_not_activity_count():
    """6 小時切成 18 段或 1 段，累積離開機率相同（舊模型會差很多）。"""
    w, rate = 0.5, 0.3
    one_block = _hourly_probability(rate, w, 6.0)
    survive_18 = (1 - _hourly_probability(rate, w, 20 / 60)) ** 18
    assert 1 - survive_18 == pytest.approx(one_block)
    assert one_block == pytest.approx(1 - math.exp(-rate * (1 - w) * 6))


def test_zero_rate_or_full_willingness_never_leaves():
    assert _hourly_probability(0.0, 0.0, 10) == 0.0
    assert _hourly_probability(0.3, 1.0, 10) == 0.0


def test_leave_probability_in_trace_uses_activity_duration():
    acts = _chain([20, 60, 60])
    p = ParticipantPolicy(acts)
    expected = _hourly_probability(0.3, 0.0, 1.0)
    # 找一個會離開的人，確認 trace 記錄的機率與時長
    for i in range(1, 200):
        prof = AgentProfile(agent_id=f"participant_{i:04d}", role="participant",
                            attributes={"participation_willingness": 0.0})
        st = AgentState(agent_id=prof.agent_id, location="act_01", status="IDLE",
                        beliefs={"completed": ["checkin", "act_01"]})
        out = p.decide(prof, st, Observation(agent_id=prof.agent_id, sim_time_min=80))
        if out.payload["reason"] == "low_willingness":
            assert out.payload["trace"]["p_leave"] == pytest.approx(expected, abs=1e-4)
            assert out.payload["trace"]["hours"] == 1.0
            return
    pytest.fail("200 人都沒有離開，機率計算可能有誤")


# ======================================================== 參數可設定
def test_zero_leave_and_rest_rate_disable_dropping_out():
    acts = _chain([20] + [45] * 18)
    p = ParticipantPolicy(acts, leave_rate_per_hour=0.0, rest_rate_per_hour=0.0)
    for i in range(1, 19):
        out = _after(p, f"act_{i:02d}", 20 + 45 * i)
        assert out.action_type not in (ActionType.LEAVE, ActionType.REST) or out.payload["reason"] == "agenda_finished"


def test_impatient_leave_scale_zero_keeps_people_waiting():
    p = ParticipantPolicy(demo_model().activities, impatient_leave_scale=0.0)
    st = AgentState(agent_id=PID, location="workshop_A", status="QUEUING", active_goal="workshop_A",
                    beliefs={"completed": ["checkin", "keynote"], "queue_since_min": 40.0})
    out = p.decide(_profile(), st, Observation(agent_id=PID, sim_time_min=60))
    assert out.payload["reason"] == "impatient_but_staying"


def test_rest_duration_range_is_respected():
    acts = _chain([20, 60, 60])
    p = ParticipantPolicy(acts, leave_rate_per_hour=0.0, rest_rate_per_hour=50.0, rest_duration_min=[2, 3])
    out = _after(p, "act_01", 80)
    assert out.action_type == ActionType.REST and 2 <= out.payload["trace"]["duration_min"] <= 3


@pytest.mark.parametrize("kwargs", [
    {"leave_rate_per_hour": -0.1},
    {"rest_rate_per_hour": -1},
    {"impatient_leave_scale": 1.5},
    {"rest_duration_min": [10, 5]},
    {"switch_margin_min": -1},
])
def test_invalid_params_rejected(kwargs):
    with pytest.raises(ValueError):
        ParticipantPolicy(demo_model().activities, **kwargs)


def test_params_from_config_reach_policy_and_are_validated():
    cfg = PopulationConfig.preset("conference").with_overrides(
        {"roles": {"participant": {"behavior_params": {"leave_rate_per_hour": 0.05}}}})
    policy = AgentRuntime(demo_model(), config=cfg)._policies["participant"]
    assert policy.leave_rate == 0.05
    bad = PopulationConfig.preset("conference").with_overrides(
        {"roles": {"participant": {"behavior_params": {"leave_rate_per_hour": -1}}}})
    with pytest.raises(ValueError, match="參數"):
        AgentRuntime(demo_model(), config=bad)
    typo = PopulationConfig.preset("conference").with_overrides(
        {"roles": {"participant": {"behavior_params": {"leave_rate": 0}}}})
    with pytest.raises(ValueError, match="參數錯誤"):
        AgentRuntime(demo_model(), config=typo)


# ======================================================== 營隊
def _camp_model():
    acts = _chain([20] + [45, 60, 30] * 6)
    return EventSimIR(name="camp", activities=acts,
                      agents=[AgentTemplate(role="小隊員", count=32), AgentTemplate(role="隊輔", count=4)])


def test_camp_preset_keeps_every_camper_to_the_end():
    r = Sandbox(_camp_model(), config="camp", seed=1).run()
    assert r.warnings == []
    assert r.agents == {"participant": 32, "staff": 4}
    assert r.participants["leave_reasons"] == {"agenda_finished": 32}
    assert r.participants["mean_activities"] == 19


def test_camp_aliases():
    cfg = PopulationConfig.preset("camp")
    for role in ("小隊員", "隊員", "學員", "營員"):
        assert cfg.resolve_role(role) == "participant"
    for role in ("隊輔", "小隊輔", "輔導員"):
        assert cfg.resolve_role(role) == "staff"
