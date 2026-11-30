"""學生 C：參與者行為策略（第一版：FSM + utility 選擇）。

這個 policy 是「無狀態」的：每次 decide() 只根據 profile、state、observation
提出一個 ActionProposal，不修改任何輸入（World 才是權威狀態）。

與引擎的約定（AgentState）
--------------------------
status：
    IDLE       尚未抵達（location 為 None）或剛完成一個活動、正在決定下一步
    MOVING     正在前往 active_goal
    QUEUING    已在 active_goal 排隊／等候開始
    ATTENDING  正在參加 active_goal
    RESTING    休息中
    LEFT       已離開活動
beliefs（由引擎依行動結果更新）：
    completed        list[str]  已完成的活動 id（依完成順序）
    queue_since_min  float      開始排隊的模擬時間
    rest_until       float      休息結束時間（REST payload 的 until_min）
    rest_after       str        是在完成哪個活動後休息（REST payload 的 after_activity）
    asked_about      str        已經針對哪個活動 ASK 過（ASK payload 的 target）
    group_target     str        小組 leader 選擇的活動（由引擎或通訊模組提供）

Observation.perceived_waits 的 key 為活動 id，值為感知到的等候分鐘數。

可追溯性：每個 ActionProposal.payload 都包含 reason 與 trace（用到的數值）。
可重現性：隨機部分以 (policy seed, agent_id, 決策點) 推導 RNG，
同一決策點重複呼叫會得到相同結果，不受引擎 tick 頻率影響。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from app.agents.population import _rng
from app.contracts.schemas import (
    ActionProposal, ActionType, ActivitySpec, AgentProfile, AgentState, EventSimIR, Observation,
)

IDLE, MOVING, QUEUING, ATTENDING, RESTING, LEFT = (
    "IDLE", "MOVING", "QUEUING", "ATTENDING", "RESTING", "LEFT")

# 決策參數（第一版預設值，尚未校準）
WAIT_PENALTY = 0.5        # utility 中等候時間（以 patience 為單位）的權重
CHOICE_NOISE = 0.05       # 選擇活動時的個人隨機擾動
LEAVE_AFTER_ACTIVITY = 0.3  # 完成活動後離開機率 = 此值 ×（1 − 參與意願）
REST_AFTER_ACTIVITY = 0.3   # 完成活動後休息機率 = 此值 ×（1 − 參與意願）
SWITCH_MARGIN_MIN = 2.0   # 另一個選項至少要少等這麼多分鐘才換隊


def _infer_topic(activity_id: str) -> str | None:
    s = activity_id.lower()
    if "workshop" in s:
        return "workshop"
    if any(k in s for k in ("keynote", "lecture", "talk", "session")):
        return "lecture"
    if any(k in s for k in ("social", "network", "lunch", "break")):
        return "social"
    return None


@dataclass
class _Slot:
    """同一時段可擇一參加的活動（例如平行的 workshop_A / workshop_B）。"""
    start: float
    end: float
    activities: list[ActivitySpec] = field(default_factory=list)

    @property
    def ids(self) -> list[str]:
        return [a.id for a in self.activities]


def build_slots(activities: Iterable[ActivitySpec]) -> list[_Slot]:
    """依開始時間排序；開始時間相同的活動歸為同一時段（可擇一）。"""
    slots: list[_Slot] = []
    for a in sorted(activities, key=lambda a: (a.planned_start_min, a.id)):
        if slots and slots[-1].start == a.planned_start_min:
            slots[-1].activities.append(a)
            slots[-1].end = max(slots[-1].end, a.planned_start_min + a.duration_min)
        else:
            slots.append(_Slot(a.planned_start_min, a.planned_start_min + a.duration_min, [a]))
    return slots


class ParticipantPolicy:
    def __init__(
        self,
        activities: Iterable[ActivitySpec],
        activity_topics: dict[str, str] | None = None,
        required_activities: Iterable[str] | None = None,
        seed: int = 0,
    ):
        acts = list(activities)
        self.seed = seed
        self.topics = {a.id: (activity_topics or {}).get(a.id) or _infer_topic(a.id) for a in acts}
        self.slots = build_slots(acts)
        self.event_start = self.slots[0].start if self.slots else 0.0
        if required_activities is None:  # 預設第一個時段（例如報到）為必要
            required_activities = self.slots[0].ids if self.slots else []
        self.required = set(required_activities)

    @classmethod
    def from_model(cls, model: EventSimIR, **kwargs) -> "ParticipantPolicy":
        return cls(model.activities, **kwargs)

    # ------------------------------------------------------------------ API
    def decide(self, profile: AgentProfile, state: AgentState, observation: Observation) -> ActionProposal:
        attrs = profile.attributes
        beliefs = state.beliefs
        now = observation.sim_time_min
        completed: list[str] = list(beliefs.get("completed", []))

        def propose(action: ActionType, reason: str, target: str | None = None, **trace) -> ActionProposal:
            payload: dict[str, Any] = {"reason": reason, "sim_time_min": now, "trace": trace}
            if target is not None:
                payload["target"] = target
            return ActionProposal(agent_id=profile.agent_id, action_type=action, payload=payload)

        if state.status == LEFT:
            return propose(ActionType.WAIT, "already_left")

        # 1. 尚未抵達
        if state.location is None and state.status == IDLE:
            arrival = self.event_start + float(attrs.get("arrival_offset_min", 0.0))
            if now < arrival:
                return propose(ActionType.WAIT, "not_arrived", arrival_min=round(arrival, 2))

        # 2. 進行中的狀態
        if state.status == ATTENDING:
            return propose(ActionType.ATTEND, "attending", state.active_goal)
        if state.status == RESTING and now < float(beliefs.get("rest_until", 0.0)):
            return propose(ActionType.REST, "resting", rest_until=beliefs.get("rest_until"))

        slot = self._next_slot(completed, now)
        if slot is None:
            return propose(ActionType.LEAVE, "agenda_finished", completed=completed)

        if state.status == QUEUING and state.active_goal in slot.ids:
            return self._queue_decision(profile, state, observation, slot, propose)

        # 3. 決策點：剛完成活動，決定要不要休息／離開
        if completed and state.status in (IDLE, RESTING) and not (self.required & set(slot.ids)):
            last = completed[-1]
            willingness = float(attrs.get("participation_willingness", 0.7))
            roll = _rng(self.seed, profile.agent_id, "after", last).random()
            p_leave = LEAVE_AFTER_ACTIVITY * (1 - willingness)
            if roll < p_leave:
                return propose(ActionType.LEAVE, "low_willingness", after_activity=last,
                               roll=round(roll, 3), p_leave=round(p_leave, 3))
            p_rest = REST_AFTER_ACTIVITY * (1 - willingness)
            already_rested = beliefs.get("rest_after") == last
            if not already_rested and roll < p_leave + p_rest:
                duration = round(5 + 10 * _rng(self.seed, profile.agent_id, "rest", last).random(), 1)
                return propose(ActionType.REST, "short_break", after_activity=last,
                               duration_min=duration, until_min=round(now + duration, 2),
                               roll=round(roll, 3))

        # 4. 選擇目標並前往／加入
        target, reason, trace = self._choose(profile, state, observation, slot)
        if state.location != target:
            return propose(ActionType.MOVE, reason, target, **trace)
        return propose(ActionType.JOIN, reason, target, **trace)

    # ------------------------------------------------------------- 內部邏輯
    def _next_slot(self, completed: list[str], now: float) -> _Slot | None:
        done = set(completed)
        for slot in self.slots:
            if done & set(slot.ids):
                continue  # 這個時段已參加過其中一個
            if now >= slot.end:
                continue  # 已錯過
            return slot
        return None

    def _utility(self, profile: AgentProfile, activity_id: str, observation: Observation) -> float:
        attrs = profile.attributes
        prefs: dict[str, float] = attrs.get("topic_preferences", {})
        topic = self.topics.get(activity_id)
        pref = prefs.get(topic, 1.0 / max(len(prefs), 1)) if topic else 1.0 / max(len(prefs), 1)
        patience = max(float(attrs.get("patience_min", 10.0)), 0.1)
        wait = observation.perceived_waits.get(activity_id, 0.0)
        return pref - WAIT_PENALTY * wait / patience

    def _choose(self, profile, state, observation, slot: _Slot) -> tuple[str, str, dict]:
        if state.active_goal in slot.ids:
            return state.active_goal, "continue_goal", {}
        if len(slot.ids) == 1:
            return slot.ids[0], "only_option", {}
        group_target = state.beliefs.get("group_target")
        if profile.attributes.get("group_role") == "member" and group_target in slot.ids:
            return group_target, "follow_group", {"group_id": profile.attributes.get("group_id")}
        rng = _rng(self.seed, profile.agent_id, "choose", slot.start)
        scores = {aid: self._utility(profile, aid, observation) + CHOICE_NOISE * rng.gauss(0, 1)
                  for aid in slot.ids}
        best = max(scores, key=lambda k: (scores[k], k))
        return best, "best_utility", {"utilities": {k: round(v, 3) for k, v in scores.items()}}

    def _queue_decision(self, profile, state, observation, slot: _Slot, propose) -> ActionProposal:
        attrs = profile.attributes
        now = observation.sim_time_min
        target = state.active_goal
        waited = now - float(state.beliefs.get("queue_since_min", now))
        patience = float(attrs.get("patience_min", 10.0))
        if waited <= patience:
            return propose(ActionType.WAIT, "queuing", target, waited_min=round(waited, 2))

        trace = {"waited_min": round(waited, 2), "patience_min": patience}
        # 換到等候較短的平行選項
        here = observation.perceived_waits.get(target, float("inf"))
        alts = {aid: observation.perceived_waits[aid] for aid in slot.ids
                if aid != target and aid in observation.perceived_waits}
        if alts:
            alt = min(alts, key=lambda k: (alts[k], k))
            if alts[alt] + SWITCH_MARGIN_MIN < here:
                return propose(ActionType.MOVE, "switch_queue", alt, **trace,
                               current_wait=here, alt_wait=alts[alt])
        # 詢問工作人員（每個活動最多一次）
        if state.beliefs.get("asked_about") != target:
            roll = _rng(self.seed, profile.agent_id, "ask", target).random()
            if roll < float(attrs.get("info_seeking", 0.3)):
                return propose(ActionType.ASK, "impatient_ask", target, **trace, roll=round(roll, 3))
        # 必要活動繼續等；其他活動依參與意願決定是否離開
        if target in self.required:
            return propose(ActionType.WAIT, "impatient_but_required", target, **trace)
        roll = _rng(self.seed, profile.agent_id, "give_up", target).random()
        p_leave = 1 - float(attrs.get("participation_willingness", 0.7))
        if roll < p_leave:
            return propose(ActionType.LEAVE, "impatient_leave", target, **trace,
                           roll=round(roll, 3), p_leave=round(p_leave, 3))
        return propose(ActionType.WAIT, "impatient_but_staying", target, **trace)
