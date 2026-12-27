import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.agent.exceptions import AgentStateError, ReplyNotAuthorized
from app.agent.state import TakeoverReason, hand_back, take_over
from app.api.operator_auth import require_operator
from app.api.schemas import (
    OperatorActionListResponse,
    OperatorActionView,
    OperatorConversationDetail,
    OperatorConversationListResponse,
    OperatorConversationSummary,
    OperatorMessageCreate,
    OperatorMessageResponse,
    OperatorMessageView,
    OperatorOverviewResponse,
    OperatorTakeoverRequest,
    SimulateCustomerResponse,
)
from app.core.auth import access_token_ttl_seconds, issue_conversation_access_token
from app.core.database import get_db
from app.core.security import decrypt_text, encrypt_text
from app.models import AuditLog, Conversation, Message, NdrEvent, ResolutionAction, Shipment


router = APIRouter(prefix="/api/v1/operator", tags=["operator"], dependencies=[Depends(require_operator)])


def _page(page: int, page_size: int) -> tuple[int, int]:
    if page < 1 or page_size < 1 or page_size > 100:
        raise HTTPException(status_code=422, detail="page must be >= 1 and page_size must be 1-100")
    return (page - 1) * page_size, page_size


def _iso(value):
    return value.isoformat() if value else None


def _safe_text(value: str) -> str:
    """Conservative operator redaction for decrypted message content."""
    lowered = value.lower()
    if any(term in lowered for term in ("address", "pincode", "pin code", "phone", "mobile", "my name")):
        return "[customer content redacted]"
    value = re.sub(r"(?<!\d)\+?\d[\d\s-]{8,}\d(?!\d)", "[redacted number]", value)
    value = re.sub(r"(?<!\d)\d{6}(?!\d)", "[redacted pincode]", value)
    return value if len(value) <= 1000 else value[:997] + "..."


def _safe_details(value):
    if isinstance(value, dict):
        return {str(k): _safe_details(v) for k, v in value.items() if str(k).lower() not in {"phone", "address", "pincode", "encrypted_payload", "payment_link"}}
    if isinstance(value, list):
        return [_safe_details(item) for item in value]
    if isinstance(value, str):
        return _safe_text(value)
    return value


def _mask_awb(awb: str) -> str:
    value = (awb or "").strip()
    if len(value) <= 4:
        return "****"
    return f"***{value[-4:]}"


def _latest_ndr_reason(shipment: Shipment) -> str | None:
    if not shipment.ndr_events:
        return None
    latest = max(shipment.ndr_events, key=lambda event: (event.attempt_no or 0, event.id or 0))
    return latest.reason_code


def _writeback_summary(actions: list[ResolutionAction]) -> tuple[str | None, bool]:
    if not actions:
        return None, False
    latest = max(actions, key=lambda item: item.id or 0)
    needs_intervention = latest.status in {"FAILED", "REQUIRES_RECONCILIATION"}
    return latest.status, needs_intervention


def _action_view(action: ResolutionAction, awb: str) -> dict:
    return {
        "action_id": action.id,
        "conversation_id": action.conversation_id,
        "awb": awb,
        "awb_masked": _mask_awb(awb),
        "action_type": action.action_type,
        "status": action.status,
        "attempt_count": action.attempt_count,
        "error_code": action.error_code,
        "tms_reference": action.tms_reference,
        "tms_http_status": action.tms_http_status,
        "trace_id": action.trace_id,
        "tms_response_summary": _safe_details(action.tms_response_summary) if action.tms_response_summary else None,
        "created_at": action.created_at,
        "completed_at": action.completed_at,
    }


