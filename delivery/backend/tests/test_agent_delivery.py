from datetime import date

from app.agent.delivery import InMemoryDeliveryAcceptanceBoundary, deliver_decision
from app.agent.policy import PolicyEngine
from app.agent.schemas import AgentIntent, Intent, Language
from app.agent.state import ConversationState


def test_failed_clarification_delivery_does_not_increment_attempts():
    state = ConversationState()
    intent = AgentIntent(intent=Intent.AMBIGUOUS, language=Language.EN, confidence=1.0)
    decision = PolicyEngine(today=date(2026, 12, 24)).decide(intent, state)
    assert state.clarification_attempts == 0
    assert not deliver_decision(1, decision, state, InMemoryDeliveryAcceptanceBoundary(accepted=False))
    assert state.clarification_attempts == 0


def test_accepted_clarification_increments_attempts():
    state = ConversationState()
    decision = PolicyEngine(today=date(2026, 12, 24)).decide(AgentIntent(intent=Intent.AMBIGUOUS, language=Language.EN, confidence=1.0), state)
    assert deliver_decision(1, decision, state, InMemoryDeliveryAcceptanceBoundary())
    assert state.clarification_attempts == 1


def test_reminder_acceptance_is_distinct_from_generation():
    state = ConversationState()
    decision = PolicyEngine(today=date(2026, 12, 24)).reminder(state)
    assert not state.reminder_sent
    assert deliver_decision(1, decision, state, InMemoryDeliveryAcceptanceBoundary())
    assert state.reminder_sent
    assert state.reminder_deadline == decision.response_deadline
