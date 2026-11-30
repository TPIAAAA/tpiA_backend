"""學生 C：參與者行為策略（FSM + utility 選擇）。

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
    completed            list[str]  此 agent 已完成的活動 id（依完成順序）
    started_activities   list[str]  活動實際已開始（見 app/agents/agenda.py）
    finished_activities  list[str]  活動實際已結束（見 app/agents/agenda.py）
    queue_since_min      float      開始排隊的模擬時間
    rest_until           float      休息結束時間（REST payload 的 until_min）
    rest_after           str        是在完成哪個活動後休息（REST payload 的 after_activity）
    asked_about          str        已經針對哪個活動 ASK 過（ASK payload 的 target）
    late_requested       str        已針對哪個必要活動請求補辦（request = "late_required" 的 target）
    group_target         str        小組 leader 選擇的活動（由引擎或通訊模組提供）

排隊耐心
--------
等候時間從「開始排隊」和「活動預定開始」兩者較晚的那一刻起算：
活動還沒到預定時間就先排隊，不算在等；超過預定時間還沒輪到，才開始消耗耐心。

必要活動（預設為議程第一個時段，例如報到）
------------------------------------------
- 沒完成前不會跳去後面的活動，不論多晚抵達或排多久。
- 只有在引擎回報該活動「實際已結束」且此人沒完成時，才算錯過：
  先 ASK 一次請求補辦（payload.request = "late_required"，引擎可把它加進 completed），
  之後仍未補辦就 LEAVE（reason = required_closed）。
  是否請求過看 late_requested，不看 asked_about（排隊時不耐煩問過，不代表請求過補辦）。

goals
-----
AgentProfile.goals 可放活動 id 或主題（lecture / workshop / social），
符合的活動在選擇時加 GOAL_BONUS。PopulationGenerator 目前不填 goals
（template 沒有活動資訊），可由情境設定或其他模組指定。

可追溯性：每個 ActionProposal.payload 都包含 reason 與 trace（用到的數值）。
可重現性：隨機部分以 (policy seed, agent_id, 決策點) 推導 RNG，
同一決策點重複呼叫會得到相同結果，不受引擎 tick 頻率影響。
"""
from __future__ import annotations

from typing import Any, Iterable

from app.agents.agenda import (
    ATTENDING, FINISHED, IDLE, LEFT, MOVING, QUEUING, RESTING, Slot,
    activity_phase, build_slots, has_actual_status,
)
from app.agents.population import _rng
from app.contracts.schemas import (
    ActionProposal, ActionType, ActivitySpec, AgentProfile, AgentState, EventSimIR, Observation,
)

# 為了相容舊的 import 路徑
__all__ = ["ParticipantPolicy", "build_slots", "IDLE", "MOVING", "QUEUING", "ATTENDING",
           "RESTING", "LEFT"]

# 決策參數（第一版預設值，尚未校準）
WAIT_PENALTY = 0.5          # utility 中等候時間（以 patience 為單位）的權重
CHOICE_NOISE = 0.05         # 選擇活動時的個人隨機擾動
GOAL_BONUS = 0.5            # 活動符合 profile.goals 時的 utility 加分
LEAVE_AFTER_ACTIVITY = 0.3  # 完成活動後離開機率 = 此值 ×（1 − 參與意願）
REST_AFTER_ACTIVITY = 0.3   # 完成活動後休息機率 = 此值 ×（1 − 參與意願）
SWITCH_MARGIN_MIN = 2.0     # 另一個選項至少要少等這麼多分鐘才換隊


