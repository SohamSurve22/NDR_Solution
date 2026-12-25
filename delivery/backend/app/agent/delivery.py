"""Transactional outbound lifecycle for automated replies.

The persisted ``Message.delivery_status`` is authoritative. Queue insertion
creates PENDING only; it is not provider acceptance. All helpers use the
caller's SQLAlchemy transaction and never commit. The future dispatcher must
claim PENDING rows conditionally, call the provider outside the transaction,
then record provider acknowledgement in a new short transaction. A provider
call can still race with a takeover after the dispatcher's last cancellation
check; that external-provider race is unavoidable here and requires provider
reconciliation for late callbacks.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol
from uuid import uuid4

from sqlalchemy.orm import Session

from app.agent.exceptions import AgentStateError, ReplyNotAuthorized
from app.agent.schemas import AgentDecision, DecisionType
from app.agent.state import (
    ConversationState,
    accept_clarification,
    accept_reminder,
    load_state,
    save_state,
)
from app.core.security import encrypt_text
from app.models import Conversation, Message


LIFECYCLE_STATES = {"GENERATED", "PENDING", "CLAIMED", "PROVIDER_ACCEPTED", "DELIVERED", "FAILED", "CANCELLED"}


def _validate_reminder_deadline(deadline: datetime | None, reference: datetime) -> None:
    if deadline is None:
        raise ValueError("reminder response deadline is required")
    if deadline <= reference:
        raise ValueError("reminder response deadline must be later than acceptance")


@dataclass
class OutboundEnvelope:
    conversation_id: int
    body: str
    kind: str
    deadline: datetime | None = None
    id: str = field(default_factory=lambda: str(uuid4()))
    status: str = "GENERATED"


class DeliveryAcceptanceBoundary(Protocol):
    def accept(self, envelope: OutboundEnvelope) -> bool: ...


class InMemoryDeliveryAcceptanceBoundary:
    """Test-only provider double; it follows the same acknowledgement hook."""

    def __init__(self, accepted: bool = True):
        self.accepted = accepted
        self.envelopes: list[OutboundEnvelope] = []

    def accept(self, envelope: OutboundEnvelope) -> bool:
        envelope.status = "PROVIDER_ACCEPTED" if self.accepted else "FAILED"
        if self.accepted:
            self.envelopes.append(envelope)
        return self.accepted


def _message_kind(decision: AgentDecision) -> str:
    if decision.reason_code == "single_reminder":
        return "reminder"
    if decision.decision_type == DecisionType.ASK_CLARIFICATION:
        return "clarification"
    return "response"


def deliver_decision(
    conversation_id: int,
    decision: AgentDecision,
    state: ConversationState,
    boundary: DeliveryAcceptanceBoundary,
    now: datetime | None = None,
) -> bool:
    """Test-double path using the same accounting functions as DB acks.

    Production code must use ``queue_automated_reply`` and
    ``record_provider_acceptance``; this function exists only so unit tests do
    not need a messaging provider or database.
    """
    if not decision.automated_message_permitted or not decision.customer_response:
        return False
    kind = _message_kind(decision)
    accepted_at = now or datetime.now(timezone.utc)
    if kind == "reminder":
        _validate_reminder_deadline(decision.response_deadline, accepted_at)
    envelope = OutboundEnvelope(conversation_id, decision.customer_response, kind, decision.response_deadline)
    if not boundary.accept(envelope):
        return False
    if kind == "clarification":
        accept_clarification(state, decision.customer_response, accepted_at)
    elif kind == "reminder":
        accept_reminder(state, decision.response_deadline, accepted_at)
    return True


def queue_automated_reply(db: Session, conversation_id: int, decision: AgentDecision) -> Message:
    """Insert one PENDING outbox row in the caller-owned transaction.

    Conversation locking, authorization, and insertion happen before this
    function returns. On any exception the caller must roll back; because the
    row has not been committed, no pending message remains. This helper does
    not commit or call an external provider.
    """
    if not decision.automated_message_permitted or not decision.customer_response:
        raise ValueError("decision does not authorize an outbound message")
    conversation = db.query(Conversation).filter(Conversation.id == conversation_id).with_for_update().one()
    state = load_state(conversation)
    if not state.automated_reply_allowed:
        raise ReplyNotAuthorized("conversation no longer permits automated replies")
    kind = _message_kind(decision)
    if kind == "reminder":
        _validate_reminder_deadline(decision.response_deadline, datetime.now(timezone.utc))
    row = Message(
        conversation_id=conversation_id,
        direction="OUTBOUND",
        encrypted_body=encrypt_text(decision.customer_response),
        delivery_status="PENDING",
        message_kind=kind,
        response_deadline=decision.response_deadline,
    )
    db.add(row)
    db.flush()
    return row


def claim_outbound_message(db: Session, message_id: int) -> Message:
    """Conditionally transition PENDING -> CLAIMED under conversation lock."""
    message = db.query(Message).filter(Message.id == message_id).one()
    conversation = db.query(Conversation).filter(Conversation.id == message.conversation_id).with_for_update().one()
    message = db.query(Message).filter(Message.id == message_id).with_for_update().one()
    if message.delivery_status != "PENDING":
        raise AgentStateError("outbound message is not claimable")
    if not load_state(conversation).automated_reply_allowed:
        message.delivery_status = "CANCELLED"
        db.flush()
        raise ReplyNotAuthorized("conversation no longer permits automated replies")
    message.delivery_status = "CLAIMED"
    db.flush()
    return message


def record_provider_acceptance(db: Session, message_id: int, accepted_at: datetime | None = None, delivered: bool = False) -> Message:
    """Transition CLAIMED -> PROVIDER_ACCEPTED/DELIVERED and account once."""
    accepted_at = accepted_at or datetime.now(timezone.utc)
    message = db.query(Message).filter(Message.id == message_id).one()
    conversation = db.query(Conversation).filter(Conversation.id == message.conversation_id).with_for_update().one()
    message = db.query(Message).filter(Message.id == message_id).with_for_update().one()
    if message.delivery_status in {"PROVIDER_ACCEPTED", "DELIVERED"}:
        return message
    if message.delivery_status != "CLAIMED":
        raise AgentStateError("only claimed messages can be provider-accepted")
    if not load_state(conversation).automated_reply_allowed:
        message.delivery_status = "CANCELLED"
        db.flush()
        raise ReplyNotAuthorized("conversation no longer permits automated replies")
    if message.message_kind == "reminder":
        _validate_reminder_deadline(message.response_deadline, accepted_at)
    message.delivery_status = "DELIVERED" if delivered else "PROVIDER_ACCEPTED"
    message.provider_accepted_at = accepted_at
    if delivered:
        message.delivered_at = accepted_at
    state = load_state(conversation)
    if message.message_kind == "clarification":
        accept_clarification(state, "provider-accepted clarification", accepted_at)
    elif message.message_kind == "reminder":
        accept_reminder(state, message.response_deadline, accepted_at)
    save_state(conversation, state)
    db.flush()
    return message


def mark_outbound_failed(db: Session, message_id: int, reason: str) -> Message:
    message = db.query(Message).filter(Message.id == message_id).one()
    db.query(Conversation).filter(Conversation.id == message.conversation_id).with_for_update().one()
    message = db.query(Message).filter(Message.id == message_id).with_for_update().one()
    if message.delivery_status in {"PROVIDER_ACCEPTED", "DELIVERED", "CANCELLED", "FAILED"}:
        return message
    message.delivery_status = "FAILED"
    message.failed_at = datetime.now(timezone.utc)
    message.failure_reason = reason
    db.flush()
    return message
