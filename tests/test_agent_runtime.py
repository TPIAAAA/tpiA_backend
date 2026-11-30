from collections import Counter
from statistics import mean

import pytest

from app.agents.base import NoOpPolicy
from app.agents.population_config import PopulationConfig
from app.agents.runtime import BEHAVIORS, AgentRuntime, register_behavior
from app.agents.scheduled_policy import ScheduledRolePolicy
from app.agents.staff_policy import StaffPolicy
from app.agents.student_participant_policy import ParticipantPolicy
from app.contracts.schemas import (
    ActionProposal, ActionType, AgentProfile, AgentState, AgentTemplate, Observation,
)
from app.simulation.examples import demo_model

TALKS = ["keynote", "workshop_A", "workshop_B"]


def _model(*templates):
    m = demo_model()
    return m.model_copy(update={"agents": [AgentTemplate(role=r, count=n) for r, n in templates]})


def _obs(t, agent_id):
    return Observation(agent_id=agent_id, sim_time_min=t)


# ======================================================== 分派
def test_runtime_routes_each_role_to_its_policy():
    model = _model(("participant", 4), ("staff", 4), ("講者", 2), ("保全", 2), ("志工", 2))
    rt = AgentRuntime(model, seed=1)
    profiles = rt.generate_population()
    kinds = {p.role: type(rt.policy_for(p)) for p in profiles}
    assert kinds == {"participant": ParticipantPolicy, "staff": StaffPolicy,
                     "講者": ScheduledRolePolicy, "保全": StaffPolicy, "志工": StaffPolicy}
    with pytest.warns(UserWarning):
        other = AgentRuntime(_model(("吉祥物", 1))).generate_population()
    assert isinstance(AgentRuntime(_model(("吉祥物", 1))).policy_for(other[0]), NoOpPolicy)


def test_runtime_decide_matches_underlying_policy_and_labels_behavior():
    model = _model(("participant", 3))
    rt = AgentRuntime(model, seed=5)
    p = rt.generate_population()[0]
    st = AgentState(agent_id=p.agent_id)
    via_runtime = rt.decide(p, st, _obs(30, p.agent_id))
    direct = ParticipantPolicy.from_model(model, seed=5).decide(p, st, _obs(30, p.agent_id))
    assert via_runtime.payload.pop("behavior") == "participant"
    assert via_runtime.model_dump() == direct.model_dump()


def test_new_roles_have_population_traits():
    profiles = AgentRuntime(_model(("講者", 3), ("志工", 400))).generate_population(seed=2)
    speaker = profiles[0].attributes
    assert profiles[0].agent_id == "speaker_0001"
    assert {"arrive_before_min", "talk_overrun_min"} <= set(speaker)
    volunteers = profiles[3:]
    assert all("team_id" in p.attributes for p in volunteers)
    assert mean(p.attributes["experience_level"] == "novice" for p in volunteers) > 0.6


# ======================================================== 排程型行為（講者）
def _speaker(agent_id="speaker_0001", **attrs):
    return AgentProfile(agent_id=agent_id, role="speaker", attributes={"arrive_before_min": 10.0, **attrs})


def test_speaker_timeline():
    p = ScheduledRolePolicy(demo_model().activities, assigned=["keynote"])
    sp = _speaker()
    def act(t, **st):
        return p.decide(sp, AgentState(agent_id=sp.agent_id, **st), _obs(t, sp.agent_id))
    assert act(0).payload["reason"] == "before_call_time"      # keynote 15 開始、提前 10 分 → 5 分前不用到
    assert act(6).action_type == ActionType.MOVE
    assert act(10, location="keynote").payload["reason"] == "standby"
    assert act(20, location="keynote").action_type == ActionType.ATTEND
    # 延遲：實際上 keynote 還沒開始 → 繼續待命；實際結束 → 離開
    late = {"started_activities": ["checkin"], "finished_activities": []}
    assert act(30, location="keynote", beliefs=late).payload["reason"] == "standby"
    done = {"started_activities": ["checkin", "keynote"], "finished_activities": ["checkin", "keynote"]}
    out = act(50, location="keynote", beliefs=done)
    assert out.action_type == ActionType.LEAVE and out.payload["reason"] == "schedule_done"


def test_speakers_round_robin_and_explicit_assignment():
    p = ScheduledRolePolicy(demo_model().activities, assigned=TALKS)
    targets = [p.decide(_speaker(f"speaker_{i:04d}"), AgentState(agent_id=f"speaker_{i:04d}"),
                        _obs(14, f"speaker_{i:04d}")).payload["target"] for i in range(1, 4)]
    assert targets == TALKS
    own = _speaker(assigned_activities=["workshop_B"])
    assert p.decide(own, AgentState(agent_id=own.agent_id), _obs(45, own.agent_id)).payload["target"] == "workshop_B"


