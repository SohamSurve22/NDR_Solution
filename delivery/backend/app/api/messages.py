from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.operator_auth import require_customer_conversation
from app.api.schemas import InboundMessageCreate, InboundMessageResponse
from app.core.database import get_db
from app.core.security import decrypt_text
from app.core.tms import create_tms_adapter
from app.models import AuditLog, Conversation, Message
from app.services.customer_messaging import (
    ConversationNotFoundError,
    MessageConflictError,
    process_inbound_message,
)
from app.services.resolution_engine import execute_resolution_action


def _execute_with_configured_adapter(action_id: int) -> None:
    adapter = create_tms_adapter()
    try:
        execute_resolution_action(action_id, adapter)
    finally:
        if hasattr(adapter, "close"):
            adapter.close()


def _notify_tms_opt_out(db: Session, conversation_id: int) -> None:
    conversation = db.get(Conversation, conversation_id)
    if conversation is None or conversation.shipment is None:
        return
    adapter = create_tms_adapter()
    try:
        result = adapter.opt_out(
            awb=conversation.shipment.awb,
            idempotency_key=f"opt-out-{conversation_id}",
        )
        db.add(
            AuditLog(
                actor="TMS",
                action="tms_opt_out_writeback",
                entity_type="CONVERSATION",
                entity_id=str(conversation_id),
                details={
                    "outcome": result.outcome.value,
                    "http_status": result.http_status,
                    "error_code": result.error_code,
                    "trace_id": result.trace_id or None,
                },
            )
        )
        db.commit()
    except Exception:
        db.rollback()
    finally:
        if hasattr(adapter, "close"):
            adapter.close()

router = APIRouter(prefix="/api/v1", tags=["messages"])


@router.post(
    "/conversations/{conversation_id}/messages",
    response_model=InboundMessageResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_inbound_message(
    conversation_id: int,
    payload: InboundMessageCreate,
    response: Response,
    _principal=Depends(require_customer_conversation),
    db: Session = Depends(get_db),
) -> InboundMessageResponse:
    try:
        result = process_inbound_message(db, conversation_id, payload)
        db.commit()
        if not result.created:
            response.status_code = status.HTTP_200_OK
            return InboundMessageResponse(
                message_id=result.message.id,
                conversation_id=conversation_id,
                created=False,
                processing_status="already_processed",
                action=result.action,
                action_status="already_processed" if result.action else None,
            )
        if result.resolution_action is not None:
            _execute_with_configured_adapter(result.resolution_action.id)
            db.expire_all()
            outbound = (
                db.query(Message)
                .filter(Message.conversation_id == conversation_id, Message.direction == "OUTBOUND")
                .order_by(Message.id.desc())
                .first()
            )
        else:
            outbound = result.outbound_message
        if result.decision is not None and result.decision.decision_type.value == "opt_out":
            _notify_tms_opt_out(db, conversation_id)
        from app.api.realtime import notify_operator_dashboard
        notify_operator_dashboard("dashboard.updated", conversation_id)
        current_conversation = db.get(Conversation, conversation_id)
        decision = result.decision
        blocked = decision is not None and not decision.automated_message_permitted
        return InboundMessageResponse(
            message_id=result.message.id,
            conversation_id=conversation_id,
            created=True,
            processing_status="blocked" if blocked else "processed",
            intent=decision.intent.value if decision and decision.intent else None,
            decision_type=decision.decision_type.value if decision else None,
            reason_code=decision.reason_code if decision else None,
            outbound_message_id=outbound.id if outbound else None,
            resolution_action_id=result.resolution_action.id if result.resolution_action else None,
            action=result.action,
            action_status="applied" if result.action else None,
            assistant_message=decrypt_text(outbound.encrypted_body) if outbound else None,
            conversation_status=current_conversation.status if current_conversation else None,
            resolution_status=current_conversation.resolution_status if current_conversation else None,
        )
    except ConversationNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MessageConflictError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="channel_message_id conflicts with existing data") from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Unable to process customer message") from exc
