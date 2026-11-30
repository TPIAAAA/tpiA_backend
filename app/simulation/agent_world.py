"""Agent 世界第一版：先用 WorldEngine 得到活動實際時間，再讓 Agent 逐分鐘跟著活動行動。

每個 tick、每位 Agent：Observation → AgentRuntime.decide() → ActionValidator → 更新 AgentState。
狀態更新遵守 docs/AGENTS.md 第 7 節；只有這裡可以修改 AgentState。

這一版的限制（見 ADR-008）：
- 單向：Agent 不影響活動何時開始、結束。
- 沒有每人容量與服務時間（ResourceSpec.capacity 是「同時幾個活動」），所以沒有人龍；
  perceived_waits 只表示「活動已經比預定晚了幾分鐘還沒開始」。
- 沒有空間：地點就是活動 id，任兩地距離固定。
- ASK 只記錄，不會產生 DISPATCH 訊息或補報到。

    python -m app.simulation.agent_world --seed 42
"""
from __future__ import annotations

import argparse
import math
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from app.agents.agenda import ATTENDING, IDLE, LEFT, MOVING, QUEUING, RESTING
from app.agents.runtime import AgentRuntime
from app.contracts.schemas import (
    ActionProposal, ActionType, AgentProfile, AgentState, EventSimIR, Observation, SimulationResult,
)
from app.simulation.action_validator import ActionValidationContext, ActionValidator
from app.simulation.engine import WorldEngine

DEFAULT_SPEED_MPS = 1.34
EPS = 1e-9


@dataclass(frozen=True)
class AgentEvent:
    sequence: int
    sim_time_min: float
    agent_id: str
    action: str
    target: str | None
    reason: str | None
    accepted: bool


@dataclass
class AgentWorldResult:
    activities: SimulationResult
    events: list[AgentEvent]                 # 只記行動改變的時刻，不記每分鐘重複的 WAIT／ATTEND
    states: dict[str, AgentState]
    joined: dict[str, int]                   # 參與者真正參加到的人數
    completed: dict[str, int]                # 參加到活動結束的人數
    leave_reasons: dict[str, int]
    rejected: dict[str, int]                 # 被拒絕的行動類型（每次都算）
    note: str = "Agent 不影響活動時間；參數未校準，僅為模型條件下的結果。"


@dataclass
class _Agent:
    profile: AgentProfile
    state: AgentState
    is_participant: bool
    arrive_at: float = 0.0                   # MOVING 時的抵達時間
    last: tuple | None = None
    joined: set[str] = field(default_factory=set)


