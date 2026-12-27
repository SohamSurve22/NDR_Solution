from __future__ import annotations

import os
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.agent.delivery import queue_automated_reply
from app.agent.gemini import GeminiIntentProvider
from app.agent.orchestrator import AgentOrchestrator, DeterministicMockIntentProvider
from app.agent.policy import PolicyEngine
from app.agent.schemas import AgentDecision, DecisionType
from app.agent.state import ConversationStatus, ResolutionStatus, TakeoverReason, customer_is_opted_out, load_state, record_customer_optout, save_state, take_over
from app.api.schemas import InboundMessageCreate
from app.core.security import decrypt_text, encrypt_text, phone_hmac
from app.models import AuditLog, Conversation, Message
from app.services.resolution_engine import create_pending_resolution_action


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
    resolution_action: object | None = None
    action: str | None = None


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

    channel_message_id = payload.context_id if payload.action else payload.channel_message_id

    existing = (
        db.query(Message)
        .filter(Message.channel_message_id == channel_message_id)
        .one_or_none()
    )
    if existing is not None:
        if existing.conversation_id != conversation_id or existing.direction != "INBOUND":
            raise MessageConflictError("channel_message_id belongs to another message")
        action = existing.message_kind.removeprefix("customer_action:") if existing.message_kind and existing.message_kind.startswith("customer_action:") else None
        return MessageProcessingResult(message=existing, created=False, action=action)

    inbound = Message(
        conversation_id=conversation_id,
        direction="INBOUND",
        encrypted_body=encrypt_text(payload.text or f"[{payload.action}]"),
        channel_message_id=channel_message_id,
        delivery_status="RECEIVED",
        message_kind=f"customer_action:{payload.action}" if payload.action else "inbound",
    )
    db.add(inbound)
    db.flush()

    if payload.action is not None:
        phone = _customer_phone_hmac(conversation)
        if payload.action == "OPT_OUT":
            record_customer_optout(db, phone, source="CUSTOMER_ACTION")
            state = load_state(conversation)
            state.resolution_status = ResolutionStatus.OPTED_OUT
            state.conversation_status = ConversationStatus.CLOSED
            save_state(conversation, state)
            _cancel_pending_outbound(db, conversation_id)
            decision = AgentDecision(decision_type=DecisionType.OPT_OUT, reason_code="customer_action_opt_out", automated_message_permitted=False)
            db.add(AuditLog(actor="CUSTOMER", action="customer_opt_out", entity_type="CONVERSATION", entity_id=str(conversation_id), details={"source": "structured_action"}))
        else:
            if not customer_is_opted_out(db, phone):
                if load_state(conversation).conversation_status != ConversationStatus.HUMAN_TAKEOVER:
                    take_over(db, conversation_id, TakeoverReason.CUSTOMER_REQUESTED)
                decision = AgentDecision(decision_type=DecisionType.ESCALATE_TO_HUMAN, customer_response="I will connect this conversation to our support team.", reason_code="customer_requested", automated_message_permitted=False)
                db.add(AuditLog(actor="CUSTOMER", action="conversation_takeover", entity_type="CONVERSATION", entity_id=str(conversation_id), details={"reason": TakeoverReason.CUSTOMER_REQUESTED.value, "source": "structured_action"}))
            else:
                decision = AgentDecision(decision_type=DecisionType.NO_ACTION, reason_code="customer_opted_out", automated_message_permitted=False)
        _audit_processing(db, inbound, decision, None)
        db.flush()
        return MessageProcessingResult(message=inbound, created=True, decision=decision, action=payload.action)

    deterministic_fallback = DeterministicMockIntentProvider()
    tms_adapter = None
    if os.getenv("TMS_ADAPTER", "mock").strip().lower() == "real":
        from app.core.tms import create_tms_adapter
        tms_adapter = create_tms_adapter()
    try:
        orchestrator = AgentOrchestrator(
            db=db,
            intent_provider=intent_provider or GeminiIntentProvider(fallback=deterministic_fallback),
            policy=policy or PolicyEngine(),
            tms_adapter=tms_adapter,
        )
        decision = orchestrator.process(
            conversation_id,
            payload.text,
            customer_phone_hmac=_customer_phone_hmac(conversation),
        )
    finally:
        if tms_adapter is not None and hasattr(tms_adapter, "close"):
            tms_adapter.close()

    if decision.decision_type == DecisionType.OPT_OUT:
        _cancel_pending_outbound(db, conversation_id)

    outbound = None
    resolution_action = None
    if (
        decision.decision_type == DecisionType.EXECUTE_ACTION
        and decision.action_payload is not None
        and decision.action_payload.action in {"reschedule_delivery", "validate_address", "switch_to_prepaid", "rto"}
    ):
        resolution_action, _ = create_pending_resolution_action(
            db,
            conversation_id,
            decision.action_payload,
        )
    elif decision.automated_message_permitted:
        outbound = queue_automated_reply(db, conversation_id, decision)

    _audit_processing(db, inbound, decision, outbound)
    db.flush()
    return MessageProcessingResult(
        message=inbound,
        created=True,
        decision=decision,
        outbound_message=outbound,
        resolution_action=resolution_action,
    )
