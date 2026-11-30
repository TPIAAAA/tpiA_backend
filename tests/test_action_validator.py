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
        payload={"target": "hall"},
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
    state = AgentState(agent_id="agent-1", location="keynote")
    action = ActionProposal(
        agent_id="agent-1", action_type=ActionType.ATTEND,
        payload={"target": "keynote"},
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
    state = AgentState(agent_id="agent-1", location="workshop")
    action = ActionProposal(
        agent_id="agent-1", action_type=ActionType.JOIN,
        payload={"target": "workshop", "resource_id": "room-a"},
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


def test_task_action_requires_being_at_the_target():
    action = ActionProposal(agent_id="agent-1", action_type=ActionType.JOIN, payload={"target": "keynote"})
    context = ActionValidationContext(task_preconditions={"keynote": True})
    assert not ActionValidator().validate(action, AgentState(agent_id="agent-1", location="lobby"), context)


def test_agent_that_left_may_only_wait():
    state = AgentState(agent_id="agent-1", status="LEFT")
    context = ActionValidationContext(accessible_destinations=frozenset({"hall"}))
    move = ActionProposal(agent_id="agent-1", action_type=ActionType.MOVE, payload={"target": "hall"})
    assert not ActionValidator().validate(move, state, context)
    wait = ActionProposal(agent_id="agent-1", action_type=ActionType.WAIT)
    assert ActionValidator().validate(wait, state, context)
