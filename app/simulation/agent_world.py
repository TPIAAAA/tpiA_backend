"""Agent 世界：讓所有 Agent 逐分鐘跟著活動行動。

每個 tick：更新活動（開始／結束）→ 服務台服務排隊的人 → 移動抵達 →
每位 Agent 做 Observation → AgentRuntime.decide() → ActionValidator → 套用行動。
狀態更新遵守 docs/AGENTS.md 第 7 節；只有這裡可以修改 AgentState。

兩種排程模式（schedule）
------------------------
engine（預設，ADR-008）：活動實際時間由 WorldEngine 決定（含資源互斥容量），Agent 不影響活動時間。
    服務台隊伍沒排完，活動照樣結束，還在排的人改走「補報到」。
agents：活動時間由世界本身決定，Agent 會影響活動時間（雙向）：
    - 活動在預定時間到了、所有 depends_on 都結束、資源有空時才開始（與 WorldEngine 規則相同）；
    - 服務台活動要等隊伍清空才結束（最多延長 max_service_extension_min）；
    - session 開始時在場講者的 talk_overrun_min 會加到活動長度。

兩種模式共用的規則（原本在 app/agents/sandbox.py，已整合進來）
--------------------------------------------------------------
- 前置時間：Observation.sim_time_min 不能是負數，但參與者可能比第一個活動提早到。
  內部把整個議程往後平移 lead_in_min，時鐘從 0 開始；結果中的時間都已換算回原本議程的時間。
- 服務台活動（service，預設為有工作人員時的第一個時段，例如報到）：排隊，由站在該處
  ATTENDING 的工作人員服務，每人每 tick 服務 tick / service_time_mean_min 位。
- 其他活動（session）：排隊等開始；開始時依座位數（seats）入場，額滿的人繼續排，有人離開就遞補。
- 總控：工作人員隊長的 backup / dispatch 請求會以 DISPATCH 訊息派一整隊過去（同一隊有冷卻時間）；
  遲到者的補報到請求（late_required）預設直接受理。
- 沒有空間：地點就是活動 id，任兩地距離固定（travel_distance_m ÷ 步速）。
- 所有人都看得到全場的等候時間（沒有局部資訊）。

    python -m app.simulation.agent_world --seed 42
    python -m app.simulation.agent_world --seed 42 --schedule agents
"""
from __future__ import annotations

import argparse
import copy
import math
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from app.agents.agenda import (
    ATTENDING, FINISHED, IDLE, LEFT, MOVING, PENDING, QUEUING, RESTING, RUNNING, build_slots,
)
from app.agents.runtime import AgentRuntime
from app.agents.scheduled_policy import ScheduledRolePolicy
from app.contracts.schemas import (
    ActionProposal, ActionType, AgentProfile, AgentState, EventLog, EventSimIR, Observation,
    SimulationResult,
)
from app.simulation.action_validator import ActionValidationContext, ActionValidator
from app.simulation.engine import WorldEngine, effective_duration

ENGINE, AGENTS = "engine", "agents"
SERVICE, SESSION = "service", "session"
DEFAULT_SPEED_MPS = 1.34
DEFAULT_SERVICE_TIME_MIN = 2.0
FULL_SESSION_WAIT_MIN = 30.0   # session 額滿時回報給 Agent 的感知等候
NO_STAFF_SERVICE_MIN = 5.0     # 服務台沒有工作人員時，每人估計等候分鐘數
EPS = 1e-9


@dataclass(frozen=True)
class AgentEvent:
    sequence: int
    sim_time_min: float                      # 原本議程的時間；提早到的人可能是負數
    agent_id: str
    action: str
    target: str | None
    reason: str | None
    accepted: bool


@dataclass(frozen=True)
class ActivityStats:
    kind: str                                # service／session
    attendance: int                          # 被服務或入座的人數
    max_queue: int
    max_overflow: int                        # session 進行中額滿、排不進去的最多人數
    mean_service_wait_min: float | None      # 服務台平均排隊時間
    speaker_overrun_min: float               # 只有 schedule="agents" 會延長活動