@router.get("/overview", response_model=OperatorOverviewResponse)
def overview(db: Session = Depends(get_db)):
    total = db.query(func.count(Shipment.id)).join(NdrEvent, NdrEvent.shipment_id == Shipment.id).scalar() or 0
    pending_ndrs = db.query(func.count(func.distinct(Shipment.id))).join(
        NdrEvent, NdrEvent.shipment_id == Shipment.id
    ).filter(Shipment.status == "NDR_PENDING").scalar() or 0
    rescued = db.query(func.count(func.distinct(ResolutionAction.conversation_id))).filter(
        ResolutionAction.status == "SUCCEEDED",
        ResolutionAction.action_type.in_((
            "reschedule_delivery",
            "validate_address",
            "switch_to_prepaid",
            "RESCHEDULE",
            "ADDRESS_CORRECTION",
            "SWITCH_TO_PREPAID",
        )),
    ).scalar() or 0
    pending = db.query(func.count(ResolutionAction.id)).filter(ResolutionAction.status.in_(("PENDING", "EXECUTING", "REQUIRES_RECONCILIATION"))).scalar() or 0
    failed = db.query(func.count(ResolutionAction.id)).filter(ResolutionAction.status == "FAILED").scalar() or 0
    active = db.query(func.count(Conversation.id)).filter(
        Conversation.status.in_(("OPEN", "ACTIVE", "AWAITING_CUSTOMER")),
        Conversation.resolution_status != "opted_out",
    ).scalar() or 0
    rate = round((rescued / total * 100) if total else 0.0, 2)
    contacted = db.query(func.count(func.distinct(Conversation.shipment_id))).join(
        Message, Message.conversation_id == Conversation.id
    ).filter(
        Message.direction == "OUTBOUND",
        Message.delivery_status.in_(("DELIVERED", "PROVIDER_ACCEPTED")),
    ).scalar() or 0
    resolved_statuses = ("rescheduled", "address_updated", "prepaid", "rto", "opted_out")
    resolved_rows = db.query(Conversation).filter(
        or_(Conversation.status == "CLOSED", Conversation.resolution_status.in_(resolved_statuses))
    ).all()
    resolved = len(resolved_rows)
    durations: list[float] = []
    for conv in resolved_rows:
        started = conv.started_at
        if started is None:
            continue
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        ended = conv.resolved_at
        if ended is None:
            completed_times = [a.completed_at for a in conv.actions if a.completed_at is not None]
            ended = max(completed_times) if completed_times else None
        if ended is None:
            continue
        if ended.tzinfo is None:
            ended = ended.replace(tzinfo=timezone.utc)
        delta = (ended - started).total_seconds()
        if delta >= 0:
            durations.append(delta)
    median_seconds: float | None = None
    if durations:
        durations.sort()
        mid = len(durations) // 2
        if len(durations) % 2 == 1:
            median_seconds = round(durations[mid], 2)
        else:
            median_seconds = round((durations[mid - 1] + durations[mid]) / 2, 2)
    return {
        "total_ndr_shipments": total,
        "pending_ndrs": pending_ndrs,
        "contacted_shipments": contacted,
        "resolved_shipments": resolved,
        "rescued_shipments": rescued,
        "pending_resolutions": pending,
        "failed_resolutions": failed,
        "active_conversations": active,
        "rescue_rate_percent": rate,
        "median_time_to_resolve_seconds": median_seconds,
        "estimated_rto_cost_avoided": {"actual": False, "low_inr": rescued * 150, "high_inr": rescued * 200, "midpoint_inr": rescued * 175},
        "cost_per_rescued_shipment": {"actual": False, "low_inr": 150, "high_inr": 200, "estimate_inr": 175, "basis": "estimated avoided RTO cost; no recorded cost field exists"},
    }


