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
因等候而離開的累積機率從 0 開始、隨等候時間連續增加，耐心越高累加越慢：
    P(等候 w 分鐘內離開) = 1 − exp(−impatient_leave_scale ×（1 − 參與意願）× w ÷ patience_min)
每人每個活動只抽一個固定亂數 u，P 超過 u 時離開，所以結果不受 tick 頻率影響。
會離開之前先看有沒有較短的平行隊伍；等候超過 patience_min 後也會考慮換隊與詢問。

必要活動（預設為議程第一個時段，例如報到）
------------------------------------------
- 沒完成前不會跳去後面的活動，不論多晚抵達或排多久。
- 只有在引擎回報該活動「實際已結束」且此人沒完成時，才算錯過：
  先 ASK 一次請求補辦（payload.request = "late_required"，引擎可把它加進 completed），
  之後仍未補辦就 LEAVE（reason = required_closed）。
  是否請求過看 late_requested，不看 asked_about（排隊時不耐煩問過，不代表請求過補辦）。

提早離開與休息
--------------
每完成一個活動，依「該活動的時長」換算一次機率：
    p = 1 − exp(−每小時發生率 ×（1 − 參與意願）× 活動小時數)
所以整場累積的離開機率取決於總時間，不會因為議程切得越細（活動越多）就越多人離開。
每小時發生率用 leave_rate_per_hour / rest_rate_per_hour 設定；全程參加的活動（例如營隊）設 0。

goals
-----
AgentProfile.goals 可放活動 id 或主題（lecture / workshop / social），
符合的活動在選擇時加 goal_bonus（預設 GOAL_BONUS）。PopulationGenerator 目前不填 goals
（template 沒有活動資訊），可由情境設定或其他模組指定。

