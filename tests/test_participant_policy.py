from app.agents.population import PopulationGenerator
from app.agents.student_participant_policy import ParticipantPolicy
from app.contracts.schemas import ActionType, AgentProfile, AgentState, AgentTemplate, Observation
from app.simulation.examples import demo_model


def _policy(**kw):
    return ParticipantPolicy.from_model(demo_model(), **kw)


def _profile(**attrs):
    base = {"arrival_offset_min": 0.0, "patience_min": 10.0, "participation_willingness": 0.9,
            "info_seeking": 0.0, "topic_preferences": {"lecture": 0.3, "workshop": 0.4, "social": 0.3}}
    base.update(attrs)
    return AgentProfile(agent_id="participant_0001", role="participant", attributes=base)


def _obs(t, **waits):
    return Observation(agent_id="participant_0001", sim_time_min=t, perceived_waits=waits)


def test_waits_until_arrival_then_moves_to_checkin():
    p = _policy()
    prof = _profile(arrival_offset_min=5.0)
    early = p.decide(prof, AgentState(agent_id="participant_0001"), _obs(2))
    assert early.action_type == ActionType.WAIT and early.payload["reason"] == "not_arrived"
    on_time = p.decide(prof, AgentState(agent_id="participant_0001"), _obs(6))
    assert on_time.action_type == ActionType.MOVE and on_time.payload["target"] == "checkin"


def test_joins_when_at_target():
    st = AgentState(agent_id="participant_0001", location="checkin", status="IDLE")
    out = _policy().decide(_profile(), st, _obs(1))
    assert out.action_type == ActionType.JOIN and out.payload["target"] == "checkin"


def test_attending_keeps_attending():
    st = AgentState(agent_id="participant_0001", location="keynote", status="ATTENDING",
                    active_goal="keynote", beliefs={"completed": ["checkin"]})
    assert _policy().decide(_profile(), st, _obs(20)).action_type == ActionType.ATTEND


def test_topic_preference_drives_workshop_choice():
    p = _policy(activity_topics={"workshop_A": "workshop", "workshop_B": "social"})
    st = AgentState(agent_id="participant_0001", location="keynote", status="IDLE",
                    beliefs={"completed": ["checkin", "keynote"]})
    likes_social = _profile(topic_preferences={"lecture": 0.1, "workshop": 0.1, "social": 0.8})
    likes_ws = _profile(topic_preferences={"lecture": 0.1, "workshop": 0.8, "social": 0.1})
    assert p.decide(likes_social, st, _obs(45)).payload["target"] == "workshop_B"
    assert p.decide(likes_ws, st, _obs(45)).payload["target"] == "workshop_A"


def test_long_perceived_wait_shifts_choice():
    p = _policy()
    st = AgentState(agent_id="participant_0001", location="keynote", status="IDLE",
                    beliefs={"completed": ["checkin", "keynote"]})
    out = p.decide(_profile(), st, _obs(45, workshop_A=30.0, workshop_B=0.0))
    assert out.payload["target"] == "workshop_B"


def test_patient_agent_keeps_queuing():
    st = AgentState(agent_id="participant_0001", location="checkin", status="QUEUING",
                    active_goal="checkin", beliefs={"queue_since_min": 0.0})
    out = _policy().decide(_profile(patience_min=10), st, _obs(5))
    assert out.action_type == ActionType.WAIT and out.payload["reason"] == "queuing"


def test_impatient_required_activity_stays():
    st = AgentState(agent_id="participant_0001", location="checkin", status="QUEUING",
                    active_goal="checkin", beliefs={"queue_since_min": 0.0})
    out = _policy().decide(_profile(patience_min=3, participation_willingness=0.05), st, _obs(15))
    assert out.payload["reason"] == "impatient_but_required"


def test_impatient_switches_to_shorter_parallel_queue():
    st = AgentState(agent_id="participant_0001", location="workshop_A", status="QUEUING",
                    active_goal="workshop_A",
                    beliefs={"completed": ["checkin", "keynote"], "queue_since_min": 40.0})
    out = _policy().decide(_profile(patience_min=3), st, _obs(50, workshop_A=20, workshop_B=1))
    assert out.action_type == ActionType.MOVE and out.payload["reason"] == "switch_queue"
    assert out.payload["target"] == "workshop_B"


def test_impatient_asks_once_when_curious():
    base = {"completed": ["checkin", "keynote"], "queue_since_min": 40.0}
    st = AgentState(agent_id="participant_0001", location="workshop_A", status="QUEUING",
                    active_goal="workshop_A", beliefs=base)
    prof = _profile(patience_min=3, info_seeking=1.0, participation_willingness=1.0)
    assert _policy().decide(prof, st, _obs(50)).action_type == ActionType.ASK
    st2 = st.model_copy(update={"beliefs": {**base, "asked_about": "workshop_A"}})
    assert _policy().decide(prof, st2, _obs(50)).action_type == ActionType.WAIT


def test_impatient_unwilling_leaves_optional_activity():
    st = AgentState(agent_id="participant_0001", location="workshop_A", status="QUEUING",
                    active_goal="workshop_A",
                    beliefs={"completed": ["checkin", "keynote"], "queue_since_min": 40.0})
    out = _policy().decide(_profile(patience_min=3, participation_willingness=0.0), st, _obs(50))
    assert out.action_type == ActionType.LEAVE and out.payload["reason"] == "impatient_leave"


def test_group_member_follows_leader():
    st = AgentState(agent_id="participant_0001", location="keynote", status="IDLE",
                    beliefs={"completed": ["checkin", "keynote"], "group_target": "workshop_B"})
    out = _policy().decide(_profile(group_role="member"), st, _obs(45, workshop_B=30.0))
    assert out.payload["target"] == "workshop_B" and out.payload["reason"] == "follow_group"


def test_leaves_when_agenda_finished_or_missed():
    st = AgentState(agent_id="participant_0001", location="workshop_A", status="IDLE",
                    beliefs={"completed": ["checkin", "keynote", "workshop_A"]})
    out = _policy().decide(_profile(), st, _obs(70))
    assert out.action_type == ActionType.LEAVE and out.payload["reason"] == "agenda_finished"


def test_does_not_mutate_inputs():
    st = AgentState(agent_id="participant_0001", location="keynote", status="IDLE",
                    beliefs={"completed": ["checkin"]})
    before = st.model_dump()
    _policy().decide(_profile(), st, _obs(16))
    assert st.model_dump() == before


def test_reproducible_and_traceable_over_generated_population():
    profiles = PopulationGenerator().generate([AgentTemplate(role="participant", count=300)], 5)
    st = lambda pid: AgentState(agent_id=pid, location="keynote", status="IDLE",
                                beliefs={"completed": ["checkin", "keynote"]})
    obs = lambda pid: Observation(agent_id=pid, sim_time_min=45)
    a = [_policy(seed=1).decide(p, st(p.agent_id), obs(p.agent_id)) for p in profiles]
    b = [_policy(seed=1).decide(p, st(p.agent_id), obs(p.agent_id)) for p in profiles]
    assert [x.model_dump() for x in a] == [x.model_dump() for x in b]
    assert all("reason" in x.payload for x in a)
    kinds = {x.action_type for x in a}
    assert ActionType.MOVE in kinds  # 大多數人前往工作坊
    targets = {x.payload.get("target") for x in a if x.action_type == ActionType.MOVE}
    assert targets == {"workshop_A", "workshop_B"}  # 偏好不同 → 兩個都有人選
