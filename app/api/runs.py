"""Agent 世界與情境研究的背景執行 API（比照 /experiments：建立回 202，Celery 執行，結果存資料庫）。

- POST /api/v1/agent-runs                     建立 Agent 世界執行
- GET  /api/v1/agent-runs/{id}                狀態與摘要（不含逐筆事件）
- GET  /api/v1/agent-runs/{id}/events         逐筆事件，分頁，可依 agent_id 篩選
- GET  /api/v1/agent-runs/{id}/agents         每位 Agent 的最終狀態，分頁
- POST /api/v1/studies                        建立情境研究（情境、Monte Carlo、風險、最佳化）
- GET  /api/v1/studies/{id}                   狀態與研究報告

參數在建立時就檢查（錯誤回 422），不會等到背景執行才失敗。
沒有授權；規模上限見 MAX_AGENT_RUN_AGENTS、MAX_STUDY_REPLICATIONS。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.contracts.schemas import MAX_SEED, EventSimIR
from app.core.config import TASK_TIME_LIMIT
from app.db import SimulationRun, get_db
from app.runs import (AGENT_WORLD, STUDY, AgentRunParams, StudyParams, prepare_agent_world,
                      prepare_study)
from app.workers.tasks import run_simulation

router = APIRouter(prefix="/api/v1", tags=["simulation runs"])

MAX_PAGE = 2000


class _RunInput(BaseModel):
    model: EventSimIR
    seed: int = Field(42, ge=0, le=MAX_SEED)


class AgentRunCreate(_RunInput, AgentRunParams):
    pass


class StudyCreate(_RunInput, StudyParams):
    pass


class RunInfo(BaseModel):
    id: str
    kind: str
    status: str = Field(description="PENDING／RUNNING／DONE／FAILED")
    seed: int
    params: dict[str, Any]
    created_at: datetime
    finished_at: datetime | None = None
    error: str | None = None
    result: dict[str, Any] | None = Field(None, description="DONE 時的結果摘要；Agent 事件另以分頁端點讀取")


class Page(BaseModel):
    total: int
    offset: int
    limit: int
    items: list[dict[str, Any]]


# RUNNING 超過這段時間就視為 worker 已被終止（硬上限之後任務沒機會自己寫 FAILED）
STALE_AFTER = timedelta(seconds=TASK_TIME_LIMIT + 300)


def _utc(value: datetime | None) -> datetime | None:
    """MySQL DATETIME 不存時區；存入的都是 UTC，讀回時補上，前端才不會當成本地時間。"""
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _info(run: SimulationRun) -> RunInfo:
    return RunInfo(id=run.id, kind=run.kind, status=run.status, seed=run.seed, params=run.params_json,
                   created_at=_utc(run.created_at), finished_at=_utc(run.finished_at), error=run.error,
                   result=run.summary_json)


def _create(db: Session, kind: str, req: _RunInput, params: BaseModel,
            prepare: Callable[[EventSimIR, int, Any], Any]) -> RunInfo:
    try:
        prepare(req.model, req.seed, params)
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    run = SimulationRun(kind=kind, status="PENDING", seed=req.seed,
                        model_json=req.model.model_dump(mode="json"), params_json=params.model_dump(mode="json"))
    db.add(run)
    db.commit()
    try:
        run_simulation.delay(run.id)
    except Exception as exc:
        run.status = "FAILED"
        run.error = f"Queue unavailable: {type(exc).__name__}"
        db.commit()
        raise HTTPException(503, detail="任務佇列不可用") from exc
    db.refresh(run)
    return _info(run)


def _get(db: Session, run_id: str, kind: str) -> SimulationRun:
    run = db.get(SimulationRun, run_id)
    if run is None or run.kind != kind:
        raise HTTPException(404, detail="找不到這筆執行")
    now = datetime.now(timezone.utc)
    if run.status == "RUNNING" and now - _utc(run.created_at) > STALE_AFTER:
        run.status = "FAILED"
        run.error = "執行逾時，worker 已停止"
        run.finished_at = now
        db.commit()
    return run


def _page(items: list[dict], offset: int, limit: int) -> Page:
    return Page(total=len(items), offset=offset, limit=limit, items=items[offset:offset + limit])


def _detail(db: Session, run_id: str) -> dict:
    run = _get(db, run_id, AGENT_WORLD)
    if run.status != "DONE" or run.detail_json is None:
        raise HTTPException(409, detail=f"執行狀態為 {run.status}，完成（DONE）後才有明細")
    return run.detail_json


# ====================================================================== Agent 世界
@router.post("/agent-runs", response_model=RunInfo, status_code=202, summary="建立 Agent 世界執行",
             responses={422: {"description": "參數錯誤，例如模型沒有 agents、人數超過上限、未定義的活動"},
                        503: {"description": "任務佇列不可用"}})
def create_agent_run(req: AgentRunCreate, db: Session = Depends(get_db)):
    params = AgentRunParams.model_validate(req.model_dump(exclude={"model", "seed"}))
    return _create(db, AGENT_WORLD, req, params, prepare_agent_world)


@router.get("/agent-runs/{run_id}", response_model=RunInfo, summary="Agent 世界的狀態與摘要")
def get_agent_run(run_id: str, db: Session = Depends(get_db)):
    return _info(_get(db, run_id, AGENT_WORLD))


@router.get("/agent-runs/{run_id}/events", response_model=Page, summary="Agent 世界的逐筆事件（分頁）",
            responses={409: {"description": "尚未完成"}})
def get_agent_run_events(run_id: str, offset: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=MAX_PAGE),
                         agent_id: str | None = Query(None, description="只列出這位 Agent 的事件"),
                         db: Session = Depends(get_db)):
    events = _detail(db, run_id)["events"]
    if agent_id is not None:
        events = [e for e in events if e["agent_id"] == agent_id]
    return _page(events, offset, limit)


@router.get("/agent-runs/{run_id}/agents", response_model=Page, summary="每位 Agent 的最終狀態（分頁）",
            responses={409: {"description": "尚未完成"}})
def get_agent_run_agents(run_id: str, offset: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=MAX_PAGE),
                         db: Session = Depends(get_db)):
    return _page(_detail(db, run_id)["states"], offset, limit)


# ====================================================================== 情境研究
@router.post("/studies", response_model=RunInfo, status_code=202,
             summary="建立情境研究（情境、Monte Carlo、風險、最佳化）",
             responses={422: {"description": "參數錯誤，例如 replications 超過上限、constraints 有未定義的資源"},
                        503: {"description": "任務佇列不可用"}})
def create_study(req: StudyCreate, db: Session = Depends(get_db)):
    params = StudyParams.model_validate(req.model_dump(exclude={"model", "seed"}))
    return _create(db, STUDY, req, params, prepare_study)


@router.get("/studies/{run_id}", response_model=RunInfo, summary="情境研究的狀態與報告")
def get_study(run_id: str, db: Session = Depends(get_db)):
    return _info(_get(db, run_id, STUDY))
