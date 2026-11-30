from app.contracts.schemas import ActionProposal, ActionType, AgentState
from app.simulation.action_validator import ActionValidationContext, ActionValidator


def test_rejects_action_from_another_agent():
    action = ActionProposal(agent_id="other", action_type=ActionType.WAIT)
    assert not ActionValidator().validate(action, AgentState(agent_id="agent-1"))


def test_wait_is_valid_without_world_context():
    action = ActionProposal(agent_id="agent-1", action_type=ActionType.WAIT)
    assert ActionValidator().validate(action, AgentState(agent_id="agent-1"))


def test_move_requires_accessible_destination():
    validator = ActionValidator()
    state = AgentState(agent_id="agent-1")
    action = ActionProposal(
        agent_id="agent-1", action_type=ActionType.MOVE,
        payload={"destination": "hall"},
    )

    assert not validator.validate(action, state)
    assert validator.validate(
        action, state,
        ActionValidationContext(accessible_destinations=frozenset({"hall"})),
    )
    assert not validator.validate(
        action, state,
        ActionValidationContext(accessible_destinations=frozenset({"lobby"})),
    )


def test_task_action_requires_true_precondition():
    validator = ActionValidator()
    state = AgentState(agent_id="agent-1")
    action = ActionProposal(
        agent_id="agent-1", action_type=ActionType.ATTEND,
        payload={"activity_id": "keynote"},
    )

    assert not validator.validate(action, state)
    assert validator.validate(
        action, state,
        ActionValidationContext(task_preconditions={"keynote": True}),
    )
    assert not validator.validate(
        action, state,
        ActionValidationContext(task_preconditions={"keynote": False}),
    )


def test_resource_use_requires_current_availability():
    validator = ActionValidator()
    state = AgentState(agent_id="agent-1")
    action = ActionProposal(
        agent_id="agent-1", action_type=ActionType.JOIN,
        payload={"activity_id": "workshop", "resource_id": "room-a"},
    )

    assert not validator.validate(
        action, state,
        ActionValidationContext(task_preconditions={"workshop": True}),
    )
    assert validator.validate(
        action, state,
        ActionValidationContext(
            task_preconditions={"workshop": True},
            available_resources=frozenset({"room-a"}),
        ),
    )
    assert not validator.validate(
        action, state,
        ActionValidationContext(
            task_preconditions={"workshop": True},
            available_resources=frozenset({"room-b"}),
        ),
    )
