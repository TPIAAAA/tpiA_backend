"""ParticipantPolicy 與 StaffPolicy 共用的議程工具：時段分組、依賴排序、活動實際狀態。

活動實際狀態（與引擎的約定）
----------------------------
引擎應把活動的「實際」狀態寫進每個 agent 的 AgentState.beliefs：
    started_activities   list[str]  已實際開始的活動 id
    finished_activities  list[str]  已實際結束的活動 id
有提供時一律以實際狀態為準（活動延遲時才不會誤判）；
沒有提供時才退回用預定時間（planned_start_min / duration_min）推估。
Observation 沒有這兩個欄位；若要改成放在 Observation，需修改共用 schema 並經全組審查。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from app.contracts.schemas import ActivitySpec

# AgentState.status 約定值
IDLE, MOVING, QUEUING, ATTENDING, RESTING, LEFT = (
    "IDLE", "MOVING", "QUEUING", "ATTENDING", "RESTING", "LEFT")

PENDING, RUNNING, FINISHED = "PENDING", "RUNNING", "FINISHED"


@dataclass
class Slot:
    """同一時段可擇一參加的活動（例如平行的 workshop_A / workshop_B）。"""
    start: float
    end: float
    activities: list[ActivitySpec] = field(default_factory=list)

    @property
    def ids(self) -> list[str]:
        return [a.id for a in self.activities]


def earliest_starts(activities: Iterable[ActivitySpec]) -> dict[str, float]:
    """最早可能開始時間 = max(預定開始, 所有前置活動的最早結束)。依賴循環已由 EventSimIR 擋下。"""
    acts = {a.id: a for a in activities}
    memo: dict[str, float] = {}

    def visit(aid: str) -> float:
        if aid not in memo:
            a = acts[aid]
            memo[aid] = max([a.planned_start_min] + [visit(d) + acts[d].duration_min
                                                    for d in a.depends_on if d in acts])
        return memo[aid]

    for aid in acts:
        visit(aid)
    return memo


def build_slots(activities: Iterable[ActivitySpec]) -> list[Slot]:
    """依最早可能開始時間排序，並把同時開始的活動歸為同一時段（可擇一）。

    有依賴關係的活動不會在同一時段：例如 B depends_on A 時，即使兩者「預定」同時開始，
    B 的最早開始時間也是 A 結束之後，因此 A 時段在前、B 時段在後。
    Slot.start / end 使用最早可能時間；活動實際狀態判斷仍見 activity_phase()。
    """
    acts = list(activities)
    eff = earliest_starts(acts)
    slots: list[Slot] = []
    for a in sorted(acts, key=lambda a: (eff[a.id], a.id)):
        start, end = eff[a.id], eff[a.id] + a.duration_min
        if slots and slots[-1].start == start:
            slots[-1].activities.append(a)
            slots[-1].end = max(slots[-1].end, end)
        else:
            slots.append(Slot(start, end, [a]))
    return slots


def activity_phase(activity: ActivitySpec, beliefs: dict[str, Any], now: float) -> str:
    """活動目前的狀態：有實際狀態就用實際狀態，否則用預定時間推估。"""
    finished = beliefs.get("finished_activities")
    started = beliefs.get("started_activities")
    if finished is not None and activity.id in finished:
        return FINISHED
    if started is not None:
        return RUNNING if activity.id in started else PENDING
    end = activity.planned_start_min + activity.duration_min
    if finished is None and now >= end:  # 只有在沒有實際狀態時才用預定結束時間
        return FINISHED
    return RUNNING if now >= activity.planned_start_min else PENDING


def has_actual_status(beliefs: dict[str, Any]) -> bool:
    return "finished_activities" in beliefs or "started_activities" in beliefs
