from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.schemas import NdrEventCreate, NdrEventResponse
from app.core.database import get_db
from app.services.ndr_ingestion import NdrConflictError, ingest_ndr_event

router = APIRouter(prefix="/api/v1", tags=["ndr-events"])


@router.post(
    "/ndr-events",
    response_model=NdrEventResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_ndr_event(payload: NdrEventCreate, db: Session = Depends(get_db)) -> NdrEventResponse:
    try:
        result = ingest_ndr_event(db, payload)
        db.commit()
        return NdrEventResponse(
            ndr_event_id=result.ndr_event.id,
            shipment_id=result.shipment.id,
            conversation_id=result.conversation.id,
            created=result.created,
            processing_status="created" if result.created else "already_exists",
        )
    except NdrConflictError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="NDR event conflicts with existing data") from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Unable to persist NDR event") from exc
