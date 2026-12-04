"""Validate agent proposals against identity and caller-supplied world facts."""

from dataclasses import dataclass

from app.contracts.schemas import ActionProposal, ActionType, AgentState


@dataclass(frozen=True)
class ActionValidationContext:
    """World facts needed to check actions that depend on the current world.

    ``task_preconditions`` is keyed by activity ID and should be computed by
    the world (not copied from the agent proposal). A missing value means the
    world has not confirmed that activity is currently actionable.
    """

    available_resources: frozenset[str] | None = None
    accessible_destinations: frozenset[str] | None = None
    task_preconditions: dict[str, bool] | None = None


class ActionValidator:
    """Reject malformed or currently infeasible agent actions."""

    _TASK_ACTIONS = {ActionType.JOIN, ActionType.ATTEND}

    def validate(
        self,
        action: ActionProposal,
        state: AgentState,
        context: ActionValidationContext | None = None,
    ) -> bool:
        """Return whether ``action`` is valid for ``state`` and known world facts.

        ``payload["target"]`` is the activity ID the action refers to (see
        docs/CONTRACTS.md). WAIT, ASK, REST, and LEAVE need no world lookup in
        the current action contract. MOVE and task actions fail closed when
        their required world facts are unavailable. An agent that has LEFT may
        only WAIT, and task actions require the agent to be at the target.
        """
        if action.agent_id != state.agent_id:
            return False
        if state.status == "LEFT" and action.action_type != ActionType.WAIT:
            return False

        payload = action.payload
        context = context or ActionValidationContext()

        if action.action_type == ActionType.MOVE:
            target = payload.get("target")
            if not isinstance(target, str) or not target.strip():
                return False
            if context.accessible_destinations is None:
                return False
            if target not in context.accessible_destinations:
                return False

        if action.action_type in self._TASK_ACTIONS:
            target = payload.get("target")
            if not isinstance(target, str) or not target.strip():
                return False
            if state.location != target:
                return False
            if context.task_preconditions is None:
                return False
            if context.task_preconditions.get(target) is not True:
                return False

        # Any action that explicitly reserves or uses a resource must be
        # checked against the world's current availability.
        if "resource_id" in payload:
            resource_id = payload["resource_id"]
            if not isinstance(resource_id, str) or not resource_id.strip():
                return False
            if context.available_resources is None:
                return False
            if resource_id not in context.available_resources:
                return False

        return True
