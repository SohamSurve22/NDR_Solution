from app.agent.state import ConversationState, ConversationStatus, ResolutionStatus, TakeoverReason
from app.agent.exceptions import AgentStateError


def test_operator_takeover_state_contract():
    state = ConversationState()
    state.conversation_status = ConversationStatus.HUMAN_TAKEOVER
    state.takeover_reason = TakeoverReason.OPERATOR_REQUESTED
    state.takeover_operator_id = "operator-1"
    assert not state.automated_processing_allowed


def test_optout_cannot_resume_after_handback():
    state = ConversationState(conversation_status=ConversationStatus.HUMAN_TAKEOVER, resolution_status=ResolutionStatus.OPTED_OUT)
    assert not state.automated_processing_allowed
