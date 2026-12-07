"""Agent 世界與情境研究的背景執行：參數格式、提早驗證、執行與結果序列化。

API（app/api/runs.py）用 ``prepare_*`` 在建立時檢查參數（錯誤回 422）；
Celery task（app/workers/tasks.py）用 ``execute_*`` 執行並回傳要存進資料庫的 (summary, detail)。
兩者都從這裡建立物件，確保驗證過的參數就是實際執行的參數。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from app.agents.archetypes import DEFAULT_COUNTS, ArchetypeSet, assign_goals, generate_archetypes, interest_choices
from app.agents.population_config import PRESETS, PopulationConfig
from app.agents.runtime import AgentRuntime
from app.contracts.schemas import EventSimIR
from app.core import config
from app.experiments.monte_carlo import DurationNoise
from app.experiments.study import run_study
from app.llm.adapter import agent_llm
from app.optimization.optimizer import ResourceOptimizer
from app.simulation.agent_world import AGENTS, ENGINE, AgentWorld, AgentWorldResult

AGENT_WORLD, STUDY = "agent_world", "study"


# ====================================================================== Agent 世界
MAX_ARCHETYPES_PER_ROLE = 20


class ArchetypeRequest(BaseModel):
    """用 Modal 上的 Qwen 產生人物原型（label、goals、interests），再依 seed 分配給 Agent。"""
    model_config = ConfigDict(extra="forbid")

    event: str | None = Field(None, max_length=2000,
                              description="活動描述（給 LLM 參考）；省略時用模型名稱與活動列表")
    counts: dict[str, int] | None = Field(
        None, description="{角色: 原型數}，角色用人口設定的 key（participant、staff…）；省略時每個角色用預設數量")
    choices: list[str] | None = Field(
        None, description="參與者 interests 可選的活動 id 或主題；省略時用有平行選項的活動，[] 代表不選")


class AgentRunParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    population: str = Field("conference", description=f"人口設定 preset：{', '.join(PRESETS)}")
    population_overrides: dict[str, Any] | None = Field(
        None, description="深層合併到 preset 的部分設定（PopulationConfig.with_overrides）")
    schedule: Literal["engine", "agents"] = Field(
        ENGINE, description="engine：活動時間由 WorldEngine 決定；agents：排隊與講者超時會延後活動")
    seats: dict[str, int] = Field(default_factory=dict, description="{活動 id: 座位數}")
    service_activities: list[str] | None = Field(
        None, description="當作服務台的活動 id；省略時有工作人員就用第一個時段")
    grant_late_required: bool = True
    generate_archetypes: ArchetypeRequest | None = Field(
        None, description="用 Qwen 產生人物原型（背景執行，Modal 冷啟動可能要數分鐘）；結果的 archetypes 可傳回重用")
    archetypes: ArchetypeSet | None = Field(
        None, description="沿用先前產生的人物原型，不呼叫 LLM（同一組原型 + 同一個 seed → 同樣的分配）")

    @model_validator(mode="after")
    def _one_archetype_source(self):
        if self.generate_archetypes is not None and self.archetypes is not None:
            raise ValueError("generate_archetypes 與 archetypes 只能擇一")
        return self

    @field_validator("population")
    @classmethod
    def _known_preset(cls, v: str) -> str:
        # 只接受 preset 名稱；PopulationConfig.load() 也接受檔案路徑，不能讓 API 讀伺服器上的檔案
        if v not in PRESETS:
            raise ValueError(f"沒有 preset {v!r}，可用：{sorted(PRESETS)}")
        return v


def prepare_agent_world(model: EventSimIR, seed: int, params: AgentRunParams) -> AgentWorld:
    """建立 AgentWorld；人數、人口設定、seats 等有問題時丟出 ValueError。"""
    total = sum(a.count for a in model.agents)
    if total == 0:
        raise ValueError("模型沒有 agents（角色與人數），無法模擬 Agent")
    if total > config.MAX_AGENT_RUN_AGENTS:
        raise ValueError(f"Agent 共 {total} 人，超過上限 {config.MAX_AGENT_RUN_AGENTS}（MAX_AGENT_RUN_AGENTS）")
    population = PopulationConfig.preset(params.population)
    if params.population_overrides:
        population = population.with_overrides(params.population_overrides)
    runtime = AgentRuntime(model, config=population, seed=seed)
    if params.generate_archetypes is not None:
        _archetype_request(model, population, params.generate_archetypes)
    return AgentWorld(model, runtime, schedule=params.schedule, seats=params.seats,
                      service_activities=params.service_activities,
                      grant_late_required=params.grant_late_required)


_AGENT_RESULT = TypeAdapter(AgentWorldResult)


def _archetype_request(model: EventSimIR, population: PopulationConfig,
                       req: ArchetypeRequest) -> tuple[str, dict[str, int], list[str]]:
    """回傳 (event, counts, choices)；設定有問題時丟出 ValueError（建立時就回 422，不必等 worker）。"""
    if not (config.LLM_BASE_URL and config.LLM_API_KEY):
        raise ValueError("未設定 LLM_BASE_URL／LLM_API_KEY，無法用 Qwen 產生人物原型")
    present = list(dict.fromkeys(k for k in (population.resolve_role(a.role) for a in model.agents) if k))
    counts = req.counts if req.counts is not None else {k: DEFAULT_COUNTS.get(k, 3) for k in present}
    unknown = sorted(set(counts) - set(present))
    if unknown:
        raise ValueError(f"generate_archetypes.counts 的角色不在模型裡：{unknown}；可用：{present}")
    if not counts or any(not 1 <= n <= MAX_ARCHETYPES_PER_ROLE for n in counts.values()):
        raise ValueError(f"generate_archetypes.counts 每個角色要 1～{MAX_ARCHETYPES_PER_ROLE} 種原型")
    event = req.event or f"{model.name}。流程：" + "、".join(a.id for a in model.activities)
    choices = interest_choices(model) if req.choices is None else list(req.choices)
    return event, counts, choices


def execute_agent_world(model: EventSimIR, seed: int, params: AgentRunParams) -> tuple[dict, dict]:
    world = prepare_agent_world(model, seed, params)
    population = world.runtime.config
    archetypes, llm_info = params.archetypes, None
    if params.generate_archetypes is not None:
        event, counts, choices = _archetype_request(model, population, params.generate_archetypes)
        llm = agent_llm()
        archetypes = generate_archetypes(llm, event, counts, choices)
        llm_info = {"model": llm.model, "calls": [c.__dict__ for c in llm.calls]}
    # 和 world.run(None, seed) 內部產生的人口相同，只是先拿出來，才能在結果標上每位 Agent 的角色
    profiles = world.runtime.generate_population(seed)
    if archetypes is not None:
        profiles = assign_goals(profiles, archetypes, seed, population)
    result = world.run(profiles, seed=seed)

    data = _AGENT_RESULT.dump_python(result, mode="json")
    events = data.pop("events")
    by_id = data.pop("states")
    states = [by_id[k] for k in sorted(by_id)]
    summary = {"schema_version": "plan2sim.agent_world.v1", "agent_count": len(states),
               "event_count": len(events), **data}
    by_agent = {p.agent_id: p for p in profiles}
    runtime = world.runtime
    for state in states:
        p = by_agent[state["agent_id"]]
        state["role"] = p.role                                    # 模型 agents 的角色名稱（例如「隊輔」）
        state["behavior"] = runtime.behaviors[runtime.role_of(p)]  # 實際使用的行為（participant、staff…）
        state["group_id"] = p.attributes.get("group_id") or p.attributes.get("team_id")
        if archetypes is not None:
            state["profile"] = {"role": p.role, "goals": list(p.goals),
                                "archetype": p.attributes.get("archetype", {}).get("label")}
    if archetypes is not None:
        summary["archetypes"] = {"generated": llm_info is not None, "sha256": archetypes.digest,
                                 "set": archetypes.model_dump(mode="json"), "llm": llm_info}
    return json_safe(summary), json_safe({"events": events, "states": states})


# ====================================================================== 情境研究
class StudyParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    replications: int = Field(200, ge=2, description="每個情境的 Monte Carlo 次數（上限見 MAX_STUDY_REPLICATIONS）")
    sigma: float = Field(0.2, ge=0, description="時長倍率 lognormal 的 sigma（未校準）")
    low: float = Field(0.5, gt=0, le=1, description="時長倍率下限")
    high: float = Field(2.0, ge=1, description="時長倍率上限")
    constraints: dict[str, Any] | None = Field(
        None, description="最佳化限制：max_added_capacity、cost_per_unit、budget；省略時每個資源最多 +1")
    goals: dict[str, Any] | None = Field(
        None, description="最佳化目標：minimize（KPI 名稱）、min_improvement；省略時最小化 total_delay_min")

    @field_validator("replications")
    @classmethod
    def _cap(cls, v: int) -> int:
        if v > config.MAX_STUDY_REPLICATIONS:
            raise ValueError(f"replications 上限為 {config.MAX_STUDY_REPLICATIONS}（MAX_STUDY_REPLICATIONS）")
        return v


@dataclass(frozen=True)
class _StudyInputs:
    noise: DurationNoise
    constraints: dict | None
    goals: dict | None


def prepare_study(model: EventSimIR, seed: int, params: StudyParams) -> _StudyInputs:
    """檢查時長分布、constraints 與 goals；有問題時丟出 ValueError。"""
    noise = DurationNoise(sigma=params.sigma, low=params.low, high=params.high)
    ResourceOptimizer(model, seed).validate(params.constraints or {}, params.goals or {})
    return _StudyInputs(noise, params.constraints, params.goals)


def execute_study(model: EventSimIR, seed: int, params: StudyParams) -> tuple[dict, None]:
    inputs = prepare_study(model, seed, params)
    report = run_study(model, seed, params.replications, inputs.noise, inputs.constraints, inputs.goals)
    report.pop("model")  # 已存在 model_json
    return json_safe(report), None


# ====================================================================== 共用
def json_safe(value: Any) -> Any:
    """把 NaN／Infinity 換成 None：MySQL 的 JSON 欄位不接受非有限數值。"""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value
