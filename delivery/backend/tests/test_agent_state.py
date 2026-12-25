from app.agent.state import ConversationState, ConversationStatus, ResolutionStatus, accept_clarification


def test_conversation_and_resolution_states_are_independent():
    state = ConversationState(conversation_status=ConversationStatus.AWAITING_CUSTOMER, resolution_status=ResolutionStatus.ACTION_PENDING)
    assert state.conversation_status is ConversationStatus.AWAITING_CUSTOMER
    assert state.resolution_status is ResolutionStatus.ACTION_PENDING


def test_clarification_attempt_counts_only_when_delivery_is_accepted():
    state = ConversationState()
    assert state.clarification_attempts == 0
    accept_clarification(state, "What date works?")
    assert state.clarification_attempts == 1
    assert state.clarification_request == "What date works?"


def test_takeover_blocks_reply_and_optout_is_terminal():
    state = ConversationState(conversation_status=ConversationStatus.HUMAN_TAKEOVER)
    assert not state.automated_reply_allowed
    state.conversation_status = ConversationStatus.ACTIVE
    state.resolution_status = ResolutionStatus.OPTED_OUT
    assert not state.automated_reply_allowed