@dataclass
class AgentWorldResult:
    activities: SimulationResult             # 活動實際時間（原本議程的時間）
    events: list[AgentEvent]                 # 只記行動改變的時刻，不記每分鐘重複的 WAIT／ATTEND
    states: dict[str, AgentState]            # beliefs 裡的時間是內部時鐘（原本時間 + lead_in_min）
    joined: dict[str, int]                   # 參與者真正參加到（入座或被服務）的人數
    completed: dict[str, int]                # 參加到活動結束（或被服務完）的人數
    leave_reasons: dict[str, int]
    rejected: dict[str, int]                 # 被拒絕的行動類型（每次都算）
    activity_stats: dict[str, ActivityStats] = field(default_factory=dict)
    late_granted: dict[str, int] = field(default_factory=dict)   # 受理補辦的必要活動
    dispatches: int = 0
    lead_in_min: float = 0.0
    warnings: list[str] = field(default_factory=list)
    note: str = "Agent 不影響活動時間；參數未校準，僅為模型條件下的結果。"


@dataclass
class _Agent:
    profile: AgentProfile
    state: AgentState
    behavior: str
    arrive_at: float = 0.0                   # MOVING 時的抵達時間
    last: tuple | None = None
    joined: set[str] = field(default_factory=set)

    @property
    def is_participant(self) -> bool:
        return self.behavior == "participant"


@dataclass
class _Activity:
    id: str
    kind: str
    planned_start: float                     # 內部時鐘
    duration: float
    depends_on: list[str]
    resource_id: str | None
    seats: int | None
    fixed_start: float | None = None         # engine 模式：WorldEngine 的實際時間（內部時鐘）
    fixed_end: float | None = None
    phase: str = PENDING
    start: float | None = None
    end: float | None = None                 # RUNNING 時為預計結束，FINISHED 時為實際結束
    queue: list[str] = field(default_factory=list)
    attendees: set[str] = field(default_factory=set)
    credit: float = 0.0
    attendance: int = 0
    max_queue: int = 0
    max_overflow: int = 0
    waits: list[float] = field(default_factory=list)
    overrun: float = 0.0
    min_duration: float | None = None        # 可壓縮的活動（休息）晚開始時最短的時長


def _shifted(model: EventSimIR, lead: float) -> EventSimIR:
    if not lead:
        return model
    return model.model_copy(update={"activities": [
        a.model_copy(update={"planned_start_min": a.planned_start_min + lead}) for a in model.activities]})


def _runtime_for(runtime: Any, model: EventSimIR, lead: float) -> Any:
    """policy 依預定時間判斷，所以時鐘平移時要用平移後的議程重建 runtime。"""
    if not lead:
        return runtime
    if not isinstance(runtime, AgentRuntime):
        raise ValueError("自訂 runtime 不支援前置時間；請傳 lead_in_min=0")
    config = runtime.config
    shifts = {role: {"behavior_params": {"shift_end_min": spec.behavior_params["shift_end_min"] + lead}}
              for role, spec in config.roles.items() if "shift_end_min" in spec.behavior_params}
    if shifts:
        config = config.with_overrides({"roles": shifts}, name=config.name)
    return AgentRuntime(model, config=config, seed=runtime.seed)


def _speakers_skip(runtime: Any, service: set[str]) -> Any:
    """排程型角色（講者）預設的輪流分配不包含服務台活動；回傳副本，不修改傳入的 runtime。"""
    if not service or not isinstance(runtime, AgentRuntime):
        return runtime
    policies = {k: p.without(service) if isinstance(p, ScheduledRolePolicy) else p
                for k, p in runtime._policies.items()}
    if all(policies[k] is runtime._policies[k] for k in policies):
        return runtime
    clone = copy.copy(runtime)
    clone._policies = policies
    return clone


