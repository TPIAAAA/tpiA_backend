"""資料庫整合測試：在目前設定的 DATABASE_URL 上執行。

本機與 unit CI 是 SQLite；CI 的 mysql-integration job 是 MySQL 8.4，
用來確認中文／emoji（utf8mb4）、Experiment 狀態流程在 MySQL 上真的寫得進去、讀得回來。
"""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.db import Experiment, Project, SessionLocal, engine, init_db
from app.main import app
from app.simulation.examples import demo_model
from app.workers.tasks import run_experiment

# 4 位元組字元（emoji、罕用字）在 MySQL 的 utf8（utf8mb3）會失敗，只有 utf8mb4 存得下
UNICODE_NAME = "迎新營🎉 第二天：𠮷野家集合"


@pytest.fixture(scope="module", autouse=True)
def _schema():
    init_db()


def _fresh_experiment(exp_id: str) -> Experiment:
    with SessionLocal() as db:  # 新的 session，確認是從資料庫讀，不是 identity map
        exp = db.get(Experiment, exp_id)
        assert exp is not None
        return exp


def test_mysql_tables_use_utf8mb4():
    if engine.dialect.name != "mysql":
        pytest.skip("只檢查 MySQL 的資料表字元集")
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT TABLE_NAME, TABLE_COLLATION FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN ('projects', 'experiments')"
        )).all()
    assert {name for name, _ in rows} == {"projects", "experiments"}
    for name, collation in rows:
        assert collation.startswith("utf8mb4"), f"{name} 的 collation 是 {collation}"


def test_unicode_text_and_json_roundtrip():
    project_id, exp_id = str(uuid4()), str(uuid4())
    model = {"name": UNICODE_NAME, "notes": ["報到 📋", "闖關 🏃"]}
    result = {"summary": "延誤 3 分鐘 ⏱", "venues": {"中廊": 2}}
    with SessionLocal() as db:
        db.add(Project(id=project_id, name=UNICODE_NAME))
        db.add(Experiment(id=exp_id, seed=1, status="DONE", model_json=model,
                          result_json=result, error=f"警告：{UNICODE_NAME}"))
        db.commit()

    with engine.connect() as conn:  # 繞過 ORM，直接讀欄位值
        name = conn.execute(text("SELECT name FROM projects WHERE id = :id"), {"id": project_id}).scalar()
    assert name == UNICODE_NAME

    exp = _fresh_experiment(exp_id)
    assert exp.model_json == model
    assert exp.result_json == result
    assert exp.error == f"警告：{UNICODE_NAME}"


def test_project_api_roundtrip_with_unicode_name():
    with TestClient(app) as client:
        created = client.post("/api/v1/projects", json={"name": UNICODE_NAME})
        assert created.status_code == 201
        listed = client.get("/api/v1/projects").json()
    assert {"id": created.json()["id"], "name": UNICODE_NAME} in listed


def test_experiment_api_runs_to_done_and_persists_result():
    with TestClient(app) as client:
        created = client.post("/api/v1/experiments",
                              json={"model": demo_model().model_dump(mode="json"), "seed": 7})
        assert created.status_code == 202
        exp_id = created.json()["id"]
        # CELERY_ALWAYS_EAGER：task 已在請求內跑完
        fetched = client.get(f"/api/v1/experiments/{exp_id}").json()
    assert fetched["status"] == "DONE"
    assert fetched["error"] is None
    assert fetched["result"]["completed_activities"] == 4

    exp = _fresh_experiment(exp_id)
    assert exp.status == "DONE"
    assert exp.seed == 7
    assert exp.result_json == fetched["result"]


def test_experiment_task_failure_is_persisted():
    exp_id = str(uuid4())
    with SessionLocal() as db:
        db.add(Experiment(id=exp_id, seed=1, status="PENDING", model_json={"activities": "不是清單"}))
        db.commit()

    run_experiment(exp_id)

    exp = _fresh_experiment(exp_id)
    assert exp.status == "FAILED"
    assert exp.result_json is None
    assert exp.error.startswith("ValidationError")


def test_queue_unavailable_marks_experiment_failed(monkeypatch):
    def broken_delay(*args, **kwargs):
        raise ConnectionError("broker down")

    monkeypatch.setattr(run_experiment, "delay", broken_delay)
    seed = 900_000 + uuid4().int % 100_000  # 用來在資料庫中找到這一筆
    with TestClient(app) as client:
        response = client.post("/api/v1/experiments",
                               json={"model": demo_model().model_dump(mode="json"), "seed": seed})
    assert response.status_code == 503

    with SessionLocal() as db:
        rows = db.query(Experiment).filter(Experiment.seed == seed).all()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].error == "Queue unavailable: ConnectionError"


# seed 欄位是 32 位元 INTEGER：上限值要能真的寫進資料庫（MySQL 上才測得出來），超出範圍要在 API 回 422
SEED_ENDPOINTS = ["/api/v1/experiments", "/api/v1/agent-runs", "/api/v1/studies"]


@pytest.mark.parametrize("path", SEED_ENDPOINTS)
def test_max_seed_is_stored(path):
    from app.contracts.schemas import MAX_SEED

    extra = {"replications": 2} if path.endswith("studies") else {}
    with TestClient(app) as client:
        r = client.post(path, json={"model": demo_model().model_dump(mode="json"), "seed": MAX_SEED, **extra})
        assert r.status_code == 202, r.text
        assert r.json()["status"] == "DONE"
        assert client.get(f"{path}/{r.json()['id']}").json()["seed"] == MAX_SEED


@pytest.mark.parametrize("path", SEED_ENDPOINTS)
@pytest.mark.parametrize("seed", [-1, 2**31, 2**63])
def test_out_of_range_seed_is_rejected(path, seed):
    with TestClient(app) as client:
        r = client.post(path, json={"model": demo_model().model_dump(mode="json"), "seed": seed})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "seed"]