class AgentWorld:
    def __init__(self, model: EventSimIR, runtime: AgentRuntime | None = None, tick_min: float = 1.0,
                 travel_distance_m: float = 100.0, horizon_after_min: float = 60.0):
        if tick_min <= 0 or travel_distance_m < 0 or horizon_after_min < 0:
            raise ValueError("tick_min 必須大於 0，距離與 horizon 不可為負")
        self.model = model
        self.runtime = runtime or AgentRuntime(model)
        self.tick = tick_min
        self.distance = travel_distance_m
        self.horizon_after = horizon_after_min
        self.validator = ActionValidator()

    def run(self, profiles: list[AgentProfile] | None = None, seed: int = 42) -> AgentWorldResult:
        """profiles 省略時由 runtime 依 model.agents 產生；seed 用於人口與活動引擎。"""
        profiles = self.runtime.generate_population(seed) if profiles is None else profiles
        if len({p.agent_id for p in profiles}) != len(profiles):
            raise ValueError("agent_id 重複")
        result = WorldEngine().run(self.model, seed=seed)
        self.start, self.end = {}, {}
        for e in result.events:
            (self.start if e.event_type == "ACTIVITY_STARTED" else self.end)[e.activity_id] = e.sim_time_min
        self.planned = {a.id: a.planned_start_min for a in self.model.activities}
        self.agents = {p.agent_id: _Agent(p, AgentState(agent_id=p.agent_id),
                                          self.runtime.behaviors[self.runtime.role_of(p)] == "participant")
                       for p in profiles}
        self.groups: dict[str, list[_Agent]] = {}
        for a in self.agents.values():
            group = a.profile.attributes.get("group_id")
            if group:
                self.groups.setdefault(group, []).append(a)
        self.events: list[AgentEvent] = []
        self.joined, self.completed, self.leaving, self.rejected = Counter(), Counter(), Counter(), Counter()

        steps = math.ceil((result.makespan_min + self.horizon_after) / self.tick)
        for step in range(steps + 1):
            now = step * self.tick
            if self._step(now):
                break
        ids = [a.id for a in self.model.activities]
        return AgentWorldResult(
            activities=result, events=self.events, states={k: a.state for k, a in self.agents.items()},
            joined={i: self.joined[i] for i in ids}, completed={i: self.completed[i] for i in ids},
            leave_reasons=dict(sorted(self.leaving.items())), rejected=dict(sorted(self.rejected.items())))

    # ------------------------------------------------------------- 每個 tick
    def _step(self, now: float) -> bool:
        """回傳是否所有人都離場且活動都結束。"""
        started = [i for i, t in self.start.items() if t <= now + EPS]
        finished = [i for i, t in self.end.items() if t <= now + EPS]
        is_started, is_finished = set(started), set(finished)
        is_open = frozenset(i for i in self.planned if i not in is_finished)
        context = ActionValidationContext(available_resources=frozenset(r.id for r in self.model.resources),
                                          accessible_destinations=is_open,
                                          task_preconditions={i: i in is_open for i in self.planned})
        # 只根據預定時間與「還沒開始」這個可觀察的事實，不洩漏未來的實際開始時間
        waits = {i: now - t for i, t in self.planned.items() if i not in is_started and now > t}

        for agent in self.agents.values():
            self._world_update(agent, now, started, finished, is_started, is_finished)
        for agent in self.agents.values():
            if agent.state.status in (LEFT, MOVING):
                continue
            proposal = self.runtime.decide(
                agent.profile, agent.state.model_copy(deep=True),
                Observation(agent_id=agent.profile.agent_id, sim_time_min=now, perceived_waits=dict(waits),
                            visible_areas=sorted(is_open)))
            accepted = self.validator.validate(proposal, agent.state, context)
            self._log(agent, proposal, accepted, now)
            if accepted:
                self._apply(agent, proposal, now, is_started)
            else:
                self.rejected[proposal.action_type.value] += 1
        return not is_open and all(a.state.status == LEFT for a in self.agents.values())

    def _world_update(self, agent: _Agent, now: float, started: list[str], finished: list[str],
                      is_started: set[str], is_finished: set[str]) -> None:
        s = agent.state
        if s.status == LEFT:
            return
        s.beliefs["started_activities"], s.beliefs["finished_activities"] = list(started), list(finished)
        if s.status == MOVING and agent.arrive_at <= now + EPS:
            s.location, s.status = s.active_goal, IDLE
        if not agent.is_participant:
            if s.status == ATTENDING and s.active_goal in is_finished:
                s.status, s.active_goal = IDLE, None
            return
        if s.status == QUEUING and s.active_goal in is_started:
            s.status = ATTENDING
            s.beliefs.pop("queue_since_min", None)
            self._join(agent, s.active_goal)
        if s.status == ATTENDING and s.active_goal in is_finished:
            s.beliefs.setdefault("completed", []).append(s.active_goal)
            self.completed[s.active_goal] += 1
            s.status, s.active_goal = IDLE, None

    def _join(self, agent: _Agent, activity_id: str) -> None:
        if activity_id not in agent.joined:
            agent.joined.add(activity_id)
            self.joined[activity_id] += 1

    def _apply(self, agent: _Agent, proposal: ActionProposal, now: float, is_started: set[str]) -> None:
        s, payload = agent.state, proposal.payload
        target, trace = payload.get("target"), payload.get("trace", {})
        kind = proposal.action_type
        if kind == ActionType.MOVE:
            speed = float(agent.profile.attributes.get("walking_speed_mps", DEFAULT_SPEED_MPS))
            agent.arrive_at = now + self.distance / speed / 60.0
            s.status, s.active_goal, s.location = MOVING, target, None
            s.beliefs.pop("queue_since_min", None)
        elif kind == ActionType.JOIN:
            s.active_goal = target
            if target in is_started:
                s.status = ATTENDING
                self._join(agent, target)
            else:
                s.status = QUEUING
                s.beliefs["queue_since_min"] = now
        elif kind == ActionType.ATTEND and not agent.is_participant:
            s.status, s.active_goal = ATTENDING, target
            s.beliefs.setdefault("on_duty_since_min", now)
        elif kind == ActionType.REST and "until_min" in trace:  # 沒有 until_min 的是「繼續休息」
            s.status = RESTING
            s.beliefs["rest_until"] = trace["until_min"]
            if agent.is_participant:
                s.active_goal = None
                s.beliefs["rest_after"] = trace.get("after_activity")
            else:
                s.beliefs["rests_taken"] = int(s.beliefs.get("rests_taken", 0)) + 1
        elif kind == ActionType.ASK:
            s.beliefs["asked_about" if agent.is_participant else "escalated_about"] = target
            if agent.is_participant and trace.get("request") == "late_required":
                s.beliefs["late_requested"] = target
        elif kind == ActionType.LEAVE:
            s.status, s.location, s.active_goal = LEFT, None, None
            self.leaving[str(payload.get("reason"))] += 1

        # 小組 leader 的選擇傳給同組成員（leader 在清單中排在成員前面，同一 tick 就看得到）
        if (kind in (ActionType.MOVE, ActionType.JOIN)
                and agent.profile.attributes.get("group_role") == "leader"):
            for other in self.groups.get(agent.profile.attributes.get("group_id"), []):
                if other is not agent:
                    other.state.beliefs["group_target"] = target

    def _log(self, agent: _Agent, proposal: ActionProposal, accepted: bool, now: float) -> None:
        key = (proposal.action_type.value, proposal.payload.get("target"), proposal.payload.get("reason"), accepted)
        if key == agent.last:
            return
        agent.last = key
        self.events.append(AgentEvent(len(self.events), now, agent.profile.agent_id, *key))


def main(argv: list[str] | None = None) -> int:
    from app.simulation.examples import demo_model

    ap = argparse.ArgumentParser(description="Agent 世界第一版")
    ap.add_argument("--model", help="EventSimIR JSON；省略時用 demo")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args(argv)
    model = (EventSimIR.model_validate_json(Path(args.model).read_text(encoding="utf-8"))
             if args.model else demo_model())
    if not model.agents:
        ap.error("模型沒有 agents（角色與人數），無法模擬 Agent")
    r = AgentWorld(model, AgentRuntime(model, seed=args.seed)).run(seed=args.seed)
    print(f"{model.name}：{len(r.states)} 位 Agent，活動總時長 {r.activities.makespan_min:g} 分")
    for i in r.joined:
        print(f"  {i:20} 參加 {r.joined[i]:4}  參加到結束 {r.completed[i]:4}")
    print(f"離場原因：{r.leave_reasons}")
    print(f"被拒絕的行動：{r.rejected or '無'}；事件 {len(r.events)} 筆")
    print(r.note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
