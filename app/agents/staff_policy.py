"""學生 C：工作人員 SOP、權限、調度與通訊（SOP 狀態機，完全確定性）。

與 ParticipantPolicy 相同，這是無狀態 policy：只提出行動，不修改輸入。

SOP
---
1. 依議程輪值：工作人員平均分配到「所有正在進行中」的站點
   （時段重疊時，例如報到還沒結束、keynote 已開始，兩邊都會有人）；
   沒有進行中的活動時，分配到下一個尚未結束的時段。
   活動是否進行中／結束以引擎回報的實際狀態為準（見 app/agents/agenda.py），
   沒有實際狀態時才用預定時間推估。
2. 不在站點 → MOVE；在站點 → ATTEND（服務）。
3. 站點過載（等候 > 門檻）：
   - 隊員（member）：向隊長 ASK 請求支援（request=help，每個站點一次）。
   - 隊長（lead）：自己站點過載 → ASK 向其他隊伍／總控請求增援（request=backup）；
     其他站點明顯更嚴重 → ASK 發出調度建議（request=dispatch）。
     權限限制：只有隊長可以發出 backup / dispatch。
4. 收到調度訊息 "DISPATCH <agent_id 或 team_id> <station>" → 改去該站點。
5. 連續值勤超過 break_after_min 且站點不忙 → 休息一次；忙的時候不休息。
6. 下班：到達 shift_end_min，且（有實際狀態時）所有活動都已實際結束 → LEAVE。
   活動延遲時不會提早下班。

AgentState 約定（status 名稱見 app/agents/agenda.py）
-----------------------------------------------------
status：IDLE / MOVING / ATTENDING（值勤中）/ RESTING / LEFT
active_goal：目前負責的站點（活動 id）
beliefs：
    started_activities   list[str]  活動實際已開始
    finished_activities  list[str]  活動實際已結束
    on_duty_since_min    float      開始值勤時間
    rest_until           float      休息結束時間（REST payload 的 until_min）
    rests_taken          int        已休息次數
    escalated_about      str        已針對哪個站點請求過支援／增援／調度（ASK payload 的 target）
    dispatched_to        str        隊長調度後的站點（引擎由 DISPATCH 訊息寫入）
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from app.agents.agenda import (
    FINISHED, LEFT, RESTING, RUNNING, activity_phase, build_slots, has_actual_status,
)
from app.contracts.schemas import (
    ActionProposal, ActionType, ActivitySpec, AgentProfile, AgentState, EventSimIR, Observation,
)

OVERLOAD_WAIT_MIN = 10.0   # 站點等候超過此值視為過載
CALM_WAIT_MIN = 3.0        # 站點等候低於此值才可休息
BREAK_AFTER_MIN = 90.0
BREAK_DURATION_MIN = 15.0
SHIFT_CLEANUP_MIN = 15.0   # 最後活動預定結束後的收場時間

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
        stations: Iterable[str] | None = None,
    ):
        """stations：只在這些站點輪值（例如保全只守主會場）；None 代表所有活動。
        收到 DISPATCH 時仍可被調度到其他站點。"""
        self.slots = build_slots(activities)
        self.activities = {a.id: a for s in self.slots for a in s.activities}
        if stations is not None:
            stations = list(stations)
            unknown = set(stations) - set(self.activities)
            if unknown or not stations:
                raise ValueError(f"stations 需為已定義的活動 id，不認得：{sorted(unknown)}")
        self.stations = set(stations) if stations is not None else set(self.activities)
        last_end = max((s.end for s in self.slots), default=0.0)
        self.shift_end = shift_end_min if shift_end_min is not None else last_end + SHIFT_CLEANUP_MIN
        self.overload = overload_wait_min
        self.break_after = break_after_min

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
        if self._shift_over(beliefs, now):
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
        escalated = beliefs.get("escalated_about")

        if is_lead:
            # 自己站點過載 → 請求增援
            if here > self.overload and escalated != station:
                return propose(ActionType.ASK, "lead_request_backup", station,
                               request="backup", team_id=attrs.get("team_id"), wait_here=here)
            # 其他站點明顯更嚴重 → 發出調度建議
            worst = max((s for s in waits if s != station), key=lambda s: (waits[s], s), default=None)
            if (worst is not None and waits[worst] > self.overload
                    and waits[worst] > here + self.overload / 2 and escalated != worst):
                return propose(ActionType.ASK, "dispatch_support", worst,
                               request="dispatch", team_id=attrs.get("team_id"),
                               from_station=station, to_station=worst, wait_there=waits[worst],
                               wait_here=here)

        # 隊員：自己站點過載 → 請求支援；反應度越高，越早求助
        responsiveness = float(attrs.get("responsiveness", 0.7))
        threshold = self.overload * (1.5 - responsiveness)
        if not is_lead and here > threshold and escalated != station:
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
    def _phase(self, activity_id: str, beliefs: dict, now: float) -> str:
        return activity_phase(self.activities[activity_id], beliefs, now)

    def _shift_over(self, beliefs: dict, now: float) -> bool:
        if now < self.shift_end:
            return False
        if has_actual_status(beliefs):
            return all(self._phase(aid, beliefs, now) == FINISHED for aid in self.activities)
        return True

    def _station(self, profile: AgentProfile, state: AgentState,
                 observation: Observation) -> tuple[str | None, str]:
        attrs = profile.attributes
        beliefs = state.beliefs
        now = observation.sim_time_min
        # 1. 本 tick 收到的調度訊息（最新一則為準）
        for msg in reversed(observation.messages):
            m = _DISPATCH.match(msg)
            if (m and m.group(1) in (profile.agent_id, attrs.get("team_id"))
                    and m.group(2) in self.activities):
                return m.group(2), "dispatched"
        # 2. 先前的調度，只要該站點活動尚未結束
        dispatched = beliefs.get("dispatched_to")
        if dispatched in self.activities and self._phase(dispatched, beliefs, now) != FINISHED:
            return dispatched, "dispatched"
        # 3. 依議程輪值：所有進行中的站點；沒有的話，下一個尚未結束的時段
        mine = [[aid for aid in s.ids if aid in self.stations] for s in self.slots]
        running = [aid for ids in mine for aid in ids if self._phase(aid, beliefs, now) == RUNNING]
        if not running:
            nxt = next((ids for ids in mine
                        if any(self._phase(a, beliefs, now) != FINISHED for a in ids)), None)
            if nxt is None:
                return None, "no_station"
            running = [a for a in nxt if self._phase(a, beliefs, now) != FINISHED]
        return running[_staff_index(profile.agent_id) % len(running)], "rotation"