@router.get("/conversations", response_model=OperatorConversationListResponse)
def conversations(
    page: int = Query(1),
    page_size: int = Query(25),
    filter: str | None = Query(None),
    reason: str | None = Query(None),
    search: str | None = Query(None),
    sort: str = Query("latest"),
    db: Session = Depends(get_db),
):
    offset, limit = _page(page, page_size)
    query = db.query(Conversation, Shipment).join(Shipment, Shipment.id == Conversation.shipment_id)
    if filter == "active": query = query.filter(Conversation.status.in_(("OPEN", "ACTIVE", "AWAITING_CUSTOMER")))
    elif filter == "resolved": query = query.filter(or_(Conversation.status == "CLOSED", Conversation.resolution_status.in_(("rescheduled", "address_updated", "prepaid", "rto"))))
    elif filter in {"escalated", "human_takeover"}: query = query.filter(Conversation.human_takeover.is_(True))
    elif filter == "opt_out": query = query.filter(Conversation.resolution_status == "opted_out")
    elif filter: raise HTTPException(status_code=422, detail="unsupported conversation filter")
    if reason:
        query = query.filter(
            Shipment.id.in_(
                db.query(NdrEvent.shipment_id).filter(NdrEvent.reason_code == reason.strip().upper())
            )
        )
    if search: query = query.filter(or_(Shipment.awb.ilike(f"%{search.strip()}%"), Shipment.brand.ilike(f"%{search.strip()}%")))
    total = query.count()
    activity_ts = func.coalesce(Conversation.last_message_at, Conversation.started_at)
    order_clauses = (
        (activity_ts.asc().nullsfirst(), Conversation.id.asc())
        if sort == "oldest"
        else (activity_ts.desc().nullslast(), Conversation.id.desc())
    )
    rows = query.order_by(*order_clauses).offset(offset).limit(limit).all()
    items = []
    for c, s in rows:
        writeback_status, needs_intervention = _writeback_summary(list(c.actions))
        items.append({
            "conversation_id": c.id,
            "shipment_id": s.id,
            "awb": s.awb,
            "awb_masked": _mask_awb(s.awb),
            "brand": s.brand,
            "ndr_reason": _latest_ndr_reason(s),
            "shipment_status": s.status,
            "conversation_status": c.status,
            "resolution_status": c.resolution_status,
            "tms_writeback_status": writeback_status,
            "needs_intervention": needs_intervention or bool(c.human_takeover),
            "human_takeover": bool(c.human_takeover),
            "last_activity": c.last_message_at or c.started_at,
        })
    return {"items": items, "page": page, "page_size": page_size, "total": total}
    items = []
    for c, s in rows:
        writeback_status, needs_intervention = _writeback_summary(list(c.actions))
        items.append({
            "conversation_id": c.id,
            "shipment_id": s.id,
            "awb": s.awb,
            "awb_masked": _mask_awb(s.awb),
            "brand": s.brand,
            "ndr_reason": _latest_ndr_reason(s),
            "conversation_status": c.status,
            "resolution_status": c.resolution_status,
            "tms_writeback_status": writeback_status,
            "needs_intervention": needs_intervention or bool(c.human_takeover),
            "human_takeover": bool(c.human_takeover),
            "last_activity": c.last_message_at or c.started_at,
        })
    return {"items": items, "page": page, "page_size": page_size, "total": total}


@router.get("/conversations/{conversation_id}", response_model=OperatorConversationDetail)
def conversation_detail(conversation_id: int, db: Session = Depends(get_db)):
    row = db.query(Conversation, Shipment).join(Shipment, Shipment.id == Conversation.shipment_id).filter(Conversation.id == conversation_id).one_or_none()
    if row is None: raise HTTPException(status_code=404, detail="conversation not found")
    conversation, shipment = row
    messages = []
    for message in sorted(conversation.messages, key=lambda item: (item.created_at or datetime.min.replace(tzinfo=timezone.utc), item.id)):
        try: body = "[customer message protected]" if message.direction == "INBOUND" else _safe_text(decrypt_text(message.encrypted_body))
        except (RuntimeError, ValueError): body = "[message unavailable]"
        messages.append({"message_id": message.id, "direction": message.direction, "delivery_status": message.delivery_status, "message_kind": message.message_kind, "created_at": message.created_at, "body": body})
    actions = [_action_view(action, shipment.awb) for action in sorted(conversation.actions, key=lambda item: item.id)]
    writeback_status, needs_intervention = _writeback_summary(list(conversation.actions))
    audits = []
    for audit in db.query(AuditLog).filter(AuditLog.entity_type == "CONVERSATION", AuditLog.entity_id == str(conversation_id)).order_by(AuditLog.created_at.asc()).all():
        audits.append({"audit_id": audit.id, "actor": audit.actor, "action": audit.action, "created_at": audit.created_at, "details": _safe_details(audit.details or {})})
    return {
        "conversation_id": conversation.id,
        "shipment_id": shipment.id,
        "awb": shipment.awb,
        "awb_masked": _mask_awb(shipment.awb),
        "brand": shipment.brand,
        "ndr_reason": _latest_ndr_reason(shipment),
        "shipment_status": shipment.status,
        "payment_mode": shipment.payment_mode,
        "conversation_status": conversation.status,
        "resolution_status": conversation.resolution_status,
        "tms_writeback_status": writeback_status,
        "needs_intervention": needs_intervention or bool(conversation.human_takeover),
        "human_takeover": bool(conversation.human_takeover),
        "messages": messages,
        "actions": actions,
        "audits": audits,
    }


