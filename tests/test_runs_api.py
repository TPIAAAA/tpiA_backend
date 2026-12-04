"""Agent 世界與情境研究的背景執行 API（app/api/runs.py）。

CELERY_ALWAYS_EAGER=1（tests/conftest.py）：task 在 POST 請求內就跑完。
"""
import pytest
from fastapi.testclient import TestClient

from app.core import config
from app.db import SessionLocal, SimulationRun
from app.main import app
from app.simulation.examples import demo_model
from app.workers.tasks import run_simulation

MODEL = demo_model().model_dump(mode="json")


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _post(client, path, **body):
    return client.post(path, json={"model": MODEL, **body})


# ---------------------------------------------------------------- Agent 世界


@pytest.fixture(scope="module")
def agent_run(client):
    r = _post(client, "/api/v1/agent-runs", seed=7, population="conference")
    assert r.status_code == 202, r.text
    return r.json()


def test_agent_run_completes_with_summary(client, agent_run):
    assert agent_run["kind"] == "agent_world"
    assert agent_run["status"] == "DONE"
    body = client.get(f"/api/v1/agent-runs/{agent_run['id']}").json()
    assert body["status"] == "DONE" and body["finished_at"] is not None
    result = body["result"]
    assert result["agent_count"] == sum(a["count"] for a in MODEL["agents"])
    assert result["event_count"] > 0
    assert "events" not in result and "states" not in result  # 大量資料走分頁端點
    assert result["activities"]["completed_activities"] == len(MODEL["activities"])
    assert body["params"]["population"] == "conference" and body["params"]["schedule"] == "engine"


def test_agent_run_is_reproducible(client, agent_run):
    again = _post(client, "/api/v1/agent-runs", seed=7, population="conference").json()
    first = client.get(f"/api/v1/agent-runs/{agent_run['id']}").json()["result"]
    assert again["result"] == first


def test_agent_run_events_are_paged_and_filterable(client, agent_run):
    url = f"/api/v1/agent-runs/{agent_run['id']}/events"
    total = agent_run["result"]["event_count"]
    first = client.get(url, params={"limit": 10}).json()
    assert first["total"] == total and len(first["items"]) == 10
    assert [e["sequence"] for e in first["items"]] == sorted(e["sequence"] for e in first["items"])
    second = client.get(url, params={"offset": 10, "limit": 10}).json()
    assert first["items"][-1]["sequence"] < second["items"][0]["sequence"]

    agent = first["items"][0]["agent_id"]
    mine = client.get(url, params={"agent_id": agent, "limit": 2000}).json()
    assert mine["total"] > 0 and all(e["agent_id"] == agent for e in mine["items"])


def test_agent_run_final_states_are_paged(client, agent_run):
    page = client.get(f"/api/v1/agent-runs/{agent_run['id']}/agents", params={"limit": 5}).json()
    assert page["total"] == agent_run["result"]["agent_count"]
    assert len(page["items"]) == 5 and {"agent_id", "status"} <= set(page["items"][0])


def test_agent_run_states_carry_role_behavior_and_group(client, agent_run):
    """每位 Agent 標上模型裡的角色、實際使用的行為與所屬小組，不必從 agent_id 前綴猜。"""
    items = client.get(f"/api/v1/agent-runs/{agent_run['id']}/agents", params={"limit": 2000}).json()["items"]
    roles = {a["role"] for a in MODEL["agents"]}
    assert {s["role"] for s in items} == roles
    counts = {r: sum(s["role"] == r for s in items) for r in roles}
    assert counts == {a["role"]: a["count"] for a in MODEL["agents"]}
    assert all(s["behavior"] and "profile" not in s for s in items)  # profile 只在用了人物原型時才有
    assert any(s["group_id"] for s in items if s["behavior"] == "participant")


def test_agent_run_schedule_agents_and_overrides(client):
    r = _post(client, "/api/v1/agent-runs", seed=1, population="campus_open_day", schedule="agents",
              population_overrides={"roles": {"participant": {"behavior_params": {}}}})
    assert r.status_code == 202, r.text
    assert r.json()["status"] == "DONE"
    assert "schedule=agents" in r.json()["result"]["note"]


@pytest.mark.parametrize("body,fragment", [
    ({"population": "no_such_preset"}, "沒有 preset"),
    ({"population": "/etc/passwd"}, "沒有 preset"),  # 不可讀伺服器上的檔案
    ({"seats": {"no_such_activity": 3}}, "未定義的活動"),
    ({"schedule": "realtime"}, "schedule"),
    ({"seed": -1}, "seed"),
    ({"unknown_field": 1}, "unknown_field"),
    ({"population_overrides": {"roles": {"staff": {"atributes": {}}}}}, "atributes"),
])
def test_agent_run_rejects_bad_params(client, body, fragment):
    r = _post(client, "/api/v1/agent-runs", **body)
    assert r.status_code == 422
    assert fragment in r.text


def test_agent_run_rejects_model_without_agents(client):
    r = client.post("/api/v1/agent-runs", json={"model": {**MODEL, "agents": []}})
    assert r.status_code == 422 and "沒有 agents" in r.json()["detail"]


