"""整場模擬（sandbox）的整合測試：所有 agent 一起走完活動，檢查整體行為與不變量。"""
import pytest

from app.agents.population_config import PopulationConfig
from app.agents.sandbox import Sandbox, main
from app.agents.student_participant_policy import ParticipantPolicy
from app.contracts.schemas import ActionType, AgentProfile, AgentState, AgentTemplate, Observation
from app.simulation.examples import demo_model


def _model(**counts):
    m = demo_model()
    return m.model_copy(update={"agents": [AgentTemplate(role=r, count=n) for r, n in counts.items()]})


@pytest.fixture(scope="module")
def demo_result():
    return Sandbox(demo_model(), seed=1).run()


# ======================================================== 基本不變量
def test_demo_runs_to_completion_without_warnings(demo_result):
    r = demo_result
    assert r.warnings == []
    assert r.agents == {"participant": 200, "staff": 8}
    assert all(a.actual_end_min is not None for a in r.activities.values())
    assert r.participants["completed_required"] == 200
    assert sum(r.participants["leave_reasons"].values()) == 200


def test_sandbox_is_reproducible(demo_result):
    again = Sandbox(demo_model(), seed=1).run()
    assert again.model_dump() == demo_result.model_dump()
    other = Sandbox(demo_model(), seed=2).run()
    assert other.model_dump() != demo_result.model_dump()


def test_understaffed_checkin_cascades_delay(demo_result):
    """8 人服務 200 人：報到延長，依賴它的 keynote 跟著延後，policy 仍正常運作。"""
    acts = demo_result.activities
    assert acts["checkin"].actual_end_min > acts["checkin"].planned_end_min + 20
    assert acts["keynote"].start_delay_min >= 20
    assert acts["keynote"].actual_start_min >= acts["checkin"].actual_end_min


def test_more_staff_shortens_checkin(demo_result):
    staffed = Sandbox(_model(participant=200, staff=20), seed=1).run()
    assert staffed.warnings == []
    assert (staffed.activities["checkin"].mean_service_wait_min
            < demo_result.activities["checkin"].mean_service_wait_min)
    assert (staffed.participants["leave_reasons"].get("impatient_leave", 0)
            < demo_result.participants["leave_reasons"].get("impatient_leave", 0))


# ======================================================== 延遲、座位、講者
def test_explicit_delay_is_respected_by_everyone():
    r = Sandbox(_model(participant=120, staff=20), seed=3, delays={"keynote": 25}).run()
    assert r.warnings == []
    assert r.activities["keynote"].start_delay_min >= 25
    assert r.activities["keynote"].attendance > 0
    assert set(r.staff["leave_reasons"]) == {"shift_over"}


def test_seats_limit_attendance_and_create_overflow():
    seats = {"workshop_A": 30, "workshop_B": 30}
    r = Sandbox(_model(participant=200, staff=20), seed=4, seats=seats).run()
    assert r.warnings == []
    for ws in seats:
        assert r.activities[ws].attendance <= 30
        assert all(snap["attending"].get(ws, 0) <= 30 for snap in r.timeline)
    assert max(r.activities[ws].max_overflow for ws in seats) > 0


def test_speakers_take_stage_and_overrun_extends_session():
    cfg = PopulationConfig.preset("conference").with_overrides(
        {"roles": {"speaker": {"behavior_params": {"activities": ["keynote", "workshop_A", "workshop_B"]}}}})
    r = Sandbox(_model(participant=100, staff=20, speaker=3), config=cfg, seed=2).run()
    assert r.warnings == []
    assert r.action_counts.get("scheduled/ATTEND/on_stage", 0) > 0
    assert r.action_counts.get("scheduled/LEAVE/schedule_done") == 3
    keynote = r.activities["keynote"]
    assert keynote.speaker_overrun_min > 0
    # 每 1 分鐘一個 tick，所以實際結束會落在預計結束後的第一個 tick
    length = keynote.actual_end_min - keynote.actual_start_min
    assert 30 + keynote.speaker_overrun_min <= length < 30 + keynote.speaker_overrun_min + 1


# ======================================================== 遲到與補報到
def _late_crowd():
    return PopulationConfig.preset("conference").with_overrides({"roles": {"participant": {"attributes": {
        "arrival_offset_min": {"mean": 40.0, "sd": 3.0}}}}})


