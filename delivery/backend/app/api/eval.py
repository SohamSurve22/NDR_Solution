"""Synchronous evaluation hooks (exact contract preserved, flag-gated).

When ``EVAL_TMS_ADAPTER`` (or ``TMS_ADAPTER``) is ``real``, every evaluation
request instantiates a request-scoped ``RealTMSAdapter`` authenticated solely
with the evaluator-provided ``tms_api_key``. The key is never persisted to the
database, never written to logs, and never replaced with ``TMS_BEARER_TOKEN``.
"""

from __future__ import annotations

import hashlib
import os
import threading
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.api.schemas import (
    EvalConversationCreate,
    EvalConversationResponse,
    EvalMessage,
    EvalMessageCreate,
    EvalMessagesResponse,
    InboundMessageCreate,
    NdrEventCreate,
)
from app.core.database import get_db
from app.core.security import decrypt_text, encrypt_text
from app.core.tms import DEFAULT_TMS_BASE_URL
from app.models import AuditLog, Conversation, EvalConversation, Message
from app.services.customer_messaging import MessageConflictError, process_inbound_message
from app.services.ndr_ingestion import NdrConflictError, ingest_ndr_event
from app.services.ndr_poller import build_initial_ndr_message
from app.services.resolution_engine import MockTMSAdapter, TmsAdapter, execute_resolution_action
from app.services.tms_http import RealTMSAdapter, TmsReadError

router = APIRouter(prefix="/api/eval", tags=["eval"])

GREETING_TEXT = "Hello! I am the Dellivery NDR assistant. How can I help with your delivery?"

# Process-local, ephemeral key cache so the harness's second call (which omits
# the key header per contract) can reuse the evaluator's own key without ever
# persisting it to PostgreSQL or falling back to the global .env token.
_EPHEMERAL_KEYS_LOCK = threading.Lock()
_EPHEMERAL_KEYS: dict[int, str] = {}


def _enabled() -> bool:
    for name in ("EVAL_API_ENABLED", "EVAL_ENDPOINTS_ENABLED"):
        value = os.getenv(name)
        if value is not None and value.strip():
            return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _require_enabled() -> None:
    if not _enabled():
        raise HTTPException(status_code=404, detail="Not Found")


def _use_real_tms() -> bool:
    mode = os.getenv("EVAL_TMS_ADAPTER")
    if mode is None or not mode.strip():
        mode = os.getenv("TMS_ADAPTER", "mock")
    return mode.strip().lower() == "real"


def _build_eval_adapter(api_key: str) -> TmsAdapter:
    if not _use_real_tms():
        return MockTMSAdapter()
    return RealTMSAdapter(
        base_url=os.getenv("TMS_BASE_URL", DEFAULT_TMS_BASE_URL),
        bearer_token=api_key,
    )


def _store_ephemeral_key(conversation_id: int, api_key: str) -> None:
    with _EPHEMERAL_KEYS_LOCK:
        _EPHEMERAL_KEYS[conversation_id] = api_key


def _get_ephemeral_key(conversation_id: int) -> str | None:
    with _EPHEMERAL_KEYS_LOCK:
        return _EPHEMERAL_KEYS.get(conversation_id)


