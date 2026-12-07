"""簡易模擬迴圈（sandbox）：讓所有 agent 一起走完一整場活動，驗證整體行為。

這不是 WorldEngine，也不取代它。它是依 docs/AGENTS.md 第 7 節「與引擎的約定」
寫的最小可運作世界，用途有二：
1. 抓出單元測試抓不到的問題（例如大家同時擠向同一處、狀態卡住、某條規則從沒觸發）。
2. 給負責 WorldEngine 的組員一份參考：照這樣更新 AgentState，policy 就會正常運作。

    python -m app.agents.sandbox --config campus_open_day --seed 1

簡化假設（都可以在建構子調整）
------------------------------
- 每 dt 分鐘一個 tick，所有 agent 都看得到全場的等候時間（沒有局部資訊）。
- 活動分兩種：
    service（預設為必要活動，例如報到）：排隊，由站在該處 ATTENDING 的工作人員服務，
        每人每分鐘服務 1 / service_time_mean_min 位。預設在預定結束後、隊伍清空才關閉
        （最多延長 max_service_extension_min），所以後面依賴它的活動會跟著延後。
    session（其他）：排隊等開始；開始時依座位數入場，額滿的人繼續排；結束時完成。
- 活動在「預定時間 + delays」到了、且所有 depends_on 都結束後才開始；
  session 的結束時間會加上在場講者的 talk_overrun_min。
- 不考慮 resources 的互斥容量（demo 的教學引擎才處理那部分）。
- 移動時間 = travel_distance_m ÷ 步速。
- 簡易總控：隊長的 backup / dispatch 請求會派一整隊過去（同一隊有冷卻時間）；
  遲到者的補報到請求（late_required）預設直接受理。
- 前置時間：Observation.sim_time_min 不能是負數，但參與者可能比第一個活動提早到。
  所以內部把整個議程往後平移 lead_in_min（預設 45 分），時鐘從 0 開始；
  報告中的時間都已換算回原本議程的時間（可能是負數，代表第一個活動開始前）。
"""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

from pydantic import BaseModel, Field

from app.agents.agenda import (
    ATTENDING, FINISHED, IDLE, LEFT, MOVING, PENDING, QUEUING, RESTING, RUNNING, build_slots,
)
from app.agents.population_config import PopulationConfig
from app.agents.runtime import AgentRuntime
from app.contracts.schemas import (
    ActionProposal, ActionType, AgentProfile, AgentState, EventSimIR, Observation,
)
from app.simulation.action_validator import ActionValidationContext, ActionValidator

SERVICE, SESSION = "service", "session"
FULL_SESSION_WAIT_MIN = 30.0   # session 額滿時回報給 agent 的感知等候
NO_STAFF_SERVICE_MIN = 5.0     # service 沒有工作人員時，每人估計等候分鐘數
STUCK_AFTER_MIN = 60.0         # 同一狀態、同一理由超過這麼久視為卡住


@dataclass
class _Activity:
    id: str
    kind: str
    planned_start: float
    duration: float
    depends_on: list[str]
    delay: float = 0.0
    seats: int | None = None
    phase: str = PENDING
    start: float | None = None
    end: float | None = None
    queue: list[str] = field(default_factory=list)
    attendees: set[str] = field(default_factory=set)
    credit: float = 0.0
    # 統計
    attendance: int = 0
    max_queue: int = 0
    max_overflow: int = 0
    waits: list[float] = field(default_factory=list)
    overrun: float = 0.0


class ActivityReport(BaseModel):
    kind: str
    planned_start_min: float
    planned_end_min: float
    actual_start_min: float | None
    actual_end_min: float | None
    start_delay_min: float | None
    attendance: int
    max_queue: int
    max_overflow: int = Field(description="session 額滿時最多有幾人排不進去")
    mean_service_wait_min: float | None
    speaker_overrun_min: float


