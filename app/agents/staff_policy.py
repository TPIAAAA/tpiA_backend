"""學生 C：工作人員 SOP、權限、調度與通訊（第一版：SOP 狀態機，完全確定性）。

與 ParticipantPolicy 相同，這是無狀態 policy：只提出行動，不修改輸入。

SOP
---
1. 依議程輪值：每位工作人員被分配到「目前或下一個時段」的站點；
   平行活動（如 workshop_A / workshop_B）依編號輪流分配。
2. 不在站點 → MOVE；在站點 → ATTEND（服務）。
3. 站點過載（等候 > 門檻）：
   - 隊員（member）：向隊長 ASK 請求支援（每個站點一次）。
   - 隊長（lead）：若其他站點更嚴重，ASK 發出調度建議（request=dispatch）。
     權限限制：只有隊長可以發出調度。
4. 收到調度訊息 "DISPATCH <agent_id 或 team_id> <station>" → 改去該站點。
5. 連續值勤超過 break_after_min 且站點不忙 → 休息一次；忙的時候不休息。
6. 班表結束（shift_end_min）→ LEAVE。

AgentState 約定（沿用 student_participant_policy 的 status 名稱）
-----------------------------------------------------------------
status：IDLE / MOVING / ATTENDING（值勤中）/ RESTING / LEFT
active_goal：目前負責的站點（活動 id）
beliefs：
    on_duty_since_min  float  開始值勤時間
    rest_until         float  休息結束時間（REST payload 的 until_min）
    rests_taken        int    已休息次數
    escalated_about    str    已針對哪個站點請求過支援／發過調度建議（ASK payload 的 target）
    dispatched_to      str    隊長調度後的站點（引擎由 DISPATCH 訊息寫入）
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from app.agents.student_participant_policy import LEFT, RESTING, build_slots
from app.contracts.schemas import (
    ActionProposal, ActionType, ActivitySpec, AgentProfile, AgentState, EventSimIR, Observation,
)

OVERLOAD_WAIT_MIN = 10.0   # 站點等候超過此值視為過載
CALM_WAIT_MIN = 3.0        # 站點等候低於此值才可休息
BREAK_AFTER_MIN = 90.0
BREAK_DURATION_MIN = 15.0
SHIFT_CLEANUP_MIN = 15.0   # 最後活動結束後的收場時間

_DISPATCH = re.compile(r"^\s*DISPATCH\s+(\S+)\s+(\S+)\s*$", re.IGNORECASE)


def _staff_index(agent_id: str) -> int:
    m = re.search(r"(\d+)$", agent_id)
    return int(m.group(1)) - 1 if m else sum(agent_id.encode())


class StaffPolicy:
    def __init__(
        self,
        activities: Iterable[ActivitySpec],
        shift_end_min: float | None = None,
        overload_wait_min: float = OVERLOAD_WAIT_MIN,
        break_after_min: float = BREAK_AFTER_MIN,
    ):
        self.slots = build_slots(activities)
        last_end = max((s.end for s in self.slots), default=0.0)
        self.shift_end = shift_end_min if shift_end_min is not None else last_end + SHIFT_CLEANUP_MIN
        self.overload = overload_wait_min
        self.break_after = break_after_min
        self.stations = [aid for s in self.slots for aid in s.ids]

    @classmethod
    def from_model(cls, model: EventSimIR, **kwargs) -> "StaffPolicy":
        return cls(model.activities, **kwargs)

    # ------------------------------------------------------------------ API
    def decide(self, profile: AgentProfile, state: AgentState, observation: Observation) -> ActionProposal:
        attrs = profile.attributes
        beliefs = state.beliefs
        now = observation.sim_time_min

        def propose(action: ActionType, reason: str, target: str | None = None, **trace) -> ActionProposal:
            payload: dict[str, Any] = {"reason": reason, "sim_time_min": now, "trace": trace}
            if target is not None:
                payload["target"] = target
            return ActionProposal(agent_id=profile.agent_id, action_type=action, payload=payload)

        if state.status == LEFT:
            return propose(ActionType.WAIT, "already_left")
        if now >= self.shift_end:
            return propose(ActionType.LEAVE, "shift_over", shift_end_min=self.shift_end)
        if state.status == RESTING and now < float(beliefs.get("rest_until", 0.0)):
            return propose(ActionType.REST, "on_break", rest_until=beliefs.get("rest_until"))

        station, why = self._station(profile, state, observation)
        if station is None:
            return propose(ActionType.WAIT, "no_station")
        if state.location != station:
            return propose(ActionType.MOVE, why, station)

        waits = observation.perceived_waits
        here = waits.get(station, 0.0)
        is_lead = attrs.get("team_role") == "lead"

        # 隊長：其他站點更嚴重 → 發出調度建議
        if is_lead:
            worst = max((s for s in waits if s != station), key=lambda s: (waits[s], s), default=None)
            if (worst is not None and waits[worst] > self.overload
                    and waits[worst] > here + self.overload / 2
                    and beliefs.get("escalated_about") != worst):
                return propose(ActionType.ASK, "dispatch_support", worst,
                               request="dispatch", team_id=attrs.get("team_id"),
                               from_station=station, to_station=worst, wait_there=waits[worst],
                               wait_here=here)

        # 隊員：自己站點過載 → 請求支援；反應度越高，越早求助
        responsiveness = float(attrs.get("responsiveness", 0.7))
        threshold = self.overload * (1.5 - responsiveness)
        if not is_lead and here > threshold and beliefs.get("escalated_about") != station:
            return propose(ActionType.ASK, "request_help", station, request="help",
                           team_id=attrs.get("team_id"), wait_here=here,
                           threshold=round(threshold, 2))

        # 休息：值勤夠久、站點不忙、還沒休息過
        on_duty = now - float(beliefs.get("on_duty_since_min", now))
        if (on_duty >= self.break_after and here < CALM_WAIT_MIN
                and int(beliefs.get("rests_taken", 0)) == 0):
            return propose(ActionType.REST, "scheduled_break", station,
                           duration_min=BREAK_DURATION_MIN, until_min=now + BREAK_DURATION_MIN,
                           on_duty_min=round(on_duty, 2))

        return propose(ActionType.ATTEND, "serving", station, wait_here=here,
                       service_time_mean_min=attrs.get("service_time_mean_min"))

    # ------------------------------------------------------------- 內部邏輯
    def _station(self, profile: AgentProfile, state: AgentState,
                 observation: Observation) -> tuple[str | None, str]:
        attrs = profile.attributes
        now = observation.sim_time_min
        # 1. 本 tick 收到的調度訊息（最新一則為準）
        for msg in reversed(observation.messages):
            m = _DISPATCH.match(msg)
            if m and m.group(1) in (profile.agent_id, attrs.get("team_id")) and m.group(2) in self.stations:
                return m.group(2), "dispatched"
        # 2. 先前的調度，只要該站點活動尚未結束
        dispatched = state.beliefs.get("dispatched_to")
        if dispatched in self.stations and now < self._end_of(dispatched):
            return dispatched, "dispatched"
        # 3. 依議程輪值
        slot = next((s for s in self.slots if now < s.end), None)
        if slot is None:
            return None, "no_station"
        ids = slot.ids
        return ids[_staff_index(profile.agent_id) % len(ids)], "rotation"

    def _end_of(self, station: str) -> float:
        for s in self.slots:
            for a in s.activities:
                if a.id == station:
                    return a.planned_start_min + a.duration_min
        return 0.0
