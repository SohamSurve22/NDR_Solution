from datetime import date

import pytest
from pydantic import ValidationError

from app.agent.schemas import AgentDecision, AgentIntent, DecisionType, Intent, Language


def test_valid_intent_acceptance():
    intent = AgentIntent(intent=Intent.RESCHEDULE_DELIVERY, language=Language.EN, confidence=0.9)
    assert intent.intent is Intent.RESCHEDULE_DELIVERY


def test_invalid_intent_rejected():
    with pytest.raises(ValidationError):
        AgentIntent(intent="make_refund", language="en", confidence=0.9)


def test_invalid_language_rejected():
    with pytest.raises(ValidationError):
        AgentIntent(intent="ambiguous", language="fr", confidence=0.9)


def test_invalid_slot_rejected():
    with pytest.raises(ValidationError):
        AgentIntent(intent="reschedule_delivery", language="en", confidence=0.9, extracted_entities={"requested_time_slot": "night"})


def test_malformed_action_payload_rejected():
    with pytest.raises(ValidationError):
        AgentDecision(decision_type=DecisionType.EXECUTE_ACTION, action_payload={"action": "reschedule_delivery", "requested_delivery_date": date.today()}, customer_response="x", reason_code="x", automated_message_permitted=True)


def test_no_action_may_have_no_customer_response():
    decision = AgentDecision(decision_type=DecisionType.NO_ACTION, reason_code="blocked", automated_message_permitted=False)
    assert decision.customer_response == ""
