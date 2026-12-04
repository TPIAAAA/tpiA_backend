"""排程型角色的行為（講者、表演者等）：依分配到的活動提早到場、上場、結束後離開。

完全確定性、無狀態，只提出行動，不修改輸入。

流程（對每個分配到、尚未結束的活動，依議程順序）
------------------------------------------------
1. 距離活動開始還早於 arrive_before_min → WAIT（before_call_time）
2. 不在活動地點 → MOVE（go_to_assignment）
3. 在地點、活動還沒開始 → WAIT（standby）
4. 活動進行中 → ATTEND（on_stage）
所有分配到的活動都結束 → LEAVE（schedule_done）

活動是否開始／結束以引擎回報的實際狀態為準（beliefs 的 started_activities /
finished_activities，見 app/agents/agenda.py），沒有時才用預定時間推估。
超時（profile 的 talk_overrun_min）由引擎決定活動實際何時結束，policy 只會持續 ATTEND。

分配方式
--------
- profile.attributes["assigned_activities"]（list[str]）有值時以它為準。
- 否則依 assignment：
    round_robin：依 agent 編號輪流分配一個活動（講者 1 → 第 1 個活動、講者 2 → 第 2 個…）
    all：負責全部 activities
- activities 預設為議程中所有活動。
"""
from __future__ import annotations

import copy
import re
from typing import Any, Iterable, Literal

from app.agents.agenda import FINISHED, LEFT, PENDING, RUNNING, activity_phase, build_slots
from app.contracts.schemas import (
    ActionProposal, ActionType, ActivitySpec, AgentProfile, AgentState, EventSimIR, Observation,
)

DEFAULT_ARRIVE_BEFORE_MIN = 15.0


def _index(agent_id: str) -> int:
    m = re.search(r"(\d+)$", agent_id)
    return int(m.group(1)) - 1 if m else sum(agent_id.encode())


class ScheduledRolePolicy:
    def __init__(
        self,
        activities: Iterable[ActivitySpec],
        assigned: Iterable[str] | None = None,
        assignment: Literal["round_robin", "all"] = "round_robin",
        arrive_before_min: float = DEFAULT_ARRIVE_BEFORE_MIN,
    ):
        """assigned：可分配的活動 id（預設全部，依議程順序）。"""
        slots = build_slots(activities)
        ordered = [a for s in slots for a in s.activities]
        self.activities = {a.id: a for a in ordered}
        self.default_pool = assigned is None
        if assigned is None:
            self.pool = [a.id for a in ordered]
        else:
            self.pool = list(assigned)
            unknown = set(self.pool) - set(self.activities)
            if unknown or not self.pool:
                raise ValueError(f"activities 需為已定義的活動 id，不認得：{sorted(unknown)}")
        if assignment not in ("round_robin", "all"):
            raise ValueError(f"assignment 只能是 round_robin 或 all，收到 {assignment!r}")
        self.assignment = assignment
        self.arrive_before = arrive_before_min
        self._order = {aid: i for i, aid in enumerate(self.activities)}

    @classmethod
    def from_model(cls, model: EventSimIR, **kwargs) -> "ScheduledRolePolicy":
        return cls(model.activities, **kwargs)

    def without(self, ids: Iterable[str]) -> "ScheduledRolePolicy":
        """排除不需要講者的活動（例如報到台）後的副本；只影響預設的分配池。

        沒指定 activities 時預設是議程中所有活動，第一個講者會被輪到報到台，
        最後一場演講就沒有人講。全部被排除時維持原樣。
        """
        drop = set(ids)
        pool = [aid for aid in self.pool if aid not in drop]
        if not self.default_pool or not drop or not pool or len(pool) == len(self.pool):
            return self
        clone = copy.copy(self)
        clone.pool = pool
        return clone

    def assignments(self, profile: AgentProfile) -> list[str]:
        own = profile.attributes.get("assigned_activities")
        if own:
            unknown = set(own) - set(self.activities)
            if unknown:
                raise ValueError(f"{profile.agent_id} 的 assigned_activities 有未定義的活動：{sorted(unknown)}")
            ids = list(own)
        elif self.assignment == "all":
            ids = list(self.pool)
        else:
            ids = [self.pool[_index(profile.agent_id) % len(self.pool)]]
        return sorted(ids, key=self._order.__getitem__)

    def decide(self, profile: AgentProfile, state: AgentState, observation: Observation) -> ActionProposal:
        now = observation.sim_time_min
        beliefs = state.beliefs

        def propose(action: ActionType, reason: str, target: str | None = None, **trace) -> ActionProposal:
            payload: dict[str, Any] = {"reason": reason, "sim_time_min": now, "trace": trace}
            if target is not None:
                payload["target"] = target
            return ActionProposal(agent_id=profile.agent_id, action_type=action, payload=payload)

        if state.status == LEFT:
            return propose(ActionType.WAIT, "already_left")

        mine = self.assignments(profile)
        current = next((aid for aid in mine
                        if activity_phase(self.activities[aid], beliefs, now) != FINISHED), None)
        if current is None:
            return propose(ActionType.LEAVE, "schedule_done", assigned=mine)

        act = self.activities[current]
        phase = activity_phase(act, beliefs, now)
        arrive_before = float(profile.attributes.get("arrive_before_min", self.arrive_before))
        call_time = act.planned_start_min - arrive_before
        if phase == PENDING and now < call_time and state.location != current:
            return propose(ActionType.WAIT, "before_call_time", current, call_time_min=round(call_time, 2))
        if state.location != current:
            return propose(ActionType.MOVE, "go_to_assignment", current, phase=phase)
        if phase == RUNNING:
            return propose(ActionType.ATTEND, "on_stage", current)
        return propose(ActionType.WAIT, "standby", current, planned_start_min=act.planned_start_min)
