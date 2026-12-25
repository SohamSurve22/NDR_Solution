"""SQLite unit tests for the outbox lifecycle.

These exercise transaction semantics and state transitions without claiming
PostgreSQL row-lock behavior. PostgreSQL integration tests require a running
PostgreSQL service and are intentionally separate from this suite.
"""

import base64
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agent.delivery import (
    claim_outbound_message,
    mark_outbound_failed,
    queue_automated_reply,
    record_provider_acceptance,
)
from app.agent.exceptions import AgentStateError, ReplyNotAuthorized
from app.agent.policy import PolicyEngine
from app.agent.schemas import AgentDecision, AgentIntent, DecisionType, Intent, Language
from app.agent.state import ConversationState, TakeoverReason, take_over
from app.models import Base, Conversation, Message, Shipment


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", base64.urlsafe_b64encode(b"E" * 32).decode())
    monkeypatch.setenv("HMAC_KEY", base64.urlsafe_b64encode(b"H" * 32).decode())
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    shipment = Shipment(awb="TEST-AWB", brand="Test", payment_mode="COD")
    conversation = Conversation(shipment=shipment)
    session.add_all([shipment, conversation])
    session.commit()
    try:
        yield session, conversation.id
    finally:
        session.close()


def clarification_decision():
    return PolicyEngine(today=date(2026, 12, 24)).decide(
        AgentIntent(intent=Intent.AMBIGUOUS, language=Language.EN, confidence=1.0),
        ConversationState(),
    )


def test_generated_and_queued_clarification_do_not_increment_attempts(db):
    session, conversation_id = db
    decision = clarification_decision()
    assert decision.decision_type is DecisionType.ASK_CLARIFICATION
    assert session.get(Conversation, conversation_id).clarification_attempts == 0
    queue_automated_reply(session, conversation_id, decision)
    assert session.get(Conversation, conversation_id).clarification_attempts == 0


def test_provider_acceptance_increments_once_and_duplicate_ack_is_idempotent(db):
    session, conversation_id = db
    row = queue_automated_reply(session, conversation_id, clarification_decision())
    claim_outbound_message(session, row.id)
    record_provider_acceptance(session, row.id, datetime(2026, 12, 24, tzinfo=timezone.utc))
    assert session.get(Conversation, conversation_id).clarification_attempts == 1
    record_provider_acceptance(session, row.id, datetime(2026, 12, 24, 0, 1, tzinfo=timezone.utc))
    assert session.get(Conversation, conversation_id).clarification_attempts == 1
    assert session.get(type(row), row.id).delivery_status == "PROVIDER_ACCEPTED"


def test_provider_failure_does_not_increment_attempts(db):
    session, conversation_id = db
    row = queue_automated_reply(session, conversation_id, clarification_decision())
    claim_outbound_message(session, row.id)
    mark_outbound_failed(session, row.id, "provider_timeout")
    assert session.get(Conversation, conversation_id).clarification_attempts == 0
    assert session.get(type(row), row.id).delivery_status == "FAILED"


def test_missing_reminder_deadline_is_rejected():
    with pytest.raises(Exception):
        AgentDecision(decision_type=DecisionType.ASK_CLARIFICATION, customer_response="Reminder", reason_code="single_reminder", automated_message_permitted=True)


def test_expired_reminder_deadline_is_rejected(db):
    session, conversation_id = db
    decision = AgentDecision(
        decision_type=DecisionType.ASK_CLARIFICATION,
        customer_response="Reminder",
        reason_code="single_reminder",
        automated_message_permitted=True,
        response_deadline=datetime(2020, 12, 24, tzinfo=timezone.utc),
    )
    with pytest.raises(ValueError):
        queue_automated_reply(session, conversation_id, decision)


def test_takeover_cancels_pending_and_prevents_new_rows(db):
    session, conversation_id = db
    row = queue_automated_reply(session, conversation_id, clarification_decision())
    take_over(session, conversation_id, reason=TakeoverReason.OPERATOR_REQUESTED, operator_id="op-1")
    assert session.get(type(row), row.id).delivery_status == "CANCELLED"
    with pytest.raises(ReplyNotAuthorized):
        queue_automated_reply(session, conversation_id, clarification_decision())


def test_cancelled_rows_cannot_be_claimed(db):
    session, conversation_id = db
    row = queue_automated_reply(session, conversation_id, clarification_decision())
    take_over(session, conversation_id, reason=TakeoverReason.OPERATOR_REQUESTED)
    with pytest.raises(AgentStateError):
        claim_outbound_message(session, row.id)


def test_rollback_leaves_no_pending_outbound_message(db):
    session, conversation_id = db
    queue_automated_reply(session, conversation_id, clarification_decision())
    session.rollback()
    assert session.query(Message).count() == 0