def _scope_hash(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def _synthetic_phone(scope: str) -> str:
    digits = str(int(scope[:12], 16))[:9].ljust(9, "0")
    return "9" + digits


def _assistant_messages(conversation_id: int, db: Session) -> list[EvalMessage]:
    rows = (
        db.query(Message)
        .filter(
            Message.conversation_id == conversation_id,
            Message.direction == "OUTBOUND",
            Message.message_kind != "operator",
        )
        .order_by(Message.id.asc())
        .all()
    )
    result: list[EvalMessage] = []
    for message in rows:
        if message.delivery_status in {"CANCELLED", "FAILED"}:
            continue
        try:
            result.append(EvalMessage(text=decrypt_text(message.encrypted_body)))
        except (RuntimeError, ValueError):
            continue
    return result


def _map_tms_read_error(error: TmsReadError) -> HTTPException:
    if error.status_code in (401, 403):
        return HTTPException(status_code=401, detail="invalid TMS API key")
    if error.status_code == 404:
        return HTTPException(status_code=404, detail="shipment or NDR not found in TMS")
    if error.status_code == 429:
        return HTTPException(status_code=429, detail="TMS rate limit exceeded")
    if error.error_code in {"invalid_schema", "invalid_json"}:
        return HTTPException(status_code=502, detail="invalid TMS response")
    return HTTPException(status_code=503, detail="unable to fetch NDR data from TMS")


def _fetch_real_ndr_payload(adapter: RealTMSAdapter, awb: str) -> NdrEventCreate:
    try:
        ndr_page = adapter.get_ndr(params={"awb": awb, "per_page": 1})
    except TmsReadError as error:
        raise _map_tms_read_error(error) from error
    records = ndr_page.get("data") or []
    if not records:
        raise HTTPException(status_code=404, detail="no NDR event found for AWB")
    try:
        return NdrEventCreate.model_validate(records[0])
    except ValidationError as exc:
        raise HTTPException(status_code=502, detail="TMS NDR record failed validation") from exc


@router.post("/conversations", response_model=EvalConversationResponse)
def create_eval_conversation(
    payload: EvalConversationCreate,
    db: Session = Depends(get_db),
) -> EvalConversationResponse:
    _require_enabled()
    awb = payload.awb.strip().upper()
    scope = _scope_hash(payload.tms_api_key)
    connection = (
        db.query(EvalConversation)
        .filter(EvalConversation.api_key_hash == scope, EvalConversation.awb == awb)
        .one_or_none()
    )
    if connection is not None:
        if _use_real_tms():
            _store_ephemeral_key(connection.conversation_id, payload.tms_api_key)
        return EvalConversationResponse(
            conversation_id=connection.conversation_id,
            messages=_assistant_messages(connection.conversation_id, db),
        )

    use_real = _use_real_tms()
    if use_real:
        adapter = _build_eval_adapter(payload.tms_api_key)
        try:
            assert isinstance(adapter, RealTMSAdapter)
            ndr_payload = _fetch_real_ndr_payload(adapter, awb)
        finally:
            if hasattr(adapter, "close"):
                adapter.close()
        greeting_text = build_initial_ndr_message(
            reason_code=ndr_payload.reason_code,
            language=ndr_payload.customer.preferred_language,
            brand=ndr_payload.brand,
            payment_mode=ndr_payload.payment_mode,
            cod_amount=ndr_payload.cod_amount,
        )
    else:
        # Mock mode isolates each API key + AWB pair as its own shipment/conversation.
        scoped_awb = f"EVAL-{scope[:12].upper()}-{awb}"[:100]
        phone = _synthetic_phone(scope + awb)
        ndr_payload = NdrEventCreate(
            ndr_id=f"EVAL-{scope[:16].upper()}-{uuid4().hex[:12].upper()}"[:100],
            awb=scoped_awb,
            brand="Eval Brand",
            reason_code="CUSTOMER_NOT_REACHABLE",
            courier_remark="Evaluation conversation",
            attempt_no=1,
            attempted_at=datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc),
            payment_mode="COD",
            cod_amount="499.00",
            customer={"name": "Eval Customer", "phone": phone, "preferred_language": "en"},
            address={"line1": "Eval Street", "city": "Pune", "pincode": "411001"},
            items=[{"sku": "EVAL-SKU", "name": "Eval Item", "qty": 1}],
        )
        greeting_text = GREETING_TEXT

    try:
        result = ingest_ndr_event(db, ndr_payload)
        conversation_id = result.conversation.id
        existing_link = (
            db.query(EvalConversation)
            .filter(EvalConversation.conversation_id == conversation_id)
            .one_or_none()
        )
        if existing_link is None:
            db.add(
                EvalConversation(
                    api_key_hash=scope,
                    awb=awb,
                    conversation_id=conversation_id,
                )
            )
        elif existing_link.api_key_hash != scope:
            db.rollback()
            raise HTTPException(status_code=403, detail="evaluation conversation access denied")

        existing_welcome = (
            db.query(Message.id)
            .filter(
                Message.conversation_id == conversation_id,
                Message.direction == "OUTBOUND",
                Message.message_kind != "operator",
            )
            .first()
        )
        if existing_welcome is None:
            db.add(
                Message(
                    conversation_id=conversation_id,
                    direction="OUTBOUND",
                    encrypted_body=encrypt_text(greeting_text),
                    channel_message_id=f"eval-welcome-{conversation_id}-{uuid4().hex[:8]}",
                    delivery_status="PENDING" if use_real else "SENT",
                    message_kind="response",
                )
            )
        db.commit()
    except HTTPException:
        raise
    except (NdrConflictError, MessageConflictError) as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="unable to create evaluation conversation") from exc
    except Exception:
        db.rollback()
        raise

    if use_real:
        _store_ephemeral_key(conversation_id, payload.tms_api_key)
    return EvalConversationResponse(
        conversation_id=conversation_id,
        messages=_assistant_messages(conversation_id, db),
    )


