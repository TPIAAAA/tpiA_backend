"""AgentRuntime：依角色把 decide() 分派給對應的 policy，是引擎呼叫 Agent 的單一入口。

    runtime = AgentRuntime(model, config="conference", seed=42)
    profiles = runtime.generate_population(seed=42)
    action = runtime.decide(profile, state, observation)

每種角色用哪種行為、帶什麼參數，寫在人口設定的 roles.<角色>.behavior / behavior_params
（見 app/agents/population_config.py）。新增角色只要改設定：

    cfg = PopulationConfig.preset("conference").with_overrides({
        "roles": {"usher": {"attributes": {...}, "grouping": "teams",
                            "behavior": "staff", "behavior_params": {"stations": ["main_hall"]}}},
        "role_aliases": {"引導員": "usher"},
    })

內建行為
--------
participant  ParticipantPolicy     參數：activity_topics, required_activities, group_assignments
staff        StaffPolicy           參數：shift_end_min, overload_wait_min, break_after_min, stations
scheduled    ScheduledRolePolicy   參數：activities, assignment, arrive_before_min
idle         NoOpPolicy            無參數，永遠 WAIT

需要全新行為時，用 register_behavior() 註冊（要寫程式），之後設定裡就能用那個名稱。
"""
from __future__ import annotations

from typing import Any, Callable

from app.agents.base import AgentPolicy, NoOpPolicy
from app.agents.population import PopulationGenerator
from app.agents.population_config import PopulationConfig
from app.agents.scheduled_policy import ScheduledRolePolicy
from app.agents.staff_policy import StaffPolicy
from app.agents.student_participant_policy import ParticipantPolicy
from app.contracts.schemas import (
    ActionProposal, AgentProfile, AgentState, EventSimIR, Observation,
)

# factory(model, params, seed) -> AgentPolicy
BehaviorFactory = Callable[[EventSimIR, dict[str, Any], int], AgentPolicy]


def _no_params(name: str, params: dict[str, Any]) -> None:
    if params:
        raise ValueError(f"行為 {name!r} 不接受參數：{sorted(params)}")


BEHAVIORS: dict[str, BehaviorFactory] = {
    "participant": lambda model, params, seed: ParticipantPolicy.from_model(model, seed=seed, **params),
    "staff": lambda model, params, seed: StaffPolicy.from_model(model, **params),
    "scheduled": lambda model, params, seed: ScheduledRolePolicy.from_model(
        model, **{("assigned" if k == "activities" else k): v for k, v in params.items()}),
    "idle": lambda model, params, seed: (_no_params("idle", params), NoOpPolicy())[1],
}


def register_behavior(name: str, factory: BehaviorFactory, *, replace: bool = False) -> None:
    """註冊新的行為類型。factory(model, params, seed) 要回傳有 decide() 的 policy。"""
    if name in BEHAVIORS and not replace:
        raise ValueError(f"行為 {name!r} 已存在；要覆蓋請傳 replace=True")
    BEHAVIORS[name] = factory


class AgentRuntime:
    def __init__(self, model: EventSimIR, config: PopulationConfig | str = "conference", seed: int = 0):
        self.model = model
        self.config = config if isinstance(config, PopulationConfig) else PopulationConfig.load(config)
        self.seed = seed
        self._policies: dict[str | None, AgentPolicy] = {}
        self.behaviors: dict[str | None, str] = {}
        # 建立時就檢查所有角色的行為名稱與參數，設定錯誤會立刻報錯
        for role_key in [*self.config.roles, None]:
            name, params = self.config.behavior_of(role_key)
            where = f"角色 {role_key!r}" if role_key else "generic"
            if name not in BEHAVIORS:
                raise ValueError(f"{where} 的行為 {name!r} 不存在；可用：{sorted(BEHAVIORS)}")
            try:
                self._policies[role_key] = BEHAVIORS[name](model, params, seed)
            except TypeError as exc:  # 多了不認得的參數
                raise ValueError(f"{where} 的行為 {name!r} 參數錯誤：{exc}") from exc
            except ValueError as exc:
                raise ValueError(f"{where} 的行為 {name!r} 參數錯誤：{exc}") from exc
            self.behaviors[role_key] = name

    def generate_population(self, seed: int | None = None, strict_roles: bool = False) -> list[AgentProfile]:
        """用同一份設定產生 model.agents 的人口。"""
        gen = PopulationGenerator(config=self.config, strict_roles=strict_roles)
        return gen.generate(self.model.agents, self.seed if seed is None else seed)

    def role_of(self, profile: AgentProfile) -> str | None:
        meta = profile.attributes.get("population_meta", {})
        kind = meta.get("role_kind")
        if kind and kind != "generic":
            return kind if kind in self.config.roles else None
        return self.config.resolve_role(profile.role)

    def policy_for(self, profile: AgentProfile) -> AgentPolicy:
        return self._policies[self.role_of(profile)]

    def decide(self, profile: AgentProfile, state: AgentState, observation: Observation) -> ActionProposal:
        proposal = self.policy_for(profile).decide(profile, state, observation)
        role = self.role_of(profile)
        proposal.payload.setdefault("behavior", self.behaviors[role])
        return proposal
