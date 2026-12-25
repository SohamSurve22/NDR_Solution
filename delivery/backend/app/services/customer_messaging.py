from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.agent.delivery import queue_automated_reply
from app.agent.orchestrator import AgentOrchestrator, DeterministicMockIntentProvider
from app.agent.policy import PolicyEngine
from app.agent.schemas import AgentDecision, DecisionType
from app.api.schemas import InboundMessageCreate
from app.core.security import decrypt_text, encrypt_text, phone_hmac
from app.models import AuditLog, Conversation, Message


class ConversationNotFoundError(ValueError):
    """The requested conversation does not exist."""


class MessageConflictError(ValueError):
    """The channel message ID or channel conflicts with existing data."""


@dataclass(frozen=True)
class MessageProcessingResult:
    message: Message
    created: bool
    decision: AgentDecision | None = None
    outbound_message: Message | None = None


def _customer_phone_hmac(conversation: Conversation) -> str:
    private_data = conversation.shipment.private_data
    if private_data is None:
        raise MessageConflictError("conversation has no customer identity")
    if private_data.customer_phone_hmac:
        return private_data.customer_phone_hmac
    return phone_hmac(decrypt_text(private_data.encrypted_phone))


def _cancel_pending_outbound(db: Session, conversation_id: int) -> None:
    db.query(Message).filter(
        Message.conversation_id == conversation_id,
        Message.direction == "OUTBOUND",
        Message.delivery_status.in_(("PENDING", "CLAIMED")),
    ).update({Message.delivery_status: "CANCELLED"}, synchronize_session="fetch")


def _audit_processing(
    db: Session,
    inbound: Message,
    decision: AgentDecision,
    outbound: Message | None,
) -> None:
    db.add(
        AuditLog(
            actor="AGENT",
            action="customer_message_processed",
            entity_type="Message",
            entity_id=str(inbound.id),
            details={
                "direction": "INBOUND",
                "intent": decision.intent.value if decision.intent else None,
                "decision_type": decision.decision_type.value,
                "reason_code": decision.reason_code,
                "outbound_message_id": outbound.id if outbound else None,
            },
        )
    )


def process_inbound_message(
    db: Session,
    conversation_id: int,
    payload: InboundMessageCreate,
    *,
    intent_provider: DeterministicMockIntentProvider | None = None,
    policy: PolicyEngine | None = None,
) -> MessageProcessingResult:
    """Persist and process one inbound message in the caller-owned transaction."""
    conversation = (
        db.query(Conversation)
        .filter(Conversation.id == conversation_id)
        .with_for_update()
        .one_or_none()
    )
    if conversation is None:
        raise ConversationNotFoundError("conversation not found")
    if payload.channel != (conversation.channel or "webchat"):
        raise MessageConflictError("message channel does not match the conversation")

    existing = (
        db.query(Message)
        .filter(Message.channel_message_id == payload.channel_message_id)
        .one_or_none()
    )
    if existing is not None:
        if existing.conversation_id != conversation_id or existing.direction != "INBOUND":
            raise MessageConflictError("channel_message_id belongs to another message")
        return MessageProcessingResult(message=existing, created=False)

    inbound = Message(
        conversation_id=conversation_id,
        direction="INBOUND",
        encrypted_body=encrypt_text(payload.text),
        channel_message_id=payload.channel_message_id,
        delivery_status="RECEIVED",
        message_kind="inbound",
    )
    db.add(inbound)
    db.flush()

    orchestrator = AgentOrchestrator(
        db=db,
        intent_provider=intent_provider or DeterministicMockIntentProvider(),
        policy=policy or PolicyEngine(),
    )
    decision = orchestrator.process(
        conversation_id,
        payload.text,
        customer_phone_hmac=_customer_phone_hmac(conversation),
    )

    if decision.decision_type == DecisionType.OPT_OUT:
        _cancel_pending_outbound(db, conversation_id)

    outbound = None
    if decision.automated_message_permitted:
        outbound = queue_automated_reply(db, conversation_id, decision)

    _audit_processing(db, inbound, decision, outbound)
    db.flush()
    return MessageProcessingResult(
        message=inbound,
        created=True,
        decision=decision,
        outbound_message=outbound,
    )
