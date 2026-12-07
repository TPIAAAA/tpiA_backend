"""回歸測試：空字串時間、欄位過長、未預期錯誤的回應、講者分配、逾時的執行紀錄。"""
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.agents.scheduled_policy import ScheduledRolePolicy
from app.api import runs as runs_api
from app.db import SimulationRun, SessionLocal, get_db
from app.knowledge import generator
from app.main import app
from app.simulation.examples import demo_model


def test_clock_blank_text_is_none():
    assert generator._clock("") is None
    assert generator._clock("   ") is None
    assert generator._clock("下午 2:30") == "14:30"


def test_overlong_llm_fields_are_truncated_not_rejected():
    row = generator._Row.model_validate(
        {"ref": 1, "activity": "長" * 60, "venues": ["A"] * 15, "responsible": "人" * 50})
    assert len(row.activity) == 40 and len(row.venues) == 10 and len(row.responsible) == 40
    # 給模型的 schema 仍有上限
    assert generator._Row.model_json_schema()["properties"]["activity"]["maxLength"] == 40


def test_unexpected_error_returns_json_with_cors():
    def broken():
        raise RuntimeError("boom")
        yield  # pragma: no cover

    app.dependency_overrides[get_db] = broken
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.get("/api/v1/projects", headers={"Origin": "http://localhost:3000"})
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert resp.status_code == 500
    assert "RuntimeError" in resp.json()["detail"]
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_speakers_skip_service_activities_by_default():
    activities = demo_model().activities
    policy = ScheduledRolePolicy(activities)
    first = policy.pool[0]
    trimmed = policy.without({first})
    assert first not in trimmed.pool and len(trimmed.pool) == len(policy.pool) - 1
    assert first in policy.pool  # 不修改原本的 policy
    # 明確指定的活動不受影響
    explicit = ScheduledRolePolicy(activities, assigned=[first])
    assert explicit.without({first}) is explicit


def test_stale_running_run_is_reported_failed():
    with TestClient(app) as client, SessionLocal() as db:
        run = SimulationRun(kind="agent_world", status="RUNNING", seed=1, model_json={}, params_json={},
                            created_at=datetime.now(timezone.utc) - runs_api.STALE_AFTER - timedelta(minutes=1))
        db.add(run)
        db.commit()
        body = client.get(f"/api/v1/agent-runs/{run.id}").json()
    assert body["status"] == "FAILED"
    assert body["created_at"].endswith(("+00:00", "Z"))