def auto_lead_in(model: EventSimIR, profiles: Iterable[AgentProfile], tick_min: float = 1.0) -> float:
    """讓最早到的人也落在 sim_time_min ≥ 0 所需的前置時間（取 tick 的整數倍）。"""
    slots = build_slots(model.activities)
    first = slots[0].start if slots else 0.0
    earliest = first
    for p in profiles:
        a = p.attributes
        if "arrival_offset_min" in a:
            earliest = min(earliest, first + float(a["arrival_offset_min"]))
        if "arrive_before_min" in a:
            earliest = min(earliest, first - float(a["arrive_before_min"]))
    return math.ceil(max(0.0, -earliest) / tick_min - EPS) * tick_min


class AgentWorld:
    def __init__(self, model: EventSimIR, runtime: AgentRuntime | None = None, tick_min: float = 1.0,
                 travel_distance_m: float = 100.0, horizon_after_min: float = 60.0, *,
                 schedule: str = ENGINE, lead_in_min: float | None = None,
                 seats: dict[str, int] | None = None, service_activities: Iterable[str] | None = None,
                 max_service_extension_min: float = 60.0, coordinator: bool = True,
                 dispatch_cooldown_min: float = 15.0, grant_late_required: bool = True):
        """lead_in_min 省略時依人口自動計算（見 auto_lead_in）；
        service_activities 省略時：人口中有工作人員才把第一個時段當服務台，否則沒有服務台。"""
        numbers = (tick_min, travel_distance_m, horizon_after_min, max_service_extension_min, dispatch_cooldown_min)
        if not all(math.isfinite(x) for x in numbers) or tick_min <= 0 or min(numbers[1:]) < 0:
            raise ValueError("tick_min 必須大於 0，距離、horizon、延長與冷卻時間不可為負且須為有限數值")
        if schedule not in (ENGINE, AGENTS):
            raise ValueError(f"schedule 必須是 {ENGINE!r} 或 {AGENTS!r}")
        if lead_in_min is not None and not (math.isfinite(lead_in_min) and lead_in_min >= 0):
            raise ValueError("lead_in_min 不可為負且須為有限數值")
        ids = {a.id for a in model.activities}
        seats = dict(seats or {})
        service = None if service_activities is None else set(service_activities)
        unknown = (set(seats) | (service or set())) - ids
        if unknown:
            raise ValueError(f"seats／service_activities 有未定義的活動：{sorted(unknown)}")
        if any(n < 0 for n in seats.values()):
            raise ValueError("seats 不可為負")
        self.model = model
        self.runtime = runtime or AgentRuntime(model)
        self.tick = tick_min
        self.distance = travel_distance_m
        self.horizon_after = horizon_after_min
        self.schedule = schedule
        self.lead_in = lead_in_min
        self.seats = seats
        self.service = service
        self.max_extension = max_service_extension_min
        self.coordinator = coordinator
        self.cooldown = dispatch_cooldown_min
        self.grant_late = grant_late_required
        self.validator = ActionValidator()

    # ================================================================== 執行
    def run(self, profiles: list[AgentProfile] | None = None, seed: int = 42) -> AgentWorldResult:
        """profiles 省略時由 runtime 依 model.agents 產生；seed 用於人口與活動引擎。可重複呼叫。"""
        profiles = self.runtime.generate_population(seed) if profiles is None else profiles
        if len({p.agent_id for p in profiles}) != len(profiles):
            raise ValueError("agent_id 重複")
        lead = auto_lead_in(self.model, profiles, self.tick) if self.lead_in is None else self.lead_in
        self.lead = lead
        model = _shifted(self.model, lead)
        runtime = _runtime_for(self.runtime, model, lead)
        self.rt = runtime

        engine_result = WorldEngine().run(self.model, seed=seed)
        self.agents = {p.agent_id: _Agent(p, AgentState(agent_id=p.agent_id),
                                          runtime.behaviors[runtime.role_of(p)]) for p in profiles}
        has_staff = any(a.behavior == "staff" for a in self.agents.values())
        slots = build_slots(model.activities)
        service = self.service if self.service is not None else (set(slots[0].ids) if slots and has_staff else set())
        runtime = self.rt = _speakers_skip(runtime, service)
        self.order = [a.id for a in model.activities]          # IR 順序：與 WorldEngine 分配資源的順序相同
        self.capacity = {r.id: r.capacity for r in model.resources}
        self.used = Counter()
        self.acts = {a.id: _Activity(a.id, SERVICE if a.id in service else SESSION, a.planned_start_min,
                                     a.duration_min, list(a.depends_on), a.resource_id, self.seats.get(a.id),
                                     min_duration=a.min_duration_min)
                     for a in model.activities}
        if self.schedule == ENGINE:
            for e in engine_result.events:
                act = self.acts[e.activity_id]
                if e.event_type == "ACTIVITY_STARTED":
                    act.fixed_start = e.sim_time_min + lead
                else:
                    act.fixed_end = e.sim_time_min + lead

        self.groups: dict[str, list[_Agent]] = {}
        self.teams: dict[str, list[_Agent]] = {}
        for a in self.agents.values():
            group = a.profile.attributes.get("group_id")
            if group:
                self.groups.setdefault(group, []).append(a)
            team = a.profile.attributes.get("team_id")
            if a.behavior == "staff" and team:
                self.teams.setdefault(team, []).append(a)
        self.inbox: dict[str, list[str]] = {}
        self.last_dispatch: dict[str, float] = {}
        self.events: list[AgentEvent] = []
        self.logs: list[EventLog] = []
        self.warnings: list[str] = []
        self.joined, self.completed, self.leaving, self.rejected = Counter(), Counter(), Counter(), Counter()
        self.late_granted = Counter()
        self.dispatches = 0
        self.waits: dict[str, float] = {}

        if self.schedule == ENGINE:
            limit = lead + engine_result.makespan_min + self.horizon_after
        else:
            n_service = sum(a.kind == SERVICE for a in self.acts.values())
            # 每場 session 最多延長「在場講者中最大的 talk_overrun_min」；沒算進來會在議程跑完前停止
            n_session = len(self.acts) - n_service
            overrun = max((float(a.profile.attributes.get("talk_overrun_min", 0.0) or 0.0)
                           for a in self.agents.values() if a.behavior == "scheduled"), default=0.0)
            limit = (lead + engine_result.makespan_min + self.horizon_after + self.max_extension * n_service
                     + overrun * n_session + 120.0)
        steps = math.ceil(limit / self.tick - EPS)
        for step in range(steps + 1):
            if self._step(step * self.tick):
                break
        return self._result(engine_result, seed)

    # ================================================================== 每個 tick
    def _step(self, now: float) -> bool:
        """回傳是否所有人都離場且活動都結束。"""
        self._update_activities(now)
        self._serve(now)
        started = [i for i in self.order if self.acts[i].phase != PENDING]
        finished = [i for i in self.order if self.acts[i].phase == FINISHED]
        is_open = frozenset(i for i in self.order if self.acts[i].phase != FINISHED)
        for agent in self.agents.values():
            self._world_update(agent, now, started, finished)
        context = ActionValidationContext(available_resources=frozenset(self.capacity),
                                          accessible_destinations=is_open,
                                          task_preconditions={i: i in is_open for i in self.order})
        self.waits = self._perceived_waits(now)

        for agent in self.agents.values():
            if agent.state.status in (LEFT, MOVING):
                continue
            aid = agent.profile.agent_id
            messages = self.inbox.pop(aid, [])
            for msg in messages:  # 依約定：收到 DISPATCH 後寫入 dispatched_to
                parts = msg.split()
                if len(parts) == 3 and parts[0].upper() == "DISPATCH":
                    agent.state.beliefs["dispatched_to"] = parts[2]
            proposal = self.rt.decide(
                agent.profile, agent.state.model_copy(deep=True),
                Observation(agent_id=aid, sim_time_min=now, perceived_waits=dict(self.waits),
                            visible_areas=sorted(is_open), messages=messages))
            accepted = self.validator.validate(proposal, agent.state, context)
            self._log(agent, proposal, accepted, now)
            if accepted:
                self._apply(agent, proposal, now)
            else:
                self.rejected[proposal.action_type.value] += 1
        return not is_open and all(a.state.status == LEFT for a in self.agents.values())

    def _world_update(self, agent: _Agent, now: float, started: list[str], finished: list[str]) -> None:
        s = agent.state
        if s.status == LEFT:
            return
        s.beliefs["started_activities"], s.beliefs["finished_activities"] = list(started), list(finished)
        if s.status == MOVING and agent.arrive_at <= now + EPS:
            s.location, s.status = s.active_goal, IDLE

    # ================================================================== 活動
    def _update_activities(self, now: float) -> None:
        changed = True
        while changed:  # 結束會釋放資源、完成依賴，同一 tick 內可能讓別的活動開始（或很短的活動直接結束）
            changed = False
            for aid in self.order:
                a = self.acts[aid]
                if a.phase == RUNNING and self._should_finish(a, now):
                    self._finish(a, now)
                    changed = True
            for aid in self.order:
                a = self.acts[aid]
                if a.phase == PENDING and self._can_start(a, now):
                    self._start(a, now)
                    changed = True

    def _can_start(self, a: _Activity, now: float) -> bool:
        if self.schedule == ENGINE:
            return a.fixed_start is not None and a.fixed_start <= now + EPS
        if a.planned_start > now + EPS or any(self.acts[d].phase != FINISHED for d in a.depends_on):
            return False
        return not a.resource_id or self.used[a.resource_id] < self.capacity[a.resource_id]

    def _should_finish(self, a: _Activity, now: float) -> bool:
        if self.schedule == ENGINE:
            return a.fixed_end is not None and a.fixed_end <= now + EPS
        if a.end > now + EPS:
            return False
        if a.kind == SERVICE and a.queue and now < a.start + a.duration + self.max_extension - EPS:
            return False  # 隊伍還沒清空，延後結束
        return True

    def _start(self, a: _Activity, now: float) -> None:
        a.phase = RUNNING
        a.start = a.fixed_start if self.schedule == ENGINE else now
        if a.resource_id:
            self.used[a.resource_id] += 1
        if a.kind == SESSION:
            if self.schedule == AGENTS:
                speakers = [x for x in self.agents.values() if x.behavior == "scheduled"
                            and x.state.location == a.id and x.state.status != LEFT]
                a.overrun = max((float(x.profile.attributes.get("talk_overrun_min", 0.0)) for x in speakers),
                                default=0.0)
            for aid in list(a.queue):
                self._try_seat(a, aid)
        if self.schedule == AGENTS:  # 和 WorldEngine 相同：晚開始的休息會縮短
            a.duration = effective_duration(a.duration, a.min_duration, a.start - a.planned_start)
        a.end = a.fixed_end if self.schedule == ENGINE else a.start + a.duration + a.overrun
        self._log_activity("ACTIVITY_STARTED", a, a.start)

    def _finish(self, a: _Activity, now: float) -> None:
        a.phase = FINISHED
        if self.schedule == AGENTS:
            a.end = now
        if a.resource_id:
            self.used[a.resource_id] -= 1
        for aid in sorted(a.attendees):
            s = self.agents[aid].state
            s.beliefs.setdefault("completed", []).append(a.id)
            self.completed[a.id] += 1
            s.status, s.active_goal = IDLE, None
        a.attendees.clear()
        for aid in a.queue:  # 沒排進去的人：留在原地，由 policy 決定下一步（例如請求補辦）
            s = self.agents[aid].state
            s.status, s.active_goal = IDLE, None
            s.beliefs.pop("queue_since_min", None)
        a.queue.clear()
        for x in self.agents.values():  # 工作人員、講者：所在活動結束後回到 IDLE
            if not x.is_participant and x.state.status == ATTENDING and x.state.active_goal == a.id:
                x.state.status, x.state.active_goal = IDLE, None
        self._log_activity("ACTIVITY_FINISHED", a, a.end)

    def _try_seat(self, a: _Activity, aid: str) -> bool:
        if a.seats is not None and len(a.attendees) >= a.seats:
            return False
        if aid in a.queue:
            a.queue.remove(aid)
        a.attendees.add(aid)
        a.attendance += 1
        agent = self.agents[aid]
        agent.state.status, agent.state.active_goal = ATTENDING, a.id
        agent.state.beliefs.pop("queue_since_min", None)
        self._join(agent, a.id)
        return True

    def _service_rate(self, a: _Activity) -> float:
        """每分鐘可服務幾位：在場 ATTENDING 的工作人員各 1 / service_time_mean_min。"""
        return sum(1.0 / max(float(x.profile.attributes.get("service_time_mean_min", DEFAULT_SERVICE_TIME_MIN)), 0.1)
                   for x in self.agents.values()
                   if x.behavior == "staff" and x.state.status == ATTENDING and x.state.location == a.id)

    def _serve(self, now: float) -> None:
        for a in self.acts.values():
            if a.kind != SERVICE or a.phase != RUNNING:
                continue
            a.credit += self._service_rate(a) * self.tick
            while a.credit >= 1.0 and a.queue:
                aid = a.queue.pop(0)
                agent = self.agents[aid]
                s = agent.state
                a.waits.append(now - float(s.beliefs.pop("queue_since_min", now)))
                s.beliefs.setdefault("completed", []).append(a.id)
                s.status, s.active_goal = IDLE, None
                a.attendance += 1
                self._join(agent, a.id)
                self.completed[a.id] += 1
                a.credit -= 1.0
            if not a.queue:
                a.credit = min(a.credit, 1.0)

    def _perceived_waits(self, now: float) -> dict[str, float]:
        waits: dict[str, float] = {}
        for a in self.acts.values():
            if a.phase == FINISHED:
                continue
            a.max_queue = max(a.max_queue, len(a.queue))
            if a.kind == SERVICE:
                rate = self._service_rate(a)
                waits[a.id] = round(len(a.queue) / rate if rate > 0 else len(a.queue) * NO_STAFF_SERVICE_MIN, 2)
            elif a.phase == RUNNING:
                a.max_overflow = max(a.max_overflow, len(a.queue))
                full = a.seats is not None and len(a.attendees) >= a.seats
                waits[a.id] = FULL_SESSION_WAIT_MIN if full else 0.0
            elif now > a.planned_start + EPS:
                # 只根據預定時間與「還沒開始」這個可觀察的事實，不洩漏未來的實際開始時間
                waits[a.id] = round(now - a.planned_start, 2)
        return waits

    # ================================================================== 行動
    def _join(self, agent: _Agent, activity_id: str) -> None:
        if agent.is_participant and activity_id not in agent.joined:
            agent.joined.add(activity_id)
            self.joined[activity_id] += 1

    def _leave_spot(self, agent: _Agent) -> None:
        """離開目前所在的隊伍或座位；空出座位時讓排隊的人入場。"""
        aid = agent.profile.agent_id
        for a in self.acts.values():
            if aid in a.queue:
                a.queue.remove(aid)
            if aid in a.attendees:
                a.attendees.discard(aid)
                if a.phase == RUNNING and a.queue:
                    self._try_seat(a, a.queue[0])
        agent.state.beliefs.pop("queue_since_min", None)

    def _apply(self, agent: _Agent, proposal: ActionProposal, now: float) -> None:
        s, payload = agent.state, proposal.payload
        target, trace = payload.get("target"), payload.get("trace", {})
        kind = proposal.action_type
        if kind == ActionType.MOVE:
            self._leave_spot(agent)
            if payload.get("reason") == "dispatched":
                s.beliefs["dispatched_to"] = target
            speed = max(float(agent.profile.attributes.get("walking_speed_mps", DEFAULT_SPEED_MPS)), 0.1)
            agent.arrive_at = now + self.distance / speed / 60.0
            s.status, s.active_goal, s.location = MOVING, target, None
        elif kind == ActionType.JOIN and agent.is_participant:
            a = self.acts[target]
            if agent.profile.agent_id in a.queue or agent.profile.agent_id in a.attendees:
                pass
            elif not (a.kind == SESSION and a.phase == RUNNING and self._try_seat(a, agent.profile.agent_id)):
                a.queue.append(agent.profile.agent_id)
                s.status, s.active_goal = QUEUING, target
                s.beliefs["queue_since_min"] = now
        elif kind == ActionType.ATTEND and not agent.is_participant:
            s.status, s.active_goal = ATTENDING, target
            if agent.behavior == "staff":
                s.beliefs.setdefault("on_duty_since_min", now)
        elif kind == ActionType.REST and "until_min" in trace:  # 沒有 until_min 的是「繼續休息」
            self._leave_spot(agent)
            s.status = RESTING
            s.beliefs["rest_until"] = trace["until_min"]
            s.beliefs["rests_taken"] = int(s.beliefs.get("rests_taken", 0)) + 1
            if agent.is_participant:
                s.active_goal = None
                s.beliefs["rest_after"] = trace.get("after_activity")
            elif agent.behavior == "staff":
                s.beliefs.pop("on_duty_since_min", None)
        elif kind == ActionType.ASK:
            self._ask(agent, target, trace.get("request", "question"), now)
        elif kind == ActionType.LEAVE:
            self._leave_spot(agent)
            s.status, s.location, s.active_goal = LEFT, None, None
            self.leaving[str(payload.get("reason"))] += 1

        # 小組 leader 的選擇傳給同組成員（leader 在清單中排在成員前面，同一 tick 就看得到）
        if (kind in (ActionType.MOVE, ActionType.JOIN)
                and agent.profile.attributes.get("group_role") == "leader"):
            for other in self.groups.get(agent.profile.attributes.get("group_id"), []):
                if other is not agent:
                    other.state.beliefs["group_target"] = target

    def _ask(self, agent: _Agent, target: str | None, request: str, now: float) -> None:
        s = agent.state
        if not agent.is_participant:
            s.beliefs["escalated_about"] = target
            if (agent.behavior == "staff" and self.coordinator
                    and request in ("backup", "dispatch") and target in self.acts):
                self._dispatch(agent, request, target, now)
            return
        s.beliefs["asked_about"] = target
        if request == "late_required":
            s.beliefs["late_requested"] = target
            if self.grant_late and target in self.acts:  # 補辦：直接視為完成
                s.beliefs.setdefault("completed", []).append(target)
                self.late_granted[target] += 1

    def _dispatch(self, agent: _Agent, request: str, station: str, now: float) -> None:
        own_team = agent.profile.attributes.get("team_id")
        if request == "dispatch":       # 隊長建議支援別處：派自己這隊過去
            candidates = [own_team] if own_team in self.teams else []
        else:                           # backup：從別隊找最閒的一隊
            def load(team: str) -> float:
                locs = [m.state.location for m in self.teams[team]]
                return max((self.waits.get(loc, 0.0) for loc in locs if loc), default=0.0)
            candidates = sorted((t for t in self.teams if t != own_team), key=lambda t: (load(t), t))
        for team in candidates:
            if now - self.last_dispatch.get(team, -math.inf) < self.cooldown:
                continue
            for member in self.teams[team]:
                self.inbox.setdefault(member.profile.agent_id, []).append(f"DISPATCH {team} {station}")
            self.last_dispatch[team] = now
            self.dispatches += 1
            return

    # ================================================================== 記錄與結果
    def _log(self, agent: _Agent, proposal: ActionProposal, accepted: bool, now: float) -> None:
        key = (proposal.action_type.value, proposal.payload.get("target"), proposal.payload.get("reason"), accepted)
        if key == agent.last:
            return
        agent.last = key
        self.events.append(AgentEvent(len(self.events), now - self.lead, agent.profile.agent_id, *key))

    def _log_activity(self, event_type: str, a: _Activity, at: float) -> None:
        self.logs.append(EventLog(sequence=len(self.logs), sim_time_min=at - self.lead, event_type=event_type,
                                  activity_id=a.id, resource_id=a.resource_id))

    def _warn(self, msg: str) -> None:
        if msg not in self.warnings and len(self.warnings) < 50:
            self.warnings.append(msg)

    def _result(self, engine_result: SimulationResult, seed: int) -> AgentWorldResult:
        for i in self.order:
            if self.acts[i].phase != FINISHED:
                self._warn(f"活動 {i} 在模擬結束時還沒結束（{self.acts[i].phase}）")
        still = [k for k, a in self.agents.items() if a.state.status != LEFT]
        if still:
            self._warn(f"模擬結束時還有 {len(still)} 人沒離開，例如 {still[:3]}")

        if self.schedule == ENGINE:
            activities = engine_result
            note = AgentWorldResult.note
        else:
            done = [a for a in self.acts.values() if a.phase == FINISHED]
            activities = SimulationResult(
                model_name=self.model.name, seed=seed, completed_activities=len(done),
                total_activities=len(self.acts),
                makespan_min=max((a.end - self.lead for a in done), default=0.0),
                events=self.logs,
                delays_min={i: round(self.acts[i].start - self.acts[i].planned_start, 3)
                            for i in self.order if self.acts[i].start is not None},
                note="活動時間由 Agent 世界決定（排隊、講者超時會延後活動）；參數未校準。")
            note = "Agent 會影響活動時間（schedule=agents）；參數未校準，僅為模型條件下的結果。"
        ids = self.order
        stats = {i: ActivityStats(
            kind=a.kind, attendance=a.attendance, max_queue=a.max_queue, max_overflow=a.max_overflow,
            mean_service_wait_min=round(sum(a.waits) / len(a.waits), 3) if a.waits else None,
            speaker_overrun_min=a.overrun) for i, a in self.acts.items()}
        return AgentWorldResult(
            activities=activities, events=self.events,
            states={k: a.state for k, a in self.agents.items()},
            joined={i: self.joined[i] for i in ids}, completed={i: self.completed[i] for i in ids},
            leave_reasons=dict(sorted(self.leaving.items())), rejected=dict(sorted(self.rejected.items())),
            activity_stats=stats, late_granted=dict(sorted(self.late_granted.items())),
            dispatches=self.dispatches, lead_in_min=self.lead, warnings=self.warnings, note=note)