class SandboxResult(BaseModel):
    config: str
    seed: int
    start_min: float
    end_min: float
    agents: dict[str, int]                       # 各行為的人數
    activities: dict[str, ActivityReport]
    participants: dict[str, Any]
    staff: dict[str, Any]
    action_counts: dict[str, int]                # "行為/行動/理由" → 次數
    timeline: list[dict[str, Any]]               # 每 10 分鐘的快照
    warnings: list[str]

    def summary(self) -> str:
        lines = [f"設定 {self.config}，seed {self.seed}，模擬 {self.start_min:g}–{self.end_min:g} 分"]
        lines.append("人數：" + "、".join(f"{k} {v}" for k, v in self.agents.items()))
        lines.append("活動（預定 → 實際）：")
        for aid, a in self.activities.items():
            actual = (f"{a.actual_start_min:g}–{a.actual_end_min:g}"
                      if a.actual_start_min is not None and a.actual_end_min is not None else "未完成")
            extra = f"，平均排隊 {a.mean_service_wait_min:.1f} 分" if a.mean_service_wait_min is not None else ""
            lines.append(f"  {aid:<12} {a.planned_start_min:g}–{a.planned_end_min:g} → {actual}"
                         f"，{a.attendance} 人，最長隊伍 {a.max_queue}{extra}")
        p = self.participants
        lines.append(f"參與者：{p['total']} 人，完成必要活動 {p['completed_required']} 人，"
                     f"平均參加 {p['mean_activities']:.2f} 個活動")
        lines.append(f"  詢問 {p['asks']}，休息 {p['rests']} 次")
        lines.append("  離開原因：" + "、".join(f"{k} {v}" for k, v in p["leave_reasons"].items()))
        if p.get("by_segment"):
            for seg, s in p["by_segment"].items():
                lines.append(f"  [{seg}] {s['total']} 人，平均參加 {s['mean_activities']:.2f} 個，"
                             f"提早離開 {s['left_early']} 人")
        s = self.staff
        lines.append(f"工作人員：求助 {s['asks']}，派遣 {s['dispatches']} 次，休息 {s['rests']} 次")
        lines.append("警告：" + ("無" if not self.warnings else ""))
        lines.extend(f"  - {w}" for w in self.warnings)
        return "\n".join(lines)