可追溯性：每個 ActionProposal.payload 都包含 reason 與 trace（用到的數值）。
可重現性：隨機部分以 (policy seed, agent_id, 決策點) 推導 RNG，
同一決策點重複呼叫會得到相同結果，不受引擎 tick 頻率影響。
"""
from __future__ import annotations

import math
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

# 決策參數的預設值（尚未校準）。都可以用建構子參數或設定檔的 behavior_params 覆蓋。
WAIT_PENALTY = 0.5          # utility 中等候時間（以 patience 為單位）的權重
CHOICE_NOISE = 0.05         # 選擇活動時的個人隨機擾動
GOAL_BONUS = 0.5            # 活動符合 profile.goals 時的 utility 加分
LEAVE_RATE_PER_HOUR = 0.3   # 提早離開的每小時發生率（意願 0 的人）；見 _hourly_probability
REST_RATE_PER_HOUR = 0.3    # 中途休息的每小時發生率（意願 0 的人）
REST_DURATION_MIN = (5.0, 15.0)  # 休息分鐘數的範圍（均勻分布）
IMPATIENT_LEAVE_SCALE = 1.0  # 因等候離開的累加速度倍率；見 _waiting_leave_probability
SWITCH_MARGIN_MIN = 2.0     # 另一個選項至少要少等這麼多分鐘才換隊


def _hourly_probability(rate_per_hour: float, willingness: float, hours: float) -> float:
    """把每小時發生率換成「這段時間內至少發生一次」的機率：1 − exp(−rate ×（1 − 意願）× 小時）。

    以活動時間而不是活動數量計算，所以 19 個 20 分鐘的活動和 1 個 6 小時多的活動，
    累積的離開機率相同；不會因為議程切得細就讓大部分人中途離開。
    """
    return 1.0 - math.exp(-max(rate_per_hour, 0.0) * max(1.0 - willingness, 0.0) * max(hours, 0.0))


def _waiting_leave_probability(scale: float, willingness: float, waited: float, patience: float) -> float:
    """等候 waited 分鐘內離開的累積機率：從 0 連續增加，累加速度與耐心成反比。"""
    return 1.0 - math.exp(-scale * max(1.0 - willingness, 0.0) * max(waited, 0.0) / max(patience, 0.1))


def _infer_topic(activity_id: str) -> str | None:
    s = activity_id.lower()
    if "workshop" in s:
        return "workshop"
    if any(k in s for k in ("keynote", "lecture", "talk", "session")):
        return "lecture"
    if any(k in s for k in ("social", "network", "lunch", "break")):
        return "social"
    return None


def _group_keys(profile: AgentProfile) -> set[int | str]:
    """profile 所屬小隊的識別：完整 group_id，以及從 1 起算的小隊編號（group_id 最後一段 + 1）。"""
    gid = profile.attributes.get("group_id")
    if not gid:
        return set()
    keys: set[int | str] = {gid}
    tail = str(gid).rsplit("_", 1)[-1]
    if tail.isdigit():
        keys.add(int(tail) + 1)
    return keys


def _parse_assignments(raw: dict[str, Iterable[int | str]] | None,
                       known: dict[str, float]) -> dict[str, set[int | str]]:
    if not raw:
        return {}
    unknown = sorted(set(raw) - set(known))
    if unknown:
        raise ValueError(f"group_assignments 有未定義的活動：{unknown}")
    out: dict[str, set[int | str]] = {}
    for aid, groups in raw.items():
        if isinstance(groups, (str, int)):
            groups = [groups]
        items = set(groups)
        if not items or any(isinstance(g, bool) or not isinstance(g, (int, str))
                            or (isinstance(g, int) and g < 1) for g in items):
            raise ValueError(f"group_assignments[{aid!r}] 要列出至少一個小隊（編號 ≥ 1 或 group_id）")
        out[aid] = items
    return out


class ParticipantPolicy:
    def __init__(
        self,
        activities: Iterable[ActivitySpec],
        activity_topics: dict[str, str] | None = None,
        required_activities: Iterable[str] | None = None,
        seed: int = 0,
        *,
        leave_rate_per_hour: float = LEAVE_RATE_PER_HOUR,
        rest_rate_per_hour: float = REST_RATE_PER_HOUR,
        rest_duration_min: tuple[float, float] | list[float] = REST_DURATION_MIN,
        impatient_leave_scale: float = IMPATIENT_LEAVE_SCALE,
        wait_penalty: float = WAIT_PENALTY,
        choice_noise: float = CHOICE_NOISE,
        goal_bonus: float = GOAL_BONUS,
        switch_margin_min: float = SWITCH_MARGIN_MIN,
        group_assignments: dict[str, Iterable[int | str]] | None = None,
    ):
        """決策參數（全部可由設定檔的 behavior_params 指定）：

        leave_rate_per_hour    提早離開的每小時發生率；全程參加的活動（如營隊）設 0
        rest_rate_per_hour     中途休息的每小時發生率；設 0 代表不會自行休息
        rest_duration_min      休息分鐘數範圍 [最短, 最長]
        impatient_leave_scale  因等候離開的累加速度倍率（≥ 0）；設 0 代表不會因等候而離開
        wait_penalty / choice_noise / goal_bonus / switch_margin_min  選擇與換隊的權重
        group_assignments      {活動 id: [小隊]}：只有列出的小隊會去這個活動，例如營隊的分組闖關。
                               小隊寫編號（同一角色內依分組順序，從 1 起算）或完整的 group_id。
                               同時段有指派給自己小隊的活動時直接去那裡，排隊久了也不會換到別隊的關卡；
                               沒列出的活動不受限制。
        """
        rest_lo, rest_hi = (float(x) for x in rest_duration_min)
        checks = {
            "leave_rate_per_hour": leave_rate_per_hour >= 0,
            "rest_rate_per_hour": rest_rate_per_hour >= 0,
            "rest_duration_min": 0 <= rest_lo <= rest_hi,
            "impatient_leave_scale": math.isfinite(impatient_leave_scale) and impatient_leave_scale >= 0,
            "wait_penalty": wait_penalty >= 0,
            "choice_noise": choice_noise >= 0,
            "switch_margin_min": switch_margin_min >= 0,
        }
        bad = [k for k, ok in checks.items() if not ok]
        if bad:
            raise ValueError(f"參數超出範圍：{bad}")
        self.leave_rate = float(leave_rate_per_hour)
        self.rest_rate = float(rest_rate_per_hour)
        self.rest_range = (rest_lo, rest_hi)
        self.impatient_leave_scale = float(impatient_leave_scale)
        self.wait_penalty = float(wait_penalty)
        self.choice_noise = float(choice_noise)
        self.goal_bonus = float(goal_bonus)
        self.switch_margin = float(switch_margin_min)

        acts = list(activities)
        self.duration = {a.id: a.duration_min for a in acts}
        self.seed = seed
        self.topics = {a.id: (activity_topics or {}).get(a.id) or _infer_topic(a.id) for a in acts}
        self.slots = build_slots(acts)
        self.planned_start = {a.id: a.planned_start_min for a in acts}
        self.event_start = min((s.start for s in self.slots), default=0.0)
        if required_activities is None:  # 預設第一個時段（例如報到）為必要
            required_activities = self.slots[0].ids if self.slots else []
        self.required = set(required_activities)
        self.assigned = _parse_assignments(group_assignments, self.duration)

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
        slot = self._next_slot(completed, state, now, profile)
        if slot is None:
            return propose(ActionType.LEAVE, "agenda_finished", completed=completed)

        if state.status == QUEUING and state.active_goal in slot.ids:
            return self._queue_decision(profile, state, observation, slot, propose)

        # 5. 決策點：剛完成活動，決定要不要休息／離開
        if completed and state.status in (IDLE, RESTING):
            last = completed[-1]
            willingness = float(attrs.get("participation_willingness", 0.7))
            # 依剛完成活動的時長換算機率：累積的離開／休息機率取決於時間，不取決於活動數量
            hours = self.duration.get(last, 0.0) / 60.0
            roll = _rng(self.seed, profile.agent_id, "after", last).random()
            p_leave = _hourly_probability(self.leave_rate, willingness, hours)
            if roll < p_leave:
                return propose(ActionType.LEAVE, "low_willingness", after_activity=last,
                               roll=round(roll, 3), p_leave=round(p_leave, 4),
                               leave_rate_per_hour=self.leave_rate, hours=round(hours, 3))
            p_rest = _hourly_probability(self.rest_rate, willingness, hours)
            already_rested = beliefs.get("rest_after") == last
            if not already_rested and roll < p_leave + p_rest:
                lo, hi = self.rest_range
                duration = round(lo + (hi - lo) * _rng(self.seed, profile.agent_id, "rest", last).random(), 1)
                return propose(ActionType.REST, "short_break", after_activity=last,
                               duration_min=duration, until_min=round(now + duration, 2),
                               roll=round(roll, 3), p_rest=round(p_rest, 4))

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

    def _allowed(self, profile: AgentProfile, activity_id: str) -> bool:
        groups = self.assigned.get(activity_id)
        return groups is None or bool(groups & _group_keys(profile))

    def _next_slot(self, completed: list[str], state: AgentState, now: float,
                   profile: AgentProfile) -> Slot | None:
        done = set(completed)
        for slot in self.slots:
            if done & set(slot.ids):
                continue  # 這個時段已參加過其中一個
            open_acts = [a for a in self._open_activities(slot, state, now) if self._allowed(profile, a.id)]
            if not open_acts:
                continue  # 已結束（錯過），或都指派給別的小隊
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
        goal = self.goal_bonus if (activity_id in profile.goals or (topic and topic in profile.goals)) else 0.0
        return pref + goal - self.wait_penalty * wait / patience

    def _choose(self, profile, state, observation, slot: Slot) -> tuple[str, str, dict]:
        if state.active_goal in slot.ids:
            return state.active_goal, "continue_goal", {}
        mine = [aid for aid in slot.ids if aid in self.assigned]
        if len(mine) == 1:
            return mine[0], "group_assignment", {"group_id": profile.attributes.get("group_id")}
        if len(slot.ids) == 1:
            return slot.ids[0], "only_option", {}
        group_target = state.beliefs.get("group_target")
        if profile.attributes.get("group_role") == "member" and group_target in slot.ids:
            return group_target, "follow_group", {"group_id": profile.attributes.get("group_id")}
        rng = _rng(self.seed, profile.agent_id, "choose", slot.start)
        scores = {aid: self._utility(profile, aid, observation) + self.choice_noise * rng.gauss(0, 1)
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
        over_patience = waited > patience
        # 必要活動不會因等候離開
        p_leave = 0.0 if target in self.required else _waiting_leave_probability(
            self.impatient_leave_scale, float(attrs.get("participation_willingness", 0.7)), waited, patience)
        roll = _rng(self.seed, profile.agent_id, "give_up", target).random()
        gives_up = roll < p_leave
        trace = {"waited_min": round(waited, 2), "patience_min": patience}
        if not over_patience and not gives_up:
            return propose(ActionType.WAIT, "queuing", target, **trace, p_leave=round(p_leave, 4))

        # 換到等候較短的平行選項
        here = observation.perceived_waits.get(target, float("inf"))
        alts = {aid: observation.perceived_waits[aid] for aid in slot.ids
                if aid != target and aid in observation.perceived_waits}
        if alts:
            alt = min(alts, key=lambda k: (alts[k], k))
            if alts[alt] + self.switch_margin < here:
                return propose(ActionType.MOVE, "switch_queue", alt, **trace,
                               current_wait=here, alt_wait=alts[alt])
        # 詢問工作人員（每個活動最多一次）
        if over_patience and state.beliefs.get("asked_about") != target:
            ask_roll = _rng(self.seed, profile.agent_id, "ask", target).random()
            if ask_roll < float(attrs.get("info_seeking", 0.3)):
                return propose(ActionType.ASK, "impatient_ask", target, **trace, roll=round(ask_roll, 3))
        if target in self.required:
            return propose(ActionType.WAIT, "impatient_but_required", target, **trace)
        if gives_up:
            return propose(ActionType.LEAVE, "impatient_leave", target, **trace,
                           roll=round(roll, 3), p_leave=round(p_leave, 3))
        return propose(ActionType.WAIT, "impatient_but_staying", target, **trace, p_leave=round(p_leave, 4))