def _infer_topic(activity_id: str) -> str | None:
    s = activity_id.lower()
    if "workshop" in s:
        return "workshop"
    if any(k in s for k in ("keynote", "lecture", "talk", "session")):
        return "lecture"
    if any(k in s for k in ("social", "network", "lunch", "break")):
        return "social"
    return None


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
        self.planned_start = {a.id: a.planned_start_min for a in acts}
        self.event_start = min((s.start for s in self.slots), default=0.0)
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

        # 3. 必要活動沒完成前不可跳過
        pending_required = self._pending_required(completed)
        if pending_required is not None:
            phase = activity_phase(pending_required, beliefs, now)
            rid = pending_required.id
            if has_actual_status(beliefs) and phase == FINISHED:
                if beliefs.get("late_requested") != rid:
                    return propose(ActionType.ASK, "required_closed_ask", rid, request="late_required")
                return propose(ActionType.LEAVE, "required_closed", rid)
            slot = Slot(pending_required.planned_start_min,
                        pending_required.planned_start_min + pending_required.duration_min,
                        [pending_required])
            if state.status == QUEUING and state.active_goal == rid:
                return self._queue_decision(profile, state, observation, slot, propose)
            reason = "required_first" if state.location != rid else "only_option"
            return self._go(state, rid, reason, {}, propose)

        # 4. 下一個時段
        slot = self._next_slot(completed, state, now)
        if slot is None:
            return propose(ActionType.LEAVE, "agenda_finished", completed=completed)

        if state.status == QUEUING and state.active_goal in slot.ids:
            return self._queue_decision(profile, state, observation, slot, propose)

        # 5. 決策點：剛完成活動，決定要不要休息／離開
        if completed and state.status in (IDLE, RESTING):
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

        # 6. 選擇目標並前往／加入
        target, reason, trace = self._choose(profile, state, observation, slot)
        return self._go(state, target, reason, trace, propose)

    # ------------------------------------------------------------- 內部邏輯
    @staticmethod
    def _go(state: AgentState, target: str, reason: str, trace: dict, propose) -> ActionProposal:
        if state.location != target:
            return propose(ActionType.MOVE, reason, target, **trace)
        return propose(ActionType.JOIN, reason, target, **trace)

    def _pending_required(self, completed: list[str]) -> ActivitySpec | None:
        done = set(completed)
        for slot in self.slots:
            for a in slot.activities:
                if a.id in self.required and a.id not in done:
                    return a
        return None

    def _open_activities(self, slot: Slot, state: AgentState, now: float) -> list[ActivitySpec]:
        """時段中尚未結束的活動。沒有實際狀態時，正在排隊／前往的目標不會因預定時間而被視為結束。"""
        keep = state.active_goal if (state.status in (QUEUING, MOVING)
                                     and not has_actual_status(state.beliefs)) else None
        return [a for a in slot.activities
                if a.id == keep or activity_phase(a, state.beliefs, now) != FINISHED]

    def _next_slot(self, completed: list[str], state: AgentState, now: float) -> Slot | None:
        done = set(completed)
        for slot in self.slots:
            if done & set(slot.ids):
                continue  # 這個時段已參加過其中一個
            open_acts = self._open_activities(slot, state, now)
            if not open_acts:
                continue  # 已結束（錯過）
            return Slot(slot.start, slot.end, open_acts)
        return None

    def _utility(self, profile: AgentProfile, activity_id: str, observation: Observation) -> float:
        attrs = profile.attributes
        prefs: dict[str, float] = attrs.get("topic_preferences", {})
        topic = self.topics.get(activity_id)
        default = 1.0 / max(len(prefs), 1)
        pref = prefs.get(topic, default) if topic else default
        patience = max(float(attrs.get("patience_min", 10.0)), 0.1)
        wait = observation.perceived_waits.get(activity_id, 0.0)
        goal = GOAL_BONUS if (activity_id in profile.goals or (topic and topic in profile.goals)) else 0.0
        return pref + goal - WAIT_PENALTY * wait / patience

    def _choose(self, profile, state, observation, slot: Slot) -> tuple[str, str, dict]:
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
        return best, "best_utility", {"utilities": {k: round(v, 3) for k, v in scores.items()},
                                      "goals": list(profile.goals)}

    def _queue_decision(self, profile, state, observation, slot: Slot, propose) -> ActionProposal:
        attrs = profile.attributes
        now = observation.sim_time_min
        target = state.active_goal
        # 從「開始排隊」與「預定開始」較晚者起算：還沒到預定時間的等待不算
        since = max(float(state.beliefs.get("queue_since_min", now)),
                    self.planned_start.get(target, float("-inf")))
        waited = max(0.0, now - since)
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
