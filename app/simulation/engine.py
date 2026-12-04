"""Deterministic discrete-event engine for scheduled activities and resources."""

from dataclasses import dataclass, field
import heapq
import itertools

from app.contracts.schemas import EventLog, EventSimIR, SimulationResult


@dataclass(order=True)
class ScheduledEvent:
    """An event ordered by simulation time, then by insertion order."""

    at: float
    order: int
    kind: str = field(compare=False)
    activity_id: str = field(compare=False)


def effective_duration(duration: float, min_duration: float | None, late: float) -> float:
    """晚開始 late 分鐘的活動實際要多久：可壓縮的活動（min_duration_min）縮短，最短到 min_duration。"""
    if min_duration is None or late <= 0 or min_duration >= duration:
        return duration
    return max(min_duration, duration - late)


class WorldEngine:
    """Run an EventSimIR while enforcing dependencies and resource capacity."""

    def run(self, ir: EventSimIR, seed: int = 42) -> SimulationResult:
        """Run to completion, using IR order to break simultaneous-ready ties.

        The seed is recorded for reproducibility and future stochastic policies;
        this scheduling engine itself does not use randomness.
        """
        self.ir = ir
        self.time = 0.0
        self.sequence = itertools.count()
        self.events: list[ScheduledEvent] = []
        self.logs: list[EventLog] = []
        self.status = {activity.id: "PENDING" for activity in ir.activities}
        self.activity_by_id = {activity.id: activity for activity in ir.activities}
        self.capacity = {resource.id: resource.capacity for resource in ir.resources}
        self.used = {resource_id: 0 for resource_id in self.capacity}
        self.started_at: dict[str, float] = {}
        self.finished_at: dict[str, float] = {}

        for activity in ir.activities:
            self.schedule(activity.planned_start_min, "READY", activity.id)

        while self.events:
            event = heapq.heappop(self.events)
            self.time = event.at
            if event.kind == "READY":
                self._try_start_ready()
            elif event.kind == "DONE":
                self._finish(event.activity_id)
            else:
                raise ValueError(f"Unknown scheduled event kind: {event.kind}")

        if len(self.finished_at) != len(ir.activities):
            pending = [activity_id for activity_id, state in self.status.items() if state != "DONE"]
            raise RuntimeError(
                "Simulation could not complete all activities; "
                f"check dependencies and resource scheduling. Pending: {pending}"
            )

        return SimulationResult(
            model_name=ir.name,
            seed=seed,
            completed_activities=len(self.finished_at),
            total_activities=len(ir.activities),
            makespan_min=max(self.finished_at.values(), default=0.0),
            events=self.logs,
            delays_min={
                activity.id: round(self.started_at[activity.id] - activity.planned_start_min, 3)
                for activity in ir.activities
            },
        )

    def schedule(self, at: float, kind: str, activity_id: str) -> None:
        """Add an event to the priority queue; events cannot be scheduled in the past."""
        if at < self.time:
            raise ValueError("Cannot schedule an event in the past")
        heapq.heappush(self.events, ScheduledEvent(at, next(self.sequence), kind, activity_id))

    def _try_start_ready(self) -> None:
        # Iterating in IR order makes resource allocation deterministic.
        for activity in self.ir.activities:
            if self.status[activity.id] != "PENDING" or activity.planned_start_min > self.time:
                continue
            if any(self.status[dependency] != "DONE" for dependency in activity.depends_on):
                continue
            if activity.resource_id and self.used[activity.resource_id] >= self.capacity[activity.resource_id]:
                continue

            if activity.resource_id:
                self.used[activity.resource_id] += 1
            self.status[activity.id] = "RUNNING"
            self.started_at[activity.id] = self.time
            self._log("ACTIVITY_STARTED", activity.id, activity.resource_id)
            duration = effective_duration(activity.duration_min, activity.min_duration_min,
                                          self.time - activity.planned_start_min)
            self.schedule(self.time + duration, "DONE", activity.id)

    def _finish(self, activity_id: str) -> None:
        activity = self.activity_by_id[activity_id]
        if self.status[activity_id] != "RUNNING":
            raise RuntimeError(
                f"Cannot finish activity {activity_id} in state {self.status[activity_id]}"
            )
        self.status[activity_id] = "DONE"
        self.finished_at[activity_id] = self.time
        if activity.resource_id:
            self.used[activity.resource_id] -= 1
        self._log("ACTIVITY_FINISHED", activity.id, activity.resource_id)
        # A newly freed resource or completed dependency may unblock activities.
        self._try_start_ready()

    def _log(self, event_type: str, activity_id: str, resource_id: str | None) -> None:
        self.logs.append(
            EventLog(
                sequence=len(self.logs),
                sim_time_min=self.time,
                event_type=event_type,
                activity_id=activity_id,
                resource_id=resource_id,
            )
        )