def test_agent_run_rejects_too_many_agents(client, monkeypatch):
    monkeypatch.setattr(config, "MAX_AGENT_RUN_AGENTS", 10)
    r = _post(client, "/api/v1/agent-runs")
    assert r.status_code == 422 and "超過上限 10" in r.json()["detail"]


def test_details_require_done(client):
    r = _post(client, "/api/v1/agent-runs")
    with SessionLocal() as db:
        db.get(SimulationRun, r.json()["id"]).status = "RUNNING"
        db.commit()
    assert client.get(f"/api/v1/agent-runs/{r.json()['id']}/events").status_code == 409


# ---------------------------------------------------------------- 情境研究


def test_study_completes_with_report(client):
    r = _post(client, "/api/v1/studies", seed=3, replications=20, sigma=0.3)
    assert r.status_code == 202, r.text
    body = client.get(f"/api/v1/studies/{r.json()['id']}").json()
    assert body["status"] == "DONE" and body["kind"] == "study"
    report = body["result"]
    assert report["schema_version"] == "plan2sim.study.v1"
    assert report["replications"] == 20 and report["duration_noise"]["sigma"] == 0.3
    assert report["scenarios"][0]["name"] == "baseline"
    assert "model" not in report and "proposals" in report["optimization"]
    assert body["params"]["constraints"] is None


def test_study_accepts_constraints_and_goals(client):
    resource = MODEL["resources"][0]["id"]
    r = _post(client, "/api/v1/studies", replications=10,
              constraints={"max_added_capacity": {resource: 2}, "cost_per_unit": {resource: 100}, "budget": 100},
              goals={"minimize": "makespan_min"})
    assert r.status_code == 202, r.text
    report = r.json()["result"]
    assert report["optimization"]["goals"] == {"minimize": "makespan_min"}
    for p in report["optimization"]["proposals"]:
        assert p["estimated_cost"] <= 100


@pytest.mark.parametrize("body,fragment", [
    ({"replications": 1}, "replications"),
    ({"replications": 10**6}, "上限"),
    ({"sigma": -0.1}, "sigma"),
    ({"low": 1.5}, "low"),
    ({"constraints": {"max_added_capacity": {"no_such_room": 1}}}, "未定義的資源"),
    ({"constraints": {"max_added_capacity": [1]}}, "max_added_capacity"),
    ({"constraints": {"cost_per_unit": {"x": "free"}}}, "cost_per_unit"),
    ({"constraints": {"budget": 10}}, "cost_per_unit"),
    ({"goals": {"minimize": "happiness"}}, "minimize"),
    ({"goals": {"min_improvement": "a lot"}}, "min_improvement"),
])
def test_study_rejects_bad_params(client, body, fragment):
    r = _post(client, "/api/v1/studies", **body)
    assert r.status_code == 422, r.text
    assert fragment in r.text


# ---------------------------------------------------------------- 共用


def test_kinds_do_not_mix(client, agent_run):
    assert client.get(f"/api/v1/studies/{agent_run['id']}").status_code == 404
    assert client.get("/api/v1/agent-runs/no-such-id").status_code == 404


def test_task_failure_is_persisted(client):
    with SessionLocal() as db:
        run = SimulationRun(kind="agent_world", status="PENDING", seed=1,
                            model_json={**MODEL, "agents": []}, params_json={})
        db.add(run)
        db.commit()
        run_id = run.id
    run_simulation(run_id)
    body = client.get(f"/api/v1/agent-runs/{run_id}").json()
    assert body["status"] == "FAILED" and "沒有 agents" in body["error"]
    assert body["finished_at"] is not None and body["result"] is None


def test_task_skips_runs_that_are_not_pending(client, agent_run):
    with SessionLocal() as db:
        before = db.get(SimulationRun, agent_run["id"]).finished_at
    run_simulation(agent_run["id"])  # 重複投遞
    with SessionLocal() as db:
        assert db.get(SimulationRun, agent_run["id"]).finished_at == before


def test_queue_unavailable_marks_run_failed(client, monkeypatch):
    def broken(*a, **k):
        raise ConnectionError("broker down")

    monkeypatch.setattr(run_simulation, "delay", broken)
    r = _post(client, "/api/v1/studies", seed=123456, replications=2)
    assert r.status_code == 503
    with SessionLocal() as db:
        rows = db.query(SimulationRun).filter(SimulationRun.kind == "study", SimulationRun.seed == 123456).all()
    assert [(x.status, x.error) for x in rows] == [("FAILED", "Queue unavailable: ConnectionError")]


def test_openapi_lists_run_endpoints(client):
    paths = client.get("/openapi.json").json()["paths"]
    for p in ["/api/v1/agent-runs", "/api/v1/agent-runs/{run_id}", "/api/v1/agent-runs/{run_id}/events",
              "/api/v1/agent-runs/{run_id}/agents", "/api/v1/studies", "/api/v1/studies/{run_id}"]:
        assert p in paths