def test_late_arrivals_request_and_get_late_checkin():
    r = Sandbox(_model(participant=40, staff=10), config=_late_crowd(), seed=5).run()
    assert r.warnings == []
    assert r.participants["asks"].get("late_required", 0) > 0
    assert r.participants["completed_required"] == 40
    assert "required_closed" not in r.participants["leave_reasons"]


def test_late_arrivals_leave_when_late_checkin_refused():
    r = Sandbox(_model(participant=40, staff=10), config=_late_crowd(), seed=5,
                grant_late_required=False).run()
    assert r.participants["leave_reasons"].get("required_closed", 0) > 0
    assert r.activities["keynote"].attendance < 40


# ======================================================== 其他
def test_mixed_population_reports_by_segment():
    r = Sandbox(_model(participant=200, staff=20), config="campus_open_day", seed=2).run()
    assert r.warnings == []
    assert set(r.participants["by_segment"]) == {"student", "accompanying_children", "mobility_assistance"}


def test_invalid_scenario_arguments_rejected():
    with pytest.raises(ValueError):
        Sandbox(demo_model(), seats={"nowhere": 10})
    with pytest.raises(ValueError):
        Sandbox(demo_model(), lead_in_min=-1)


@pytest.mark.parametrize("dt", [0, -1, float("nan"), float("inf")])
def test_invalid_dt_rejected(dt):
    with pytest.raises(ValueError, match="dt"):
        Sandbox(demo_model(), dt=dt)


@pytest.mark.parametrize("max_minutes", [float("nan"), float("inf")])
def test_non_finite_max_minutes_rejected(max_minutes):
    with pytest.raises(ValueError, match="max_minutes"):
        Sandbox(demo_model(), max_minutes=max_minutes)


def test_rerun_on_same_sandbox_starts_fresh():
    """第二次 run() 不可沿用前一次的 phase、queue、attendance、等候統計等。"""
    sb = Sandbox(_model(participant=120, staff=8), seed=1, seats={"workshop_A": 20}, delays={"keynote": 10})
    first = sb.run().model_dump()
    assert sb.run().model_dump() == first


def test_rerun_after_interrupted_run_starts_fresh():
    """前一次在時間上限中斷、隊伍裡還有人時，下一次也要從頭開始。"""
    sb = Sandbox(demo_model(), seed=1, max_minutes=60)
    first = sb.run()
    assert any(a.queue for a in sb.acts.values())
    assert sb.run().model_dump() == first.model_dump()


def test_empty_profiles_is_not_treated_as_missing():
    r = Sandbox(demo_model(), seed=1).run(profiles=[])
    assert r.agents == {} and r.participants["total"] == 0
    assert all(a.attendance == 0 for a in r.activities.values())


def test_cli_prints_summary(capsys):
    main(["--seed", "1"])
    out = capsys.readouterr().out
    assert "checkin" in out and "警告：無" in out


# ======================================================== sandbox 發現的 policy 修正
def _participant():
    return AgentProfile(agent_id="participant_0001", role="participant", attributes={
        "patience_min": 3.0, "participation_willingness": 0.0, "info_seeking": 0.0})


def test_waiting_before_planned_start_does_not_use_patience():
    """keynote 預定 15 分開始：0 分就排隊，到 16 分只算等了 1 分鐘。"""
    st = AgentState(agent_id="participant_0001", location="keynote", status="QUEUING",
                    active_goal="keynote", beliefs={"completed": ["checkin"], "queue_since_min": 0.0})
    out = ParticipantPolicy.from_model(demo_model(), impatient_leave_scale=0.0).decide(
        _participant(), st, Observation(agent_id="participant_0001", sim_time_min=16))
    assert out.payload["reason"] == "queuing" and out.payload["trace"]["waited_min"] == 1.0


def test_earlier_impatient_question_does_not_block_late_request():
    """排報到時不耐煩問過（asked_about），報到結束後仍要先請求補辦，不是直接離開。"""
    beliefs = {"asked_about": "checkin", "started_activities": ["checkin"],
               "finished_activities": ["checkin"]}
    st = AgentState(agent_id="participant_0001", location="checkin", status="IDLE", beliefs=beliefs)
    out = ParticipantPolicy.from_model(demo_model()).decide(
        _participant(), st, Observation(agent_id="participant_0001", sim_time_min=30))
    assert out.action_type == ActionType.ASK and out.payload["trace"]["request"] == "late_required"
