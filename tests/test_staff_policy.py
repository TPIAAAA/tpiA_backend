from app.agents.population import PopulationGenerator
from app.agents.staff_policy import StaffPolicy
from app.contracts.schemas import ActionType, AgentProfile, AgentState, AgentTemplate, Observation
from app.simulation.examples import demo_model


def _policy(**kw):
    return StaffPolicy.from_model(demo_model(), **kw)


def _staff(agent_id="staff_0002", **attrs):
    base = {"team_id": "staff_t1_00", "team_role": "member", "responsiveness": 0.5,
            "service_time_mean_min": 2.0}
    base.update(attrs)
    return AgentProfile(agent_id=agent_id, role="staff", attributes=base)


def _state(agent_id="staff_0002", **kw):
    return AgentState(agent_id=agent_id, **kw)


def _obs(t, agent_id="staff_0002", messages=(), **waits):
    return Observation(agent_id=agent_id, sim_time_min=t, perceived_waits=waits,
                       messages=list(messages))


def test_moves_to_rotation_station_then_serves():
    p = _policy()
    out = p.decide(_staff(), _state(), _obs(0))
    assert out.action_type == ActionType.MOVE and out.payload["target"] == "checkin"
    out = p.decide(_staff(), _state(location="checkin", status="ATTENDING"), _obs(5))
    assert out.action_type == ActionType.ATTEND and out.payload["reason"] == "serving"


def test_rotation_follows_agenda_and_splits_parallel_stations():
    p = _policy()
    assert p.decide(_staff(), _state(location="checkin"), _obs(25)).payload["target"] == "keynote"
    targets = {p.decide(_staff(f"staff_{i:04d}"), _state(f"staff_{i:04d}"), _obs(50)).payload["target"]
               for i in range(1, 5)}
    assert targets == {"workshop_A", "workshop_B"}


def test_member_requests_help_once_when_overloaded():
    p = _policy()
    st = _state(location="checkin", status="ATTENDING")
    out = p.decide(_staff(), st, _obs(5, checkin=15))
    assert out.action_type == ActionType.ASK and out.payload["reason"] == "request_help"
    st2 = _state(location="checkin", status="ATTENDING", beliefs={"escalated_about": "checkin"})
    assert p.decide(_staff(), st2, _obs(6, checkin=15)).action_type == ActionType.ATTEND


def test_responsive_staff_escalate_sooner():
    p = _policy()
    st = _state(location="checkin", status="ATTENDING")
    eager = p.decide(_staff(responsiveness=0.9), st, _obs(5, checkin=7))
    calm = p.decide(_staff(responsiveness=0.1), st, _obs(5, checkin=7))
    assert eager.action_type == ActionType.ASK
    assert calm.action_type == ActionType.ATTEND


def test_only_lead_dispatches_support():
    p = _policy()
    sid = "staff_0001"  # 輪值到 workshop_A
    st = _state(sid, location="workshop_A", status="ATTENDING")
    obs = _obs(50, sid, workshop_A=1, workshop_B=20)
    lead = p.decide(_staff(sid, team_role="lead"), st, obs)
    assert lead.action_type == ActionType.ASK and lead.payload["trace"]["request"] == "dispatch"
    assert lead.payload["target"] == "workshop_B"
    member = p.decide(_staff(sid), st, obs)
    assert member.action_type == ActionType.ATTEND


def test_dispatch_message_overrides_rotation():
    p = _policy()
    out = p.decide(_staff(), _state(location="workshop_A"),
                   _obs(50, messages=["DISPATCH staff_t1_00 workshop_B"]))
    assert out.action_type == ActionType.MOVE and out.payload["target"] == "workshop_B"
    assert out.payload["reason"] == "dispatched"
    ignored = p.decide(_staff(), _state(location="workshop_A"),
                       _obs(50, messages=["DISPATCH staff_t9_00 workshop_B"]))
    assert ignored.payload["reason"] == "rotation"


def test_break_only_when_calm():
    p = _policy(break_after_min=25)
    st = _state(location="keynote", status="ATTENDING", beliefs={"on_duty_since_min": 0})
    assert p.decide(_staff(), st, _obs(30, keynote=0)).action_type == ActionType.REST
    assert p.decide(_staff(), st, _obs(30, keynote=5)).action_type == ActionType.ATTEND
    rested = _state(location="keynote", status="ATTENDING",
                    beliefs={"on_duty_since_min": 0, "rests_taken": 1})
    assert p.decide(_staff(), rested, _obs(30, keynote=0)).action_type == ActionType.ATTEND
    on_break = _state(location="keynote", status="RESTING", beliefs={"rest_until": 55})
    assert p.decide(_staff(), on_break, _obs(45)).action_type == ActionType.REST


def test_leaves_after_shift():
    out = _policy().decide(_staff(), _state(location="workshop_A", status="ATTENDING"), _obs(90))
    assert out.action_type == ActionType.LEAVE and out.payload["reason"] == "shift_over"


def test_deterministic_and_does_not_mutate_over_generated_staff():
    staff = PopulationGenerator().generate([AgentTemplate(role="staff", count=8)], 3)
    p = _policy()
    st = lambda pid: _state(pid, location="checkin", status="ATTENDING")
    runs = [[p.decide(s, st(s.agent_id), _obs(5, s.agent_id, checkin=12)).model_dump() for s in staff]
            for _ in range(2)]
    assert runs[0] == runs[1]
    s0 = st(staff[0].agent_id)
    before = s0.model_dump()
    p.decide(staff[0], s0, _obs(5, staff[0].agent_id, checkin=12))
    assert s0.model_dump() == before
