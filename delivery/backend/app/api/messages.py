from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.schemas import InboundMessageCreate, InboundMessageResponse
from app.core.database import get_db
from app.services.customer_messaging import (
    ConversationNotFoundError,
    MessageConflictError,
    process_inbound_message,
)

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
            )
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
            outbound_message_id=result.outbound_message.id if result.outbound_message else None,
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