@router.post("/conversations/{conversation_id}/messages", response_model=EvalMessagesResponse)
def create_eval_message(
    conversation_id: int,
    payload: EvalMessageCreate,
    request: Request,
    db: Session = Depends(get_db),
) -> EvalMessagesResponse:
    _require_enabled()
    conversation = db.get(Conversation, conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="conversation not found")

    api_key = request.headers.get("x-tms-api-key")
    query = db.query(EvalConversation).filter(EvalConversation.conversation_id == conversation_id)
    if api_key:
        query = query.filter(EvalConversation.api_key_hash == _scope_hash(api_key))
    connection = query.one_or_none()
    if connection is None:
        if api_key:
            raise HTTPException(status_code=403, detail="evaluation conversation access denied")
        raise HTTPException(status_code=404, detail="conversation not found")

    use_real = _use_real_tms()
    effective_key = api_key or (_get_ephemeral_key(conversation_id) if use_real else None)
    if use_real and not effective_key:
        raise HTTPException(
            status_code=401,
            detail="TMS API key unavailable for conversation; supply X-TMS-Api-Key header",
        )

    inbound = InboundMessageCreate(
        channel_message_id=f"eval-{uuid4().hex}",
        text=payload.text,
        channel=conversation.channel or "webchat",
    )
    try:
        result = process_inbound_message(db, conversation_id, inbound)
        db.commit()
        if not result.created:
            return EvalMessagesResponse(messages=[])

        outbound: Message | None = result.outbound_message
        if result.resolution_action is not None:
            adapter = _build_eval_adapter(effective_key or "")
            try:
                execute_resolution_action(result.resolution_action.id, adapter)
            finally:
                if hasattr(adapter, "close"):
                    adapter.close()
            db.expire_all()
            outbound = (
                db.query(Message)
                .filter(
                    Message.conversation_id == conversation_id,
                    Message.direction == "OUTBOUND",
                )
                .order_by(Message.id.desc())
                .first()
            )
        elif result.decision is not None and result.decision.decision_type.value == "opt_out" and use_real:
            current_conversation = db.get(Conversation, conversation_id)
            if current_conversation is not None and current_conversation.shipment is not None:
                adapter = _build_eval_adapter(effective_key or "")
                try:
                    tms_result = adapter.opt_out(
                        awb=current_conversation.shipment.awb,
                        idempotency_key=f"eval-opt-out-{conversation_id}",
                    )
                    db.add(
                        AuditLog(
                            actor="TMS",
                            action="tms_opt_out_writeback",
                            entity_type="CONVERSATION",
                            entity_id=str(conversation_id),
                            details={
                                "outcome": tms_result.outcome.value,
                                "http_status": tms_result.http_status,
                                "error_code": tms_result.error_code,
                                "trace_id": tms_result.trace_id or None,
                            },
                        )
                    )
                    db.commit()
                except Exception:
                    db.rollback()
                finally:
                    if hasattr(adapter, "close"):
                        adapter.close()

        messages: list[EvalMessage] = []
        if outbound is not None and outbound.delivery_status not in {"CANCELLED", "FAILED"}:
            try:
                messages.append(EvalMessage(text=decrypt_text(outbound.encrypted_body)))
            except (RuntimeError, ValueError):
                pass
        return EvalMessagesResponse(messages=messages)
    except MessageConflictError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:
        db.rollback()
        raise
