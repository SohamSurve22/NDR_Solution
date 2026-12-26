from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.schemas import DemoConversationResponse, NdrEventCreate
from app.core.auth import access_token_ttl_seconds, issue_conversation_access_token
from app.core.database import get_db
from app.core.security import encrypt_text
from app.models import Message
from app.services.ndr_ingestion import NdrConflictError, ingest_ndr_event
from app.services.ndr_poller import build_initial_ndr_message

router = APIRouter(prefix="/api/v1/demo", tags=["demo"])


@router.post("/conversations", response_model=DemoConversationResponse, status_code=status.HTTP_201_CREATED)
def create_demo_conversation(db: Session = Depends(get_db)) -> DemoConversationResponse:
    """Create a fresh, isolated demo shipment and conversation through ingestion."""
    suffix = uuid4().hex[:8].upper()
    payload = NdrEventCreate(
        ndr_id=f"DELLIVERY-DEMO-NDR-{suffix}",
        awb=f"DELLIVERY-DEMO-AWB-{suffix}",
        brand="Dellivery Demo",
        reason_code="CUSTOMER_NOT_REACHABLE",
        courier_remark="Demo shipment",
        attempt_no=1,
        attempted_at=datetime.now(timezone.utc),
        payment_mode="COD",
        cod_amount="399.00",
        customer={"name": "Demo Customer", "phone": "9876543210", "preferred_language": "en"},
        address={"line1": "Demo Street", "city": "Pune", "pincode": "411001"},
        items=[{"sku": "DEMO-ITEM", "name": "Demo Item", "qty": 1}],
    )
    try:
        result = ingest_ndr_event(db, payload)
        greeting = build_initial_ndr_message(
            reason_code=payload.reason_code,
            language=payload.customer.preferred_language,
            brand=payload.brand,
            payment_mode=payload.payment_mode,
            cod_amount=payload.cod_amount,
        )
        db.add(
            Message(
                conversation_id=result.conversation.id,
                direction="OUTBOUND",
                encrypted_body=encrypt_text(greeting),
                channel_message_id=f"demo-init-{result.conversation.id}",
                delivery_status="PENDING",
                message_kind="initial_ndr",
            )
        )
        result.conversation.last_message_at = datetime.now(timezone.utc)
        access_token = issue_conversation_access_token(db, result.conversation.id)
        db.commit()
        from app.api.realtime import notify_operator_dashboard
        notify_operator_dashboard("dashboard.updated", result.conversation.id)
        return DemoConversationResponse(
            conversation_id=result.conversation.id,
            brand=result.shipment.brand,
            status=result.conversation.status,
            resolution_status=result.conversation.resolution_status,
            customer_access_token=access_token,
            access_token_expires_in=access_token_ttl_seconds(),
        )
    except NdrConflictError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Demo shipment conflicts with existing data") from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Unable to initialize demo conversation") from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Unable to initialize demo conversation") from exc
