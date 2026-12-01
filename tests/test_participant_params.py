"""參與者決策參數可設定，以及「每小時」離開模型（營隊情境回報的問題）。"""
import math

import pytest

from app.agents.population import PopulationGenerator
from app.agents.population_config import PopulationConfig
from app.agents.runtime import AgentRuntime
from app.agents.sandbox import Sandbox
from app.agents.student_participant_policy import (
    ParticipantPolicy, _hourly_probability, _waiting_leave_probability,
)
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
    {"impatient_leave_scale": -0.1},
    {"impatient_leave_scale": float("nan")},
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


# ======================================================== 因等候離開：從 0 累加，速度依耐心
def test_waiting_leave_probability_starts_at_zero_and_grows_slower_with_patience():
    p = lambda waited, patience: _waiting_leave_probability(1.0, 0.5, waited, patience)
    assert p(0, 10) == 0.0
    values = [p(w, 10) for w in range(0, 61, 5)]
    assert values == sorted(values) and len(set(values)) == len(values)
    assert all(p(w, 30) < p(w, 10) < p(w, 5) for w in (1, 10, 60))
    assert p(30, 30) == pytest.approx(p(10, 10))          # 耐心 3 倍 → 累加慢 3 倍
    assert p(10.01, 10) - p(9.99, 10) < 0.001             # 超過耐心的那一刻沒有跳升


def _queue_out(policy, i, waited, patience, willingness=0.5, waits=None):
    aid = f"participant_{i:04d}"
    prof = AgentProfile(agent_id=aid, role="participant", attributes={
        "participation_willingness": willingness, "patience_min": patience, "info_seeking": 0.0})
    st = AgentState(agent_id=aid, location="workshop_A", status="QUEUING", active_goal="workshop_A",
                    beliefs={"completed": ["checkin", "keynote"], "queue_since_min": 40.0,
                             "finished_activities": ["checkin", "keynote"]})
    return policy.decide(prof, st, Observation(agent_id=aid, sim_time_min=40.0 + waited,
                                               perceived_waits=waits or {}))


def test_population_leave_share_matches_formula():
    p = ParticipantPolicy(demo_model().activities)
    for patience in (5, 10, 30):
        for waited in (0, 5, 20, 60):
            left = sum(_queue_out(p, i, waited, patience).action_type == ActionType.LEAVE for i in range(1, 2001))
            assert left / 2000 == pytest.approx(_waiting_leave_probability(1.0, 0.5, waited, patience), abs=0.04)


def test_leaving_is_permanent_and_independent_of_tick_size():
    """機率只增不減：某時刻會離開的人，之後任何時刻問都會離開，與多久問一次無關。"""
    p = ParticipantPolicy(demo_model().activities)
    for i in range(1, 50):
        decisions = [_queue_out(p, i, w / 10, 10).action_type == ActionType.LEAVE for w in range(0, 600)]
        assert decisions == sorted(decisions)


def test_switches_to_shorter_queue_before_leaving():
    p = ParticipantPolicy(demo_model().activities, impatient_leave_scale=1000.0)
    out = _queue_out(p, 1, 5, 10, waits={"workshop_A": 20.0, "workshop_B": 0.0})
    assert out.action_type == ActionType.MOVE and out.payload["reason"] == "switch_queue"


# ======================================================== 營隊
def _camp_model():
    acts = _chain([20] + [45, 60, 30] * 6)
    return EventSimIR(name="camp", activities=acts,
                      agents=[AgentTemplate(role="小隊員", count=32), AgentTemplate(role="隊輔", count=4)])


@pytest.mark.parametrize("seed", range(1, 6))
def test_camp_preset_keeps_early_leaving_within_five_percent(seed):
    r = Sandbox(_camp_model(), config="camp", seed=seed).run()
    assert r.warnings == []
    assert r.agents == {"participant": 32, "staff": 4}
    reasons = r.participants["leave_reasons"]
    assert set(reasons) <= {"agenda_finished", "low_willingness"}
    assert reasons.get("low_willingness", 0) <= 32 * 0.05


def test_camp_leave_rate_rarely_exceeds_five_percent_in_one_event():
    """32 人、8.25 小時：單場 2 人以上（> 5%）提早離開的機率應低於 1%（精確計算，不靠抽樣）。"""
    cfg = PopulationConfig.preset("camp")
    rate = cfg.behavior_of("participant")[1]["leave_rate_per_hour"]
    people = PopulationGenerator(config=cfg).generate([AgentTemplate(role="學員", count=32)], 42)
    none, one = 1.0, 0.0
    for person in people:
        p = _hourly_probability(rate, person.attributes["participation_willingness"], 8.25)
        none, one = none * (1 - p), one * (1 - p) + none * p
    assert 0 < 1 - none - one < 0.01


def test_camp_can_be_set_to_full_attendance():
    cfg = PopulationConfig.preset("camp").with_overrides(
        {"roles": {"participant": {"behavior_params": {"leave_rate_per_hour": 0.0}}}})
    r = Sandbox(_camp_model(), config=cfg, seed=1).run()
    assert r.participants["leave_reasons"] == {"agenda_finished": 32}
    assert r.participants["mean_activities"] == 19


def test_camp_aliases():
    cfg = PopulationConfig.preset("camp")
    for role in ("小隊員", "隊員", "學員", "營員"):
        assert cfg.resolve_role(role) == "participant"
    for role in ("隊輔", "小隊輔", "輔導員"):
        assert cfg.resolve_role(role) == "staff"