@router.get("/actions", response_model=OperatorActionListResponse)
def actions(page: int = Query(1), page_size: int = Query(25), status_filter: str | None = Query(None, alias="status"), action_type: str | None = Query(None), db: Session = Depends(get_db)):
    offset, limit = _page(page, page_size)
    query = db.query(ResolutionAction, Shipment).join(Conversation, Conversation.id == ResolutionAction.conversation_id).join(Shipment, Shipment.id == Conversation.shipment_id)
    if status_filter: query = query.filter(ResolutionAction.status == status_filter.upper())
    if action_type: query = query.filter(ResolutionAction.action_type == action_type)
    total = query.count()
    rows = query.order_by(ResolutionAction.created_at.desc(), ResolutionAction.id.desc()).offset(offset).limit(limit).all()
    return {"items": [_action_view(action, shipment.awb) for action, shipment in rows], "page": page, "page_size": page_size, "total": total}


def _conversation_or_404(db: Session, conversation_id: int) -> Conversation:
    conversation = db.query(Conversation).filter(Conversation.id == conversation_id).one_or_none()
    if conversation is None: raise HTTPException(status_code=404, detail="conversation not found")
    return conversation


@router.post("/conversations/{conversation_id}/takeover")
def takeover(conversation_id: int, payload: OperatorTakeoverRequest, operator: str = Depends(require_operator), db: Session = Depends(get_db)):
    try: reason = TakeoverReason(payload.reason)
    except ValueError as exc: raise HTTPException(status_code=422, detail="unsupported takeover reason") from exc
    try:
        state = take_over(db, conversation_id, reason, operator_id=operator)
        db.add(AuditLog(actor=f"operator:{operator}", action="conversation_takeover", entity_type="CONVERSATION", entity_id=str(conversation_id), details={"reason": reason.value}))
        db.commit()
        return {"conversation_id": conversation_id, "status": state.conversation_status.value, "human_takeover": True}
    except AgentStateError as exc: db.rollback(); raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc: db.rollback(); raise HTTPException(status_code=503, detail="unable to take over conversation") from exc


@router.post("/conversations/{conversation_id}/handback")
def handback(conversation_id: int, operator: str = Depends(require_operator), db: Session = Depends(get_db)):
    try:
        state = hand_back(db, conversation_id, operator_id=operator)
        db.add(AuditLog(actor=f"operator:{operator}", action="conversation_handback", entity_type="CONVERSATION", entity_id=str(conversation_id), details={}))
        db.commit()
        return {"conversation_id": conversation_id, "status": state.conversation_status.value, "human_takeover": False}
    except AgentStateError as exc: db.rollback(); raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc: db.rollback(); raise HTTPException(status_code=503, detail="unable to hand back conversation") from exc


@router.post("/conversations/{conversation_id}/messages", response_model=OperatorMessageResponse, status_code=status.HTTP_201_CREATED)
def operator_message(conversation_id: int, payload: OperatorMessageCreate, operator: str = Depends(require_operator), db: Session = Depends(get_db)):
    conversation = _conversation_or_404(db, conversation_id)
    if not conversation.human_takeover or conversation.status != "human_takeover":
        raise HTTPException(status_code=409, detail="conversation must be under human takeover")
    message = Message(conversation_id=conversation_id, direction="OUTBOUND", encrypted_body=encrypt_text(payload.text), channel_message_id=f"operator-{operator}-{datetime.now(timezone.utc).timestamp()}", delivery_status="PENDING", message_kind="operator")
    db.add(message)
    db.add(AuditLog(actor=f"operator:{operator}", action="operator_message_queued", entity_type="CONVERSATION", entity_id=str(conversation_id), details={"message_kind": "operator"}))
    try:
        db.flush(); db.commit()
    except IntegrityError as exc: db.rollback(); raise HTTPException(status_code=409, detail="operator message could not be queued") from exc
    return {"message_id": message.id, "conversation_id": conversation_id, "delivery_status": message.delivery_status}


@router.post("/conversations/{conversation_id}/simulate-customer", response_model=SimulateCustomerResponse)
def simulate_customer(conversation_id: int, operator: str = Depends(require_operator), db: Session = Depends(get_db)):
    conversation = _conversation_or_404(db, conversation_id)
    if conversation.status == "closed" or conversation.resolution_status == "opted_out":
        raise HTTPException(status_code=409, detail="closed or opted-out conversations cannot be simulated")
    token = issue_conversation_access_token(db, conversation_id)
    db.add(
        AuditLog(
            actor=f"operator:{operator}",
            action="customer_simulation_started",
            entity_type="CONVERSATION",
            entity_id=str(conversation_id),
            details={},
        )
    )
    db.commit()
    return {
        "conversation_id": conversation_id,
        "customer_access_token": token,
        "access_token_expires_in": access_token_ttl_seconds(),
    }
