"""/agent-runs 的人物原型：generate_archetypes 由 Qwen 產生，archetypes 沿用先前的結果（app/runs.py）。"""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.runs as runs
from app.contracts.schemas import EventSimIR
from app.core import config
from app.llm.adapter import LLMError
from app.main import app
from app.simulation.examples import demo_model


class FakeQwen:
    model = "qwen-fake"

    def __init__(self):
        self.calls = []  # 和真的 adapter 一樣存呼叫紀錄（這裡只記角色）
        self.roles = []

    def generate_json(self, purpose, context, schema_name, schema=None):
        self.roles.append(context["role"])
        self.calls.append(SimpleNamespace(role=context["role"]))
        n = schema["properties"]["archetypes"]["minItems"]
        choices = context.get("choices") or []
        role = context["role"]
        return {"archetypes": [{"label": f"{role}類型{i}", "goals": [f"{role}目標{i}"],
                                **({"interests": [choices[i % len(choices)]]} if choices else {})}
                               for i in range(n)]}


class BrokenQwen(FakeQwen):
    def generate_json(self, *args, **kwargs):
        raise LLMError("LLM API 錯誤 503：cold start")


def _model() -> dict:
    return EventSimIR.model_validate({**demo_model().model_dump(), "agents": [
        {"role": "參與者", "count": 12}, {"role": "工作人員", "count": 3}]}).model_dump(mode="json")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "LLM_BASE_URL", "https://llm.test/v1")
    monkeypatch.setattr(config, "LLM_API_KEY", "k")
    with TestClient(app) as c:
        yield c


def _run(client, **params):
    r = client.post("/api/v1/agent-runs", json={"model": _model(), "seed": 5, **params})
    assert r.status_code == 202, r.text
    run = client.get(f"/api/v1/agent-runs/{r.json()['id']}").json()
    return run


def _labels(client, run_id):
    items = client.get(f"/api/v1/agent-runs/{run_id}/agents?limit=500").json()["items"]
    return {s["agent_id"]: s.get("profile") for s in items}


def test_generate_then_reuse_gives_the_same_profiles(client, monkeypatch):
    fake = FakeQwen()
    monkeypatch.setattr(runs, "agent_llm", lambda: fake)
    first = _run(client, generate_archetypes={"counts": {"participant": 3, "staff": 2}})
    assert first["status"] == "DONE", first["error"]
    info = first["result"]["archetypes"]
    assert info["generated"] is True and info["llm"]["model"] == "qwen-fake"
    assert sorted(fake.roles) == ["participant", "staff"]
    # MySQL 的 JSON 欄位會重排 key（params 存進資料庫再讀出），所以不比較呼叫順序
    assert sorted(c["role"] for c in info["llm"]["calls"]) == ["participant", "staff"]
    assert {r: len(v) for r, v in info["set"]["archetypes"].items()} == {"participant": 3, "staff": 2}
    profiles = _labels(client, first["id"])
    assert all(p and p["archetype"] and p["goals"] for p in profiles.values())

    monkeypatch.setattr(runs, "agent_llm", lambda: BrokenQwen())  # 沿用時不可以再呼叫 LLM
    again = _run(client, archetypes=info["set"])
    assert again["status"] == "DONE", again["error"]
    assert again["result"]["archetypes"]["generated"] is False
    assert again["result"]["archetypes"]["sha256"] == info["sha256"]
    assert _labels(client, again["id"]) == profiles


def test_without_archetypes_output_is_unchanged(client):
    run = _run(client)
    assert "archetypes" not in run["result"]
    assert all(p is None for p in _labels(client, run["id"]).values())


def test_llm_failure_marks_the_run_failed(client, monkeypatch):
    monkeypatch.setattr(runs, "agent_llm", lambda: BrokenQwen())
    run = _run(client, generate_archetypes={})
    assert run["status"] == "FAILED" and "cold start" in run["error"]


@pytest.mark.parametrize("params, message", [
    ({"generate_archetypes": {"counts": {"speaker": 2}}}, "不在模型裡"),
    ({"generate_archetypes": {"counts": {"participant": 0}}}, "1～20"),
    ({"generate_archetypes": {}, "archetypes": {"event": "x", "archetypes": {}}}, "只能擇一"),
])
def test_bad_archetype_params_are_rejected_at_creation(client, params, message):
    r = client.post("/api/v1/agent-runs", json={"model": _model(), **params})
    assert r.status_code == 422 and message in r.text


def test_generation_needs_modal_settings(client, monkeypatch):
    monkeypatch.setattr(config, "LLM_API_KEY", "")
    r = client.post("/api/v1/agent-runs", json={"model": _model(), "generate_archetypes": {}})
    assert r.status_code == 422 and "LLM_API_KEY" in r.text