def main(argv: list[str] | None = None) -> int:
    from app.simulation.examples import demo_model

    ap = argparse.ArgumentParser(description="Agent 世界")
    ap.add_argument("--model", help="EventSimIR JSON；省略時用 demo")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--config", default="conference", help="人口設定：preset 名稱或 JSON 檔")
    ap.add_argument("--schedule", choices=[ENGINE, AGENTS], default=ENGINE,
                    help="engine：活動時間由 WorldEngine 決定（預設）；agents：Agent 會影響活動時間")
    args = ap.parse_args(argv)
    model = (EventSimIR.model_validate_json(Path(args.model).read_text(encoding="utf-8"))
             if args.model else demo_model())
    if not model.agents:
        ap.error("模型沒有 agents（角色與人數），無法模擬 Agent")
    r = AgentWorld(model, AgentRuntime(model, config=args.config, seed=args.seed),
                   schedule=args.schedule).run(seed=args.seed)
    print(f"{model.name}：{len(r.states)} 位 Agent，活動總時長 {r.activities.makespan_min:g} 分，"
          f"前置時間 {r.lead_in_min:g} 分")
    starts = {e.activity_id: e.sim_time_min for e in r.activities.events if e.event_type == "ACTIVITY_STARTED"}
    ends = {e.activity_id: e.sim_time_min for e in r.activities.events if e.event_type == "ACTIVITY_FINISHED"}
    for i in r.joined:
        st = r.activity_stats[i]
        wait = f"，平均排隊 {st.mean_service_wait_min:g} 分" if st.mean_service_wait_min is not None else ""
        print(f"  {i:16} {starts.get(i, float('nan')):g}–{ends.get(i, float('nan')):g}  "
              f"參加 {r.joined[i]:4}  參加到結束 {r.completed[i]:4}  最長隊伍 {st.max_queue:4}{wait}")
    print(f"補辦：{r.late_granted or '無'}；派遣 {r.dispatches} 次")
    print(f"離場原因：{r.leave_reasons}")
    print(f"被拒絕的行動：{r.rejected or '無'}；事件 {len(r.events)} 筆")
    print("警告：" + ("無" if not r.warnings else "；".join(r.warnings)))
    print(r.note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