def test_speaker_with_two_talks_moves_on_after_first():
    p = ScheduledRolePolicy(demo_model().activities, assigned=["keynote", "workshop_A"], assignment="all")
    beliefs = {"started_activities": ["checkin", "keynote"], "finished_activities": ["checkin", "keynote"]}
    out = p.decide(_speaker(), AgentState(agent_id="speaker_0001", location="keynote", beliefs=beliefs),
                   _obs(46, "speaker_0001"))
    assert out.action_type == ActionType.MOVE and out.payload["target"] == "workshop_A"


# ======================================================== 只改設定就能新增／調整角色
def test_security_limited_to_stations_via_config():
    cfg = PopulationConfig.preset("conference").with_overrides(
        {"roles": {"security": {"behavior_params": {"stations": ["keynote"]}}}})
    rt = AgentRuntime(_model(("保全", 4)), config=cfg)
    outs = [rt.decide(p, AgentState(agent_id=p.agent_id), _obs(5, p.agent_id))
            for p in rt.generate_population()]
    assert {o.payload["target"] for o in outs} == {"keynote"}   # checkin 進行中也不去


def test_brand_new_role_from_config_only():
    cfg = PopulationConfig.preset("conference").with_overrides({
        "roles": {"usher": {
            "grouping": "teams",
            "attributes": {"walking_speed_mps": {"dist": "normal", "mean": 1.4, "sd": 0.1}},
            "behavior": "staff",
            "behavior_params": {"stations": ["workshop_A", "workshop_B"], "overload_wait_min": 5},
        }},
        "role_aliases": {"引導員": "usher"},
    })
    rt = AgentRuntime(_model(("引導員", 4)), config=cfg)
    profiles = rt.generate_population(strict_roles=True)
    assert profiles[0].agent_id == "usher_0001" and "team_id" in profiles[0].attributes
    targets = Counter(rt.decide(p, AgentState(agent_id=p.agent_id), _obs(45, p.agent_id)).payload["target"]
                      for p in profiles)
    assert targets == {"workshop_A": 2, "workshop_B": 2}


@pytest.mark.parametrize("role_override,match", [
    ({"behavior": "dancing"}, "dancing"),
    ({"behavior_params": {"no_such_param": 1}}, "參數錯誤"),
    ({"behavior_params": {"stations": ["nowhere"]}}, "nowhere"),
    ({"behavior": "idle", "behavior_params": {"x": 1}}, "不接受參數"),
])
def test_invalid_behavior_config_rejected_at_startup(role_override, match):
    cfg = PopulationConfig.preset("conference").with_overrides({"roles": {"security": role_override}})
    with pytest.raises(ValueError, match=match):
        AgentRuntime(demo_model(), config=cfg)


def test_invalid_scheduled_params_rejected():
    cfg = PopulationConfig.preset("conference").with_overrides(
        {"roles": {"speaker": {"behavior_params": {"assignment": "random"}}}})
    with pytest.raises(ValueError, match="assignment"):
        AgentRuntime(demo_model(), config=cfg)


# ======================================================== 用程式註冊全新行為
class _Wanderer:
    def __init__(self, target):
        self.target = target

    def decide(self, profile, state, observation):
        return ActionProposal(agent_id=profile.agent_id, action_type=ActionType.MOVE,
                              payload={"reason": "wander", "target": self.target})


def test_register_custom_behavior():
    register_behavior("wanderer", lambda model, params, seed: _Wanderer(**params))
    try:
        with pytest.raises(ValueError):
            register_behavior("wanderer", lambda m, p, s: _Wanderer("x"))
        cfg = PopulationConfig.preset("conference").with_overrides({
            "roles": {"mascot": {"attributes": {"walking_speed_mps": {"dist": "normal", "mean": 1, "sd": 0.1}},
                                 "behavior": "wanderer", "behavior_params": {"target": "main_hall"}}},
            "role_aliases": {"吉祥物": "mascot"},
        })
        rt = AgentRuntime(_model(("吉祥物", 1)), config=cfg)
        p = rt.generate_population()[0]
        out = rt.decide(p, AgentState(agent_id=p.agent_id), _obs(0, p.agent_id))
        assert out.payload["target"] == "main_hall" and out.payload["behavior"] == "wanderer"
    finally:
        BEHAVIORS.pop("wanderer", None)
