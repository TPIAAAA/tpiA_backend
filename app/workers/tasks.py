from datetime import datetime, timezone

from app.workers.celery_app import celery_app
from app.db import SessionLocal, Experiment, SimulationRun
from app.contracts.schemas import EventSimIR
from app.simulation.engine import WorldEngine
from app.runs import AGENT_WORLD, STUDY, AgentRunParams, StudyParams, execute_agent_world, execute_study


@celery_app.task(name="run_experiment")
def run_experiment(experiment_id: str) -> None:
    with SessionLocal() as db:
        exp = db.get(Experiment, experiment_id)
        if exp is None:
            return
        exp.status = "RUNNING"
        db.commit()
        try:
            model = EventSimIR.model_validate(exp.model_json)
            result = WorldEngine().run(model, seed=exp.seed)
            exp.result_json = result.model_dump(mode="json")
            exp.status = "DONE"
        except Exception as exc:
            exp.status = "FAILED"
            exp.error = f"{type(exc).__name__}: {exc}"
        db.commit()


_EXECUTORS = {
    AGENT_WORLD: (AgentRunParams, execute_agent_world),
    STUDY: (StudyParams, execute_study),
}


@celery_app.task(name="run_simulation")
def run_simulation(run_id: str) -> None:
    """執行 simulation_runs 中的一筆 Agent 世界或情境研究。"""
    with SessionLocal() as db:
        run = db.get(SimulationRun, run_id)
        if run is None or run.status != "PENDING":
            return  # 已刪除，或重複投遞（已在執行或已完成）
        run.status = "RUNNING"
        db.commit()
        try:
            params_type, execute = _EXECUTORS[run.kind]
            model = EventSimIR.model_validate(run.model_json)
            summary, detail = execute(model, run.seed, params_type.model_validate(run.params_json))
            run.summary_json, run.detail_json, run.status = summary, detail, "DONE"
            run.finished_at = datetime.now(timezone.utc)
            db.commit()  # 在 try 內：寫入大結果失敗（例如超過 MySQL 封包上限）也會標 FAILED
        except Exception as exc:
            db.rollback()
            run = db.get(SimulationRun, run_id)
            run.status = "FAILED"
            run.error = f"{type(exc).__name__}: {exc}"[:2000]
            run.finished_at = datetime.now(timezone.utc)
            db.commit()