class Sandbox:
    def __init__(
        self,
        model: EventSimIR,
        config: PopulationConfig | str = "conference",
        seed: int = 0,
        lead_in_min: float = 45.0,
        seats: dict[str, int] | None = None,
        delays: dict[str, float] | None = None,
        service_activities: Iterable[str] | None = None,
        extend_service_until_empty: bool = True,
        max_service_extension_min: float = 60.0,
        travel_distance_m: float = 60.0,
        dt: float = 1.0,
        max_minutes: float | None = None,
        coordinator: bool = True,
        dispatch_cooldown_min: float = 15.0,
        grant_late_required: bool = True,
    ):
        if lead_in_min < 0:
            raise ValueError("lead_in_min 不可為負")
        # dt ≤ 0 時時間不會前進；NaN／無限大的 dt 或 max_minutes 也會讓迴圈失去正常的終止條件
        if not (math.isfinite(dt) and dt > 0):
            raise ValueError(f"dt 需為大於 0 的有限數值，收到 {dt!r}")
        if max_minutes is not None and not math.isfinite(max_minutes):
            raise ValueError(f"max_minutes 需為有限數值，收到 {max_minutes!r}")
        self.lead_in = lead_in_min
        # 議程整體往後平移，讓提早到的人也落在 sim_time_min ≥ 0
        model = model.model_copy(update={"activities": [
            a.model_copy(update={"planned_start_min": a.planned_start_min + lead_in_min})
            for a in model.activities]})
        self.model = model
        self.seed = seed
        self.runtime = AgentRuntime(model, config=config, seed=seed)
        self.config = self.runtime.config
        slots = build_slots(model.activities)
        if service_activities is None:  # 預設：議程第一個時段（與 ParticipantPolicy 的必要活動一致）
            service_activities = slots[0].ids if slots else []
        service = set(service_activities)
        seats, delays = seats or {}, delays or {}
        unknown = (set(seats) | set(delays) | service) - {a.id for a in model.activities}
        if unknown:
            raise ValueError(f"seats / delays / service_activities 有未定義的活動：{sorted(unknown)}")
        self._service, self._seats, self._delays = service, dict(seats), dict(delays)
        self.acts = self._new_activities()
        self.order = [a.id for s in slots for a in s.activities]
        self.extend_service = extend_service_until_empty
        self.max_extension = max_service_extension_min
        self.distance = travel_distance_m
        self.dt = dt
        last_end = max((a.planned_start + a.duration + a.delay for a in self.acts.values()), default=0.0)
        self.max_minutes = max_minutes if max_minutes is not None else last_end + 120.0
        self.coordinator = coordinator
        self.cooldown = dispatch_cooldown_min
        self.grant_late = grant_late_required
        self.validator = ActionValidator()

    def _new_activities(self) -> dict[str, _Activity]:
        """全新的活動狀態（phase、queue、attendance、credit 與統計都歸零）。"""
        return {a.id: _Activity(a.id, SERVICE if a.id in self._service else SESSION,
                                a.planned_start_min, a.duration_min, list(a.depends_on),
                                delay=float(self._delays.get(a.id, 0.0)), seats=self._seats.get(a.id))
                for a in self.model.activities}

    # ================================================================== 執行
    def run(self, profiles: list[AgentProfile] | None = None) -> SandboxResult:
        """跑完一整場；可重複呼叫，每次都從全新的活動與 agent 狀態開始。

        profiles 為 None 時依 model.agents 產生人口；傳空清單代表沒有任何 agent。
        """
        self.acts = self._new_activities()
        if profiles is None:
            profiles = self.runtime.generate_population()
        self.profiles = {p.agent_id: p for p in profiles}
        self.states = {aid: AgentState(agent_id=aid) for aid in self.profiles}
        self.behavior = {aid: self.runtime.behaviors[self.runtime.role_of(p)] for aid, p in self.profiles.items()}
        self.arrive_at: dict[str, float] = {}
        self.inbox: dict[str, list[str]] = defaultdict(list)
        self.last_dispatch: dict[str, float] = {}
        self.groups: dict[str, list[str]] = defaultdict(list)
        self.teams: dict[str, list[str]] = defaultdict(list)
        for aid, p in self.profiles.items():
            if p.attributes.get("group_id") and p.attributes.get("group_size", 1) > 1:
                self.groups[p.attributes["group_id"]].append(aid)
            if self.behavior[aid] == "staff" and p.attributes.get("team_id"):
                self.teams[p.attributes["team_id"]].append(aid)
        self.action_counts: Counter[str] = Counter()
        self.leave_reasons: Counter[str] = Counter()
        self.asks: Counter[str] = Counter()
        self.dispatches = 0
        self.rests: Counter[str] = Counter()
        self.warnings: list[str] = []
        self.timeline: list[dict[str, Any]] = []
        self._last_sig: dict[str, tuple] = {}
        self._sig_since: dict[str, float] = {}
        self._stuck_reported: set[str] = set()

        start = 0.0
        t = start
        while t <= self.max_minutes:
            self._update_activities(t)
            self._serve(t)
            self._arrivals(t)
            waits = self._perceived_waits(t)
            for aid in sorted(self.states):
                if self.states[aid].status != LEFT:
                    self._step(aid, t, waits)
            if (t - start) % 10 == 0:
                self._snapshot(t)
            if all(s.status == LEFT for s in self.states.values()):
                break
            t += self.dt
        return self._result(start, t)

    # ================================================================== 世界更新
    def _phase_lists(self) -> tuple[list[str], list[str]]:
        started = [a for a in self.order if self.acts[a].phase in (RUNNING, FINISHED)]
        finished = [a for a in self.order if self.acts[a].phase == FINISHED]
        return started, finished

    def _update_activities(self, t: float) -> None:
        for aid in self.order:
            a = self.acts[aid]
            if a.phase == PENDING:
                deps_done = all(self.acts[d].phase == FINISHED for d in a.depends_on if d in self.acts)
                if deps_done and t >= a.planned_start + a.delay:
                    self._start(a, t)
            elif a.phase == RUNNING and t >= a.end:
                if a.kind == SERVICE and self.extend_service and a.queue \
                        and t < a.planned_start + a.delay + a.duration + self.max_extension:
                    continue  # 隊伍還沒清空，延後關閉
                self._finish(a, t)
        started, finished = self._phase_lists()
        for st in self.states.values():
            st.beliefs["started_activities"] = list(started)
            st.beliefs["finished_activities"] = list(finished)

    def _start(self, a: _Activity, t: float) -> None:
        a.phase, a.start = RUNNING, t
        if a.kind == SESSION:
            speakers = [aid for aid, st in self.states.items()
                        if self.behavior[aid] == "scheduled" and st.location == a.id and st.status != LEFT]
            a.overrun = max((float(self.profiles[s].attributes.get("talk_overrun_min", 0.0)) for s in speakers),
                            default=0.0)
            for aid in list(a.queue):
                self._try_seat(a, aid)
        a.end = t + a.duration + a.overrun

    def _finish(self, a: _Activity, t: float) -> None:
        a.phase, a.end = FINISHED, t
        for aid in list(a.attendees):
            st = self.states[aid]
            st.beliefs.setdefault("completed", []).append(a.id)
            st.status, st.active_goal = IDLE, None
        a.attendees.clear()
        for aid in list(a.queue):  # 沒排進去的人：留在原地，由 policy 決定下一步
            st = self.states[aid]
            st.status, st.active_goal = IDLE, None
            st.beliefs.pop("queue_since_min", None)
        a.queue.clear()
        for aid, st in self.states.items():  # 講者下台
            if self.behavior[aid] == "scheduled" and st.location == a.id and st.status == ATTENDING:
                st.status = IDLE

    def _try_seat(self, a: _Activity, aid: str) -> bool:
        if a.seats is not None and len(a.attendees) >= a.seats:
            return False
        if aid in a.queue:
            a.queue.remove(aid)
        a.attendees.add(aid)
        a.attendance += 1
        st = self.states[aid]
        st.status, st.active_goal = ATTENDING, a.id
        st.beliefs.pop("queue_since_min", None)
        return True

    def _serve(self, t: float) -> None:
        for a in self.acts.values():
            if a.kind != SERVICE or a.phase != RUNNING:
                continue
            rate = sum(self.dt / max(float(self.profiles[s].attributes.get("service_time_mean_min", 2.0)), 0.1)
                       for s in self._staff_at(a.id))
            a.credit += rate
            while a.credit >= 1.0 and a.queue:
                aid = a.queue.pop(0)
                st = self.states[aid]
                a.waits.append(t - float(st.beliefs.pop("queue_since_min", t)))
                st.beliefs.setdefault("completed", []).append(a.id)
                st.status, st.active_goal = IDLE, None
                a.attendance += 1
                a.credit -= 1.0
            if not a.queue:
                a.credit = min(a.credit, 1.0)

    def _staff_at(self, station: str) -> list[str]:
        return [aid for aid, st in self.states.items()
                if self.behavior[aid] == "staff" and st.status == ATTENDING and st.location == station]

    def _arrivals(self, t: float) -> None:
        for aid, when in list(self.arrive_at.items()):
            if when <= t:
                st = self.states[aid]
                st.location, st.status = st.active_goal, IDLE
                del self.arrive_at[aid]

    def _perceived_waits(self, t: float) -> dict[str, float]:
        waits: dict[str, float] = {}
        for a in self.acts.values():
            if a.phase == FINISHED:
                continue
            if a.kind == SERVICE:
                staff = self._staff_at(a.id)
                rate = sum(1.0 / max(float(self.profiles[s].attributes.get("service_time_mean_min", 2.0)), 0.1)
                           for s in staff)
                waits[a.id] = round(len(a.queue) / rate if rate > 0 else len(a.queue) * NO_STAFF_SERVICE_MIN, 2)
            elif a.phase == RUNNING and a.seats is not None and len(a.attendees) >= a.seats:
                waits[a.id] = FULL_SESSION_WAIT_MIN
            else:
                waits[a.id] = 0.0
            a.max_queue = max(a.max_queue, len(a.queue))
            if a.kind == SESSION and a.phase == RUNNING:
                a.max_overflow = max(a.max_overflow, len(a.queue))
        return waits

    # ================================================================== agent 決策
    def _step(self, aid: str, t: float, waits: dict[str, float]) -> None:
        st = self.states[aid]
        obs = Observation(agent_id=aid, sim_time_min=t, visible_areas=list(self.order),
                          perceived_waits=waits, messages=self.inbox.pop(aid, []))
        for msg in obs.messages:  # 依約定：收到 DISPATCH 後寫入 dispatched_to
            parts = msg.split()
            if len(parts) == 3 and parts[0].upper() == "DISPATCH":
                st.beliefs["dispatched_to"] = parts[2]
        action = self.runtime.decide(self.profiles[aid], st, obs)
        # 活動能不能排隊／參加由 sandbox 自己的世界規則判斷（排隊、補報到等），
        # 這裡只讓 validator 確認目的地是議程中的活動、身分與離場狀態正確。
        context = ActionValidationContext(
            available_resources=frozenset(r.id for r in self.model.resources),
            accessible_destinations=frozenset(self.order),
            task_preconditions={a: True for a in self.order})
        if not self.validator.validate(action, st, context):
            self._warn(f"{aid} 的行動被 ActionValidator 拒絕：{action.action_type}")
            return
        reason = action.payload.get("reason", "")
        self.action_counts[f"{self.behavior[aid]}/{action.action_type.value}/{reason}"] += 1
        self._watch_stuck(aid, t, st, reason)
        getattr(self, f"_do_{action.action_type.value.lower()}")(aid, t, action)

    def _watch_stuck(self, aid: str, t: float, st: AgentState, reason: str) -> None:
        sig = (st.status, st.location, st.active_goal, reason)
        if self._last_sig.get(aid) != sig:
            self._last_sig[aid], self._sig_since[aid] = sig, t
            return
        normal = st.status in (ATTENDING, RESTING) or reason in (
            "not_arrived", "before_call_time", "standby", "queuing", "impatient_but_required",
            "impatient_but_staying", "serving", "no_station")
        if not normal and t - self._sig_since[aid] >= STUCK_AFTER_MIN and aid not in self._stuck_reported:
            self._stuck_reported.add(aid)
            self._warn(f"{aid} 卡住：{STUCK_AFTER_MIN:g} 分鐘都是 {sig}")

    def _leave_spot(self, aid: str) -> None:
        """離開目前所在的隊伍或座位；空出座位時讓排隊的人入場。"""
        for a in self.acts.values():
            if aid in a.queue:
                a.queue.remove(aid)
            if aid in a.attendees:
                a.attendees.discard(aid)
                if a.phase == RUNNING and a.queue:
                    self._try_seat(a, a.queue[0])
        self.states[aid].beliefs.pop("queue_since_min", None)

    def _target(self, aid: str, action: ActionProposal) -> str | None:
        target = action.payload.get("target")
        if target not in self.acts:
            self._warn(f"{aid} 的 {action.action_type.value} 目標不存在：{target!r}")
            return None
        return target

    def _do_wait(self, aid, t, action) -> None:
        pass

    def _do_move(self, aid: str, t: float, action: ActionProposal) -> None:
        target = self._target(aid, action)
        if target is None:
            return
        st = self.states[aid]
        if action.payload.get("reason") == "dispatched":
            st.beliefs["dispatched_to"] = target
        if st.status == MOVING and st.active_goal == target:
            return  # 已經在路上
        self._leave_spot(aid)
        st.active_goal = target
        if st.location == target:
            st.status = IDLE
        else:
            speed = max(float(self.profiles[aid].attributes.get("walking_speed_mps", 1.3)), 0.1)
            st.status = MOVING
            self.arrive_at[aid] = t + max(self.dt, self.distance / speed / 60.0)
        self._tell_group(aid, target)

    def _do_join(self, aid: str, t: float, action: ActionProposal) -> None:
        target = self._target(aid, action)
        if target is None:
            return
        st, a = self.states[aid], self.acts[target]
        if st.location != target:
            self._warn(f"{aid} 不在 {target} 卻嘗試 JOIN")
            return
        if a.phase == FINISHED or aid in a.queue or aid in a.attendees:
            return
        self._tell_group(aid, target)
        if a.kind == SESSION and a.phase == RUNNING and self._try_seat(a, aid):
            return
        a.queue.append(aid)
        st.status, st.active_goal = QUEUING, target
        st.beliefs["queue_since_min"] = t

    def _do_attend(self, aid: str, t: float, action: ActionProposal) -> None:
        st = self.states[aid]
        if self.behavior[aid] == "participant":
            return  # 參與者的 ATTEND 只是「繼續參加」，入場由世界決定
        target = action.payload.get("target")
        if target is not None and st.location != target:
            self._warn(f"{aid} 不在 {target} 卻嘗試 ATTEND")
            return
        st.status = ATTENDING
        if target is not None:
            st.active_goal = target
        if self.behavior[aid] == "staff":
            st.beliefs.setdefault("on_duty_since_min", t)

    def _do_rest(self, aid: str, t: float, action: ActionProposal) -> None:
        st = self.states[aid]
        trace = action.payload.get("trace", {})
        if "until_min" not in trace:
            return  # 「休息中」的延續，不是新的休息
        self._leave_spot(aid)
        st.status = RESTING
        st.beliefs["rest_until"] = trace["until_min"]
        if "after_activity" in trace:
            st.beliefs["rest_after"] = trace["after_activity"]
        st.beliefs["rests_taken"] = int(st.beliefs.get("rests_taken", 0)) + 1
        if self.behavior[aid] == "staff":
            st.beliefs.pop("on_duty_since_min", None)
        self.rests[self.behavior[aid]] += 1

    def _do_leave(self, aid: str, t: float, action: ActionProposal) -> None:
        self._leave_spot(aid)
        self.arrive_at.pop(aid, None)
        st = self.states[aid]
        st.status, st.active_goal = LEFT, None
        self.leave_reasons[f"{self.behavior[aid]}:{action.payload.get('reason', '')}"] += 1

    def _do_ask(self, aid: str, t: float, action: ActionProposal) -> None:
        st = self.states[aid]
        target = action.payload.get("target")
        request = action.payload.get("trace", {}).get("request", "question")
        self.asks[f"{self.behavior[aid]}:{request}"] += 1
        if self.behavior[aid] == "staff":
            st.beliefs["escalated_about"] = target
            if self.coordinator and request in ("backup", "dispatch") and target in self.acts:
                self._dispatch(aid, request, target, t)
            return
        st.beliefs["asked_about"] = target
        if request == "late_required":
            st.beliefs["late_requested"] = target
            if self.grant_late and target in self.acts:  # 補報到：直接視為完成
                st.beliefs.setdefault("completed", []).append(target)

    def _dispatch(self, aid: str, request: str, station: str, t: float) -> None:
        own_team = self.profiles[aid].attributes.get("team_id")
        if request == "dispatch":       # 隊長建議支援別處：派自己這隊過去
            candidates = [own_team] if own_team else []
        else:                           # backup：從別隊找最閒的一隊
            waits = self._perceived_waits(t)
            def load(team: str) -> float:
                locs = [self.states[m].location for m in self.teams[team]]
                return max((waits.get(loc, 0.0) for loc in locs if loc), default=0.0)
            candidates = sorted((tm for tm in self.teams if tm != own_team), key=lambda tm: (load(tm), tm))
        for team in candidates:
            if t - self.last_dispatch.get(team, -math.inf) < self.cooldown:
                continue
            for member in self.teams[team]:
                self.inbox[member].append(f"DISPATCH {team} {station}")
            self.last_dispatch[team] = t
            self.dispatches += 1
            return

    def _tell_group(self, aid: str, target: str) -> None:
        p = self.profiles[aid].attributes
        if p.get("group_role") == "leader":
            for member in self.groups.get(p.get("group_id"), []):
                if member != aid:
                    self.states[member].beliefs["group_target"] = target

    # ================================================================== 報告
    def _warn(self, msg: str) -> None:
        if msg not in self.warnings and len(self.warnings) < 50:
            self.warnings.append(msg)

    def _snapshot(self, t: float) -> None:
        status = Counter(st.status for st in self.states.values())
        self.timeline.append({
            "t": t - self.lead_in,
            "status": dict(status),
            "queues": {a.id: len(a.queue) for a in self.acts.values() if a.queue},
            "attending": {a.id: len(a.attendees) for a in self.acts.values() if a.attendees},
            "phase": {a.id: a.phase for a in self.acts.values()},
        })

    def _result(self, start: float, end: float) -> SandboxResult:
        required = {a.id for a in self.acts.values() if a.kind == SERVICE}
        participants = [aid for aid, b in self.behavior.items() if b == "participant"]
        n_done = lambda aid: len([c for c in self.states[aid].beliefs.get("completed", []) if c in self.acts])
        early = lambda aid: self.states[aid].status == LEFT and n_done(aid) < len(build_slots(self.model.activities))

        for aid in participants:  # 不變量：沒完成必要活動就進了 session
            done = self.states[aid].beliefs.get("completed", [])
            for i, c in enumerate(done):
                if self.acts.get(c) and self.acts[c].kind == SESSION and not required & set(done[:i]):
                    self._warn(f"{aid} 沒有完成必要活動就參加了 {c}")
                    break
        for a in self.acts.values():
            if a.phase != FINISHED:
                self._warn(f"活動 {a.id} 在模擬結束時還沒結束（{a.phase}）")
        still = [aid for aid, st in self.states.items() if st.status != LEFT]
        if still:
            self._warn(f"模擬結束時還有 {len(still)} 人沒離開，例如 {still[:3]}")

        by_segment: dict[str, dict[str, Any]] = {}
        segs = defaultdict(list)
        for aid in participants:
            seg = self.profiles[aid].attributes.get("segment")
            if seg:
                segs[seg].append(aid)
        for seg, ids in sorted(segs.items()):
            by_segment[seg] = {"total": len(ids),
                               "mean_activities": sum(map(n_done, ids)) / len(ids),
                               "left_early": sum(map(early, ids))}

        activities = {}
        off = self.lead_in  # 換算回原本議程的時間
        for aid in self.order:
            a = self.acts[aid]
            activities[aid] = ActivityReport(
                kind=a.kind, planned_start_min=a.planned_start - off,
                planned_end_min=a.planned_start + a.duration - off,
                actual_start_min=None if a.start is None else a.start - off,
                actual_end_min=a.end - off if a.phase == FINISHED else None,
                start_delay_min=None if a.start is None else a.start - a.planned_start,
                attendance=a.attendance, max_queue=a.max_queue, max_overflow=a.max_overflow,
                mean_service_wait_min=(sum(a.waits) / len(a.waits)) if a.waits else None,
                speaker_overrun_min=a.overrun)
        return SandboxResult(
            config=self.config.name, seed=self.seed, start_min=start - off, end_min=end - off,
            agents=dict(Counter(self.behavior.values())),
            activities=activities,
            participants={
                "total": len(participants),
                "completed_required": sum(1 for aid in participants
                                          if required <= set(self.states[aid].beliefs.get("completed", []))),
                "mean_activities": (sum(map(n_done, participants)) / len(participants)) if participants else 0.0,
                "leave_reasons": dict(sorted(Counter(
                    r.split(":", 1)[1] for r in self.leave_reasons.elements() if r.startswith("participant:")
                ).items(), key=lambda kv: -kv[1])),
                "by_segment": by_segment,
                "asks": {k.split(":", 1)[1]: v for k, v in self.asks.items() if k.startswith("participant:")},
                "rests": self.rests.get("participant", 0),
            },
            staff={"asks": {k.split(":", 1)[1]: v for k, v in self.asks.items() if k.startswith("staff:")},
                   "dispatches": self.dispatches, "rests": self.rests.get("staff", 0),
                   "leave_reasons": {k.split(":", 1)[1]: v for k, v in self.leave_reasons.items()
                                     if not k.startswith("participant:")}},
            action_counts=dict(sorted(self.action_counts.items())),
            timeline=self.timeline,
            warnings=self.warnings,
        )


def main(argv: list[str] | None = None) -> None:
    from app.simulation.examples import demo_model

    parser = argparse.ArgumentParser(description="用 demo 活動跑一次簡易模擬")
    parser.add_argument("--config", default="conference", help="preset 名稱或 JSON 設定檔")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--json", action="store_true", help="輸出完整 JSON")
    args = parser.parse_args(argv)
    result = Sandbox(demo_model(), config=args.config, seed=args.seed).run()
    print(result.model_dump_json(indent=2) if args.json else result.summary())


if __name__ == "__main__":
    main()
