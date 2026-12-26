from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.agent.exceptions import AgentStateError, ReplyNotAuthorized
from app.models import Conversation, CustomerOptout, Message, ResolutionAction


class ConversationStatus(str, Enum):
    ACTIVE = "active"
    AWAITING_CUSTOMER = "awaiting_customer"
    HUMAN_TAKEOVER = "human_takeover"
    CLOSED = "closed"


class ResolutionStatus(str, Enum):
    UNRESOLVED = "unresolved"
    AWAITING_CUSTOMER = "awaiting_customer"
    ACTION_PENDING = "action_pending"
    RESCHEDULED = "rescheduled"
    ADDRESS_UPDATED = "address_updated"
    ADDRESS_VALIDATION_PENDING = "address_validation_pending"
    ADDRESS_VALIDATION_FAILED = "address_validation_failed"
    PREPAID = "prepaid"
    RTO = "rto"
    OPTED_OUT = "opted_out"


class TakeoverReason(str, Enum):
    CUSTOMER_REQUESTED = "customer_requested"
    REPEATED_AMBIGUITY = "repeated_ambiguity"
    TMS_FAILURE = "tms_failure"
    UNSUPPORTED_REQUEST = "unsupported_request"
    OPERATOR_REQUESTED = "operator_requested"


@dataclass
class ConversationState:
    conversation_status: ConversationStatus = ConversationStatus.ACTIVE
    resolution_status: ResolutionStatus = ResolutionStatus.UNRESOLVED
    pending_action: dict[str, Any] | None = None
    clarification_request: str | None = None
    clarification_attempts: int = 0
    reminder_sent: bool = False
    reminder_deadline: datetime | None = None
    reminder_accepted_at: datetime | None = None
    takeover_reason: TakeoverReason | None = None
    takeover_at: datetime | None = None
    takeover_operator_id: str | None = None
    handback_at: datetime | None = None
    handback_operator_id: str | None = None

    @property
    def automated_processing_allowed(self) -> bool:
        return self.conversation_status not in {ConversationStatus.HUMAN_TAKEOVER, ConversationStatus.CLOSED} and self.resolution_status != ResolutionStatus.OPTED_OUT

    @property
    def automated_reply_allowed(self) -> bool:
        return self.automated_processing_allowed


def load_state(conversation: Conversation) -> ConversationState:
    status = str(conversation.status or "OPEN").lower()
    if status in {"open", "active"}:
        conversation_status = ConversationStatus.ACTIVE
    elif status == "awaiting_customer":
        conversation_status = ConversationStatus.AWAITING_CUSTOMER
    elif status in {"human_takeover", "human"} or conversation.human_takeover:
        conversation_status = ConversationStatus.HUMAN_TAKEOVER
    else:
        conversation_status = ConversationStatus.CLOSED
    return ConversationState(
        conversation_status=conversation_status,
        resolution_status=ResolutionStatus(conversation.resolution_status or ResolutionStatus.UNRESOLVED.value),
        pending_action=conversation.pending_action,
        clarification_request=(conversation.clarification_request or {}).get("text") if conversation.clarification_request else None,
        clarification_attempts=conversation.clarification_attempts or 0,
        reminder_sent=bool(conversation.reminder_sent),
        reminder_deadline=conversation.reminder_deadline,
        reminder_accepted_at=conversation.reminder_accepted_at,
        takeover_reason=TakeoverReason(conversation.takeover_reason) if conversation.takeover_reason else None,
        takeover_at=conversation.takeover_at,
        takeover_operator_id=conversation.takeover_operator_id,
        handback_at=conversation.handback_at,
        handback_operator_id=conversation.handback_operator_id,
    )


def save_state(conversation: Conversation, state: ConversationState) -> None:
    conversation.status = state.conversation_status.value
    conversation.human_takeover = state.conversation_status == ConversationStatus.HUMAN_TAKEOVER
    conversation.resolution_status = state.resolution_status.value
    conversation.pending_action = state.pending_action
    conversation.clarification_request = {"text": state.clarification_request} if state.clarification_request else None
    conversation.clarification_attempts = state.clarification_attempts
    conversation.reminder_sent = state.reminder_sent
    conversation.reminder_deadline = state.reminder_deadline
    conversation.reminder_accepted_at = state.reminder_accepted_at
    conversation.takeover_reason = state.takeover_reason.value if state.takeover_reason else None
    conversation.takeover_at = state.takeover_at
    conversation.takeover_operator_id = state.takeover_operator_id
    conversation.handback_at = state.handback_at
    conversation.handback_operator_id = state.handback_operator_id


def take_over(db: Session, conversation_id: int, reason: TakeoverReason, operator_id: str | None = None, now: datetime | None = None) -> ConversationState:
    now = now or datetime.now(timezone.utc)
    conversation = db.query(Conversation).filter(Conversation.id == conversation_id).with_for_update().one()
    state = load_state(conversation)
    if state.resolution_status == ResolutionStatus.OPTED_OUT or state.conversation_status == ConversationStatus.CLOSED:
        raise AgentStateError("conversation cannot be taken over")
    state.conversation_status = ConversationStatus.HUMAN_TAKEOVER
    state.takeover_reason, state.takeover_at, state.takeover_operator_id = reason, now, operator_id
    # Cancel all unsent outbound rows while the conversation lock is held. The
    # dispatcher must honor this status and re-check it before provider calls.
    db.query(Message).filter(
        Message.conversation_id == conversation_id,
        Message.direction == "OUTBOUND",
        Message.delivery_status.in_(("PENDING", "CLAIMED")),
        # Human takeover invalidates only automated replies. A queued
        # operator message remains available to the operator.
        or_(Message.message_kind.is_(None), Message.message_kind != "operator"),
    ).update({Message.delivery_status: "CANCELLED"}, synchronize_session="fetch")
    # Pending automated actions must not remain executable after takeover.
    # EXECUTING is deliberately left untouched: its external call is already
    # in flight and must be reconciled by its owner rather than cancelled
    # optimistically.
    db.query(ResolutionAction).filter(
        ResolutionAction.conversation_id == conversation_id,
        ResolutionAction.status.in_(("PENDING", "REQUIRES_RECONCILIATION")),
    ).update({
        ResolutionAction.status: "FAILED",
        ResolutionAction.error_code: "operator_takeover_invalidated",
    }, synchronize_session=False)
    save_state(conversation, state)
    db.flush()
    return state


def hand_back(db: Session, conversation_id: int, operator_id: str, now: datetime | None = None) -> ConversationState:
    now = now or datetime.now(timezone.utc)
    conversation = db.query(Conversation).filter(Conversation.id == conversation_id).with_for_update().one()
    state = load_state(conversation)
    if state.conversation_status != ConversationStatus.HUMAN_TAKEOVER:
        raise AgentStateError("conversation is not under human takeover")
    if state.resolution_status in {ResolutionStatus.OPTED_OUT,} or state.conversation_status == ConversationStatus.CLOSED:
        raise AgentStateError("conversation cannot resume")
    state.conversation_status = ConversationStatus.AWAITING_CUSTOMER if state.clarification_request else ConversationStatus.ACTIVE
    state.handback_at, state.handback_operator_id = now, operator_id
    if state.pending_action:
        state.pending_action = {
            **state.pending_action,
            "status": "cancelled",
            "cancellation_reason": "operator_handback",
            "cancelled_at": now.isoformat(),
        }
    db.query(ResolutionAction).filter(
        ResolutionAction.conversation_id == conversation_id,
        ResolutionAction.status == "PENDING",
    ).update({
        ResolutionAction.status: "CANCELLED",
        ResolutionAction.error_code: "operator_handback_invalidated",
    }, synchronize_session=False)
    save_state(conversation, state)
    db.flush()
    return state


def authorize_automated_reply(db: Session, conversation_id: int) -> None:
    """Final persisted-state gate; callers must invoke this at delivery boundary."""
    conversation = db.query(Conversation).filter(Conversation.id == conversation_id).with_for_update().one()
    state = load_state(conversation)
    if not state.automated_reply_allowed:
        raise ReplyNotAuthorized("conversation no longer permits automated replies")


def record_customer_optout(db: Session, phone_hmac: str, source: str = "AGENT") -> CustomerOptout:
    """Persist an opt-out using the existing HMAC-only customer identity field."""
    existing = db.query(CustomerOptout).filter(CustomerOptout.customer_phone_hmac == phone_hmac).one_or_none()
    if existing is not None:
        return existing
    optout = CustomerOptout(customer_phone_hmac=phone_hmac, source=source)
    db.add(optout)
    db.flush()
    return optout


def customer_is_opted_out(db: Session, phone_hmac: str) -> bool:
    return db.query(CustomerOptout.id).filter(CustomerOptout.customer_phone_hmac == phone_hmac).first() is not None


def accept_clarification(state: ConversationState, text: str, accepted_at: datetime | None = None) -> None:
    """Apply provider-acceptance accounting for one clarification."""
    state.clarification_attempts += 1
    state.clarification_request = text
    state.conversation_status = ConversationStatus.AWAITING_CUSTOMER


def accept_reminder(state: ConversationState, deadline: datetime, accepted_at: datetime | None = None) -> None:
    """Apply provider-acceptance accounting for one reminder."""
    if deadline is None:
        raise ValueError("reminder response deadline is required")
    accepted_at = accepted_at or datetime.now(timezone.utc)
    if deadline <= accepted_at:
        raise ValueError("reminder response deadline must be later than acceptance")
    state.reminder_sent = True
    state.reminder_deadline = deadline
    state.reminder_accepted_at = accepted_at


def mark_clarification_sent(state: ConversationState, text: str) -> None:
    # Backwards-compatible name; callers should invoke this only after the
    # delivery boundary reports acceptance.
    accept_clarification(state, text)
