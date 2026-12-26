from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Mapping, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session, sessionmaker

from app.agent.delivery import queue_automated_reply
from app.agent.exceptions import ReplyNotAuthorized
from app.agent.schemas import ActionPayload, AgentDecision, DecisionType, is_placeholder_text
from app.agent.state import ResolutionStatus, load_state, save_state
from app.core.database import SessionLocal
from app.core.security import encrypt_text
from app.models import Conversation, Message, ResolutionAction, Shipment


IST = ZoneInfo("Asia/Kolkata")
ACTIVE_ACTION_STATUSES = ("PENDING", "EXECUTING", "REQUIRES_RECONCILIATION")
INELIGIBLE_SHIPMENT_STATUSES = {"DELIVERED", "CANCELLED", "RTO", "RESCHEDULED"}


class ResolutionConflictError(ValueError):
    """The requested resolution conflicts with conversation or shipment state."""


class ResolutionActionStatus(str, Enum):
    PENDING = "PENDING"
    EXECUTING = "EXECUTING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    REQUIRES_RECONCILIATION = "REQUIRES_RECONCILIATION"


class TmsOutcome(str, Enum):
    CONFIRMED = "confirmed"
    REQUEST_ACCEPTED = "request_accepted"
    DEFINITIVE_FAILURE = "definitive_failure"
    RATE_LIMITED = "rate_limited"
    TRANSIENT_FAILURE = "transient_failure"
    TIMEOUT = "timeout"
    UNKNOWN = "unknown"
    PAYMENT_LINK_GENERATED = "payment_link_generated"


@dataclass(frozen=True)
class TmsReattemptRequest:
    date: date
    slot: str
    note: str


@dataclass(frozen=True)
class TmsAddressRequest:
    line1: str
    city: str
    landmark: str | None
    pincode: str


@dataclass(frozen=True)
class TmsPincodeResult:
    serviceable: bool
    error_code: str | None = None


@dataclass(frozen=True)
class TmsResult:
    outcome: TmsOutcome
    http_status: int | None = None
    tms_reference: str | None = None
    error_code: str | None = None
    retry_after_seconds: int | None = None
    trace_id: str = ""
    raw_body: Mapping[str, Any] | None = None
    payment_link: str | None = None


class TmsAdapter(Protocol):
    def reattempt(
        self,
        *,
        awb: str,
        request: TmsReattemptRequest,
        idempotency_key: str,
    ) -> TmsResult: ...

    def get_shipment(self, *, awb: str) -> Mapping[str, Any]: ...

    def check_pincode(self, *, pincode: str) -> TmsPincodeResult: ...

    def update_address(
        self,
        *,
        awb: str,
        request: TmsAddressRequest,
        idempotency_key: str,
    ) -> TmsResult: ...

    def request_payment_link(self, *, awb: str, idempotency_key: str) -> TmsResult: ...

    def rto(self, *, awb: str, reason: str, idempotency_key: str) -> TmsResult: ...

    def opt_out(self, *, awb: str, idempotency_key: str) -> TmsResult: ...


@dataclass
class MockTMSAdapter:
    """Deterministic adapter double; it never makes network calls."""

    outcome: TmsOutcome = TmsOutcome.CONFIRMED
    http_status: int | None = 200
    tms_reference: str | None = "MOCK-REATTEMPT"
    error_code: str | None = None
    retry_after_seconds: int | None = None
    serviceable: bool = True
    payment_outcome: TmsOutcome = TmsOutcome.PAYMENT_LINK_GENERATED
    payment_link: str | None = "https://mock.invalid/payment"
    calls: list[tuple[str, str]] = field(default_factory=list)
    _results_by_key: dict[str, TmsResult] = field(default_factory=dict, init=False)

    def reattempt(
        self,
        *,
        awb: str,
        request: TmsReattemptRequest,
        idempotency_key: str,
    ) -> TmsResult:
        if idempotency_key in self._results_by_key:
            return self._results_by_key[idempotency_key]
        self.calls.append((awb, idempotency_key))
        result = TmsResult(
            outcome=self.outcome,
            http_status=self.http_status,
            tms_reference=self.tms_reference,
            error_code=self.error_code,
            retry_after_seconds=self.retry_after_seconds,
            trace_id=f"mock-{len(self.calls)}",
            raw_body=None,
        )
        self._results_by_key[idempotency_key] = result
        return result

    def get_shipment(self, *, awb: str) -> Mapping[str, Any]:
        return {"awb": awb, "status": "unknown", "timeline": []}

    def check_pincode(self, *, pincode: str) -> TmsPincodeResult:
        return TmsPincodeResult(
            serviceable=self.serviceable,
            error_code=None if self.serviceable else "pincode_unserviceable",
        )

    def update_address(
        self,
        *,
        awb: str,
        request: TmsAddressRequest,
        idempotency_key: str,
    ) -> TmsResult:
        return self.reattempt(
            awb=awb,
            request=TmsReattemptRequest(date=date.today(), slot="address", note="address update"),
            idempotency_key=idempotency_key,
        )

    def request_payment_link(self, *, awb: str, idempotency_key: str) -> TmsResult:
        if idempotency_key in self._results_by_key:
            return self._results_by_key[idempotency_key]
        self.calls.append((awb, idempotency_key))
        result = TmsResult(
            outcome=self.payment_outcome,
            http_status=200,
            tms_reference="MOCK-PAYMENT",
            error_code=None,
            trace_id=f"mock-{len(self.calls)}",
            payment_link=self.payment_link if self.payment_outcome == TmsOutcome.PAYMENT_LINK_GENERATED else None,
        )
        self._results_by_key[idempotency_key] = result
        return result

    def rto(self, *, awb: str, reason: str, idempotency_key: str) -> TmsResult:
        return self.reattempt(
            awb=awb,
            request=TmsReattemptRequest(date=date.today(), slot="rto", note=reason),
            idempotency_key=idempotency_key,
        )

    def opt_out(self, *, awb: str, idempotency_key: str) -> TmsResult:
        if idempotency_key in self._results_by_key:
            return self._results_by_key[idempotency_key]
        self.calls.append((awb, idempotency_key))
        result = TmsResult(
            outcome=self.outcome,
            http_status=self.http_status,
            tms_reference="MOCK-OPTOUT",
            error_code=self.error_code,
            retry_after_seconds=self.retry_after_seconds,
            trace_id=f"mock-{len(self.calls)}",
            raw_body={"status": "opted_out"},
        )
        self._results_by_key[idempotency_key] = result
        return result


def classify_http_result(status_code: int, retry_after_seconds: int | None = None) -> TmsResult:
    """Classify transport status without asserting undocumented response fields."""
    if 200 <= status_code < 300:
        return TmsResult(
            outcome=TmsOutcome.UNKNOWN,
            http_status=status_code,
            error_code="unverified_http_success",
        )
    if status_code == 400:
        return TmsResult(outcome=TmsOutcome.DEFINITIVE_FAILURE, http_status=status_code, error_code="http_400")
    if status_code == 429:
        return TmsResult(
            outcome=TmsOutcome.RATE_LIMITED,
            http_status=status_code,
            error_code="http_429",
            retry_after_seconds=retry_after_seconds,
        )
    if status_code >= 500:
        return TmsResult(outcome=TmsOutcome.TRANSIENT_FAILURE, http_status=status_code, error_code=f"http_{status_code}")
    return TmsResult(outcome=TmsOutcome.DEFINITIVE_FAILURE, http_status=status_code, error_code=f"http_{status_code}")


def _today(today: date | None = None) -> date:
    return today or datetime.now(IST).date()


def _idempotency_key(conversation_id: int, action: ActionPayload) -> str:
    canonical = json.dumps(
        {
            "conversation_id": conversation_id,
            "action": action.action,
            "date": action.requested_delivery_date.isoformat() if action.requested_delivery_date else None,
            "slot": action.requested_time_slot.value if action.requested_time_slot else None,
            "address": action.address.model_dump(mode="json") if action.address else None,
            "pincode": action.pincode,
            "payment_preference": action.payment_preference,
            "confirmation": action.confirmation,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    prefix = "reschedule" if action.action == "reschedule_delivery" else action.action
    return prefix + "-" + hashlib.sha256(canonical.encode()).hexdigest()


def validate_reschedule(
    db: Session,
    conversation_id: int,
    action: ActionPayload,
    *,
    today: date | None = None,
) -> tuple[Conversation, Shipment]:
    if action.action != "reschedule_delivery":
        raise ResolutionConflictError("only reschedule_delivery is supported in Stage 3A")
    if action.requested_delivery_date is None or action.requested_time_slot is None:
        raise ResolutionConflictError("rescheduling requires date and delivery slot")
    current = _today(today)
    if action.requested_delivery_date < current or action.requested_delivery_date > current + timedelta(days=3):
        raise ResolutionConflictError("reschedule date must be today through three days ahead")
    if action.requested_delivery_date.weekday() == 6:
        raise ResolutionConflictError("Sunday rescheduling is unavailable")

    conversation = (
        db.query(Conversation)
        .filter(Conversation.id == conversation_id)
        .with_for_update()
        .one_or_none()
    )
    if conversation is None:
        raise ResolutionConflictError("conversation not found")
    state = load_state(conversation)
    if not state.automated_processing_allowed:
        raise ResolutionConflictError("conversation does not permit automated processing")
    shipment = (
        db.query(Shipment)
        .filter(Shipment.id == conversation.shipment_id)
        .with_for_update()
        .one()
    )
    if (shipment.status or "").upper() in INELIGIBLE_SHIPMENT_STATUSES:
        raise ResolutionConflictError("shipment is not eligible for rescheduling")
    return conversation, shipment


def create_pending_reschedule_action(
    db: Session,
    conversation_id: int,
    action: ActionPayload,
    *,
    today: date | None = None,
) -> tuple[ResolutionAction, bool]:
    return create_pending_resolution_action(db, conversation_id, action, today=today)


def validate_resolution_action(
    db: Session,
    conversation_id: int,
    action: ActionPayload,
    *,
    today: date | None = None,
) -> tuple[Conversation, Shipment]:
    if action.action == "reschedule_delivery":
        return validate_reschedule(db, conversation_id, action, today=today)
    if action.action not in {"validate_address", "switch_to_prepaid", "rto"}:
        raise ResolutionConflictError("unsupported resolution action")
    conversation = (
        db.query(Conversation).filter(Conversation.id == conversation_id).with_for_update().one_or_none()
    )
    if conversation is None:
        raise ResolutionConflictError("conversation not found")
    if not load_state(conversation).automated_processing_allowed:
        raise ResolutionConflictError("conversation does not permit automated processing")
    shipment = db.query(Shipment).filter(Shipment.id == conversation.shipment_id).with_for_update().one()
    if (shipment.status or "").upper() in INELIGIBLE_SHIPMENT_STATUSES:
        raise ResolutionConflictError("shipment is not eligible for this action")
    if action.action == "switch_to_prepaid" and shipment.payment_mode.upper() != "COD":
        raise ResolutionConflictError("only COD shipments can switch to prepaid")
    if action.action == "validate_address" and (
        action.address is None
        or is_placeholder_text(action.address.line1)
        or is_placeholder_text(action.address.city)
        or is_placeholder_text(action.pincode)
    ):
        raise ResolutionConflictError("address correction requires line1, city and pincode")
    if action.action == "rto" and action.confirmation != "yes":
        raise ResolutionConflictError("RTO requires explicit confirmation")
    return conversation, shipment


def create_pending_resolution_action(
    db: Session,
    conversation_id: int,
    action: ActionPayload,
    *,
    today: date | None = None,
) -> tuple[ResolutionAction, bool]:
    """Create one pending action without committing the caller's transaction."""
    conversation, shipment = validate_resolution_action(db, conversation_id, action, today=today)
    key = _idempotency_key(conversation_id, action)
    existing = db.query(ResolutionAction).filter(ResolutionAction.idempotency_key == key).one_or_none()
    if existing is not None:
        return existing, False
    active = (
        db.query(ResolutionAction)
        .filter(
            ResolutionAction.conversation_id == conversation_id,
            ResolutionAction.status.in_(ACTIVE_ACTION_STATUSES),
        )
        .first()
    )
    if active is not None:
        raise ResolutionConflictError("another resolution action is already active")
    row = ResolutionAction(
        conversation_id=conversation_id,
        action_type=action.action,
        encrypted_payload=encrypt_text(json.dumps(action.model_dump(mode="json"), sort_keys=True)),
        idempotency_key=key,
        status=ResolutionActionStatus.PENDING.value,
        attempt_count=0,
    )
    db.add(row)
    db.flush()
    return row, True


def claim_resolution_action(
    db: Session,
    action_id: int,
    now: datetime | None = None,
    allow_reconciliation: bool = False,
) -> tuple[ResolutionAction, bool]:
    now = now or datetime.now(timezone.utc)
    action = db.query(ResolutionAction).filter(ResolutionAction.id == action_id).with_for_update().one()
    if action.status != ResolutionActionStatus.PENDING.value and not (
        allow_reconciliation and action.status == ResolutionActionStatus.REQUIRES_RECONCILIATION.value
    ):
        return action, False
    conversation = db.query(Conversation).filter(Conversation.id == action.conversation_id).with_for_update().one()
    if not load_state(conversation).automated_processing_allowed:
        action.status = ResolutionActionStatus.FAILED.value
        action.error_code = "conversation_not_authorized"
        action.completed_at = now
        db.flush()
        return action, False
    action.status = ResolutionActionStatus.EXECUTING.value
    action.attempt_count = (action.attempt_count or 0) + 1
    action.claimed_at = now
    action.last_attempt_at = now
    db.flush()
    return action, True


def _payload_from_action(action: ResolutionAction) -> ActionPayload:
    if not action.encrypted_payload:
        raise ResolutionConflictError("resolution action has no request payload")
    from app.core.security import decrypt_text

    return ActionPayload.model_validate_json(decrypt_text(action.encrypted_payload))


def _request_from_action(action: ResolutionAction) -> TmsReattemptRequest:
    payload = _payload_from_action(action)
    if payload.action != "reschedule_delivery" or not payload.requested_delivery_date or not payload.requested_time_slot:
        raise ResolutionConflictError("resolution action payload is incomplete")
    return TmsReattemptRequest(
        date=payload.requested_delivery_date,
        slot=payload.requested_time_slot.value,
        note="Customer requested delivery rescheduling",
    )


def _response_decision(text: str, reason: str) -> AgentDecision:
    return AgentDecision(
        decision_type=DecisionType.NO_ACTION,
        customer_response=text,
        reason_code=reason,
        automated_message_permitted=True,
    )


_SAFE_RESPONSE_KEYS = frozenset({
    "ok",
    "success",
    "status",
    "state",
    "id",
    "reference",
    "tms_reference",
    "reattempt_id",
    "request_id",
    "ndr_id",
    "awb",
    "slot",
    "date",
    "mode",
    "payment_mode",
    "opted_out",
    "error",
    "code",
    "message",
})


def sanitize_tms_response_summary(raw_body: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Keep only non-PII scalar status/reference fields from a TMS response."""
    if not isinstance(raw_body, Mapping):
        return None
    summary: dict[str, Any] = {}
    for key, value in raw_body.items():
        key_str = str(key)
        if key_str.lower() not in _SAFE_RESPONSE_KEYS:
            continue
        if value is None or isinstance(value, (bool, int, float)):
            summary[key_str] = value
        elif isinstance(value, str):
            summary[key_str] = value[:200]
        elif isinstance(value, Mapping) and key_str.lower() == "error":
            nested = {
                str(k): (str(v)[:200] if isinstance(v, str) else v)
                for k, v in value.items()
                if str(k).lower() in {"code", "message", "type"}
                and (v is None or isinstance(v, (bool, int, float, str)))
            }
            if nested:
                summary[key_str] = nested
    return summary or None


def finalize_resolution_action(db: Session, action_id: int, result: TmsResult) -> ResolutionAction:
    action = db.query(ResolutionAction).filter(ResolutionAction.id == action_id).with_for_update().one()
    if action.status != ResolutionActionStatus.EXECUTING.value:
        return action
    conversation = db.query(Conversation).filter(Conversation.id == action.conversation_id).with_for_update().one()
    shipment = db.query(Shipment).filter(Shipment.id == conversation.shipment_id).with_for_update().one()
    state = load_state(conversation)

    if not state.automated_processing_allowed:
        action.status = ResolutionActionStatus.FAILED.value
        action.error_code = "conversation_not_authorized"
        action.completed_at = datetime.now(timezone.utc)
        db.flush()
        return action

    action.tms_reference = result.tms_reference
    action.tms_http_status = result.http_status
    action.trace_id = (result.trace_id or "")[:200] or None
    action.tms_response_summary = sanitize_tms_response_summary(result.raw_body)
    action.error_code = result.error_code
    now = datetime.now(timezone.utc)
    payload = _payload_from_action(action)
    action_name = action.action_type
    if result.outcome == TmsOutcome.CONFIRMED and action_name == "reschedule_delivery":
        action.status = ResolutionActionStatus.SUCCEEDED.value
        action.completed_at = now
        shipment.status = "RESCHEDULED"
        state.resolution_status = ResolutionStatus.RESCHEDULED
        state.pending_action = {**(state.pending_action or {}), "status": "succeeded"}
        save_state(conversation, state)
        response = _response_decision(
            "Your delivery has been rescheduled successfully.",
            "reschedule_succeeded",
        )
    elif result.outcome == TmsOutcome.CONFIRMED and action_name == "validate_address":
        private_data = shipment.private_data
        if private_data is None or payload.address is None or payload.pincode is None:
            raise ResolutionConflictError("shipment private data is unavailable")
        private_data.encrypted_address_line1 = encrypt_text(payload.address.line1)
        private_data.encrypted_city = encrypt_text(payload.address.city or "")
        private_data.encrypted_pincode = encrypt_text(payload.pincode)
        action.status = ResolutionActionStatus.SUCCEEDED.value
        action.completed_at = now
        state.resolution_status = ResolutionStatus.ADDRESS_UPDATED
        state.pending_action = {**(state.pending_action or {}), "status": "succeeded"}
        save_state(conversation, state)
        response = _response_decision("Your delivery address has been updated.", "address_updated")
    elif result.outcome == TmsOutcome.CONFIRMED and action_name == "switch_to_prepaid":
        action.status = ResolutionActionStatus.SUCCEEDED.value
        action.completed_at = now
        shipment.payment_mode = "PREPAID"
        shipment.cod_amount = None
        state.resolution_status = ResolutionStatus.PREPAID
        state.pending_action = {**(state.pending_action or {}), "status": "succeeded"}
        save_state(conversation, state)
        response = _response_decision("Your payment was confirmed and this delivery is now prepaid.", "prepaid_confirmed")
    elif result.outcome == TmsOutcome.CONFIRMED and action_name == "rto":
        action.status = ResolutionActionStatus.SUCCEEDED.value
        action.completed_at = now
        shipment.status = "RTO"
        state.resolution_status = ResolutionStatus.RTO
        state.pending_action = {**(state.pending_action or {}), "status": "succeeded"}
        save_state(conversation, state)
        response = _response_decision("I have confirmed the return of this shipment for review.", "rto_confirmed")
    elif result.outcome == TmsOutcome.PAYMENT_LINK_GENERATED and action_name == "switch_to_prepaid":
        action.status = ResolutionActionStatus.REQUIRES_RECONCILIATION.value
        action.error_code = "payment_pending"
        state.pending_action = {**(state.pending_action or {}), "status": "payment_pending"}
        save_state(conversation, state)
        link_text = f" Please complete payment using this link: {result.payment_link}" if result.payment_link else ""
        response = _response_decision(
            "Your payment link is ready, but the shipment will remain COD until payment is confirmed." + link_text,
            "payment_pending",
        )
    elif result.outcome == TmsOutcome.REQUEST_ACCEPTED:
        action.status = ResolutionActionStatus.REQUIRES_RECONCILIATION.value
        action.error_code = action.error_code or "request_accepted_pending_confirmation"
        state.pending_action = {**(state.pending_action or {}), "status": "requires_reconciliation"}
        save_state(conversation, state)
        response = _response_decision(
            "Your request was accepted and is awaiting confirmation from the delivery system.",
            f"{action_name}_accepted_pending_confirmation",
        )
    elif result.outcome == TmsOutcome.DEFINITIVE_FAILURE:
        action.status = ResolutionActionStatus.FAILED.value
        action.completed_at = now
        state.pending_action = {**(state.pending_action or {}), "status": "failed"}
        save_state(conversation, state)
        response = _response_decision(
            "I could not complete that request. Our support team can help you.",
            f"{action_name}_failed",
        )
    else:
        action.status = ResolutionActionStatus.REQUIRES_RECONCILIATION.value
        action.error_code = action.error_code or result.outcome.value
        state.pending_action = {**(state.pending_action or {}), "status": "requires_reconciliation"}
        save_state(conversation, state)
        response = _response_decision(
            "I could not confirm that request yet. Our support team will check it before sending an update.",
            f"{action_name}_requires_reconciliation",
        )

    if state.automated_reply_allowed:
        try:
            queue_automated_reply(db, conversation.id, response)
        except ReplyNotAuthorized:
            pass
    db.flush()
    return action


def execute_resolution_action(
    action_id: int,
    adapter: TmsAdapter,
    *,
    session_factory: sessionmaker = SessionLocal,
    reconcile: bool = False,
) -> ResolutionAction:
    """Claim, execute outside a transaction, and finalize one action."""
    with session_factory() as db:
        action, claimed = claim_resolution_action(db, action_id, allow_reconciliation=reconcile)
        db.commit()
        if not claimed:
            return action
        action_id = action.id
        awb = action.conversation.shipment.awb
        payload = _payload_from_action(action)
        idempotency_key = action.idempotency_key

    try:
        if payload.action == "reschedule_delivery":
            result = adapter.reattempt(
                awb=awb,
                request=_request_from_action(action),
                idempotency_key=idempotency_key,
            )
        elif payload.action == "validate_address":
            if payload.address is None or payload.pincode is None:
                raise ResolutionConflictError("address action payload is incomplete")
            serviceability = adapter.check_pincode(pincode=payload.pincode)
            if not serviceability.serviceable:
                result = TmsResult(
                    outcome=TmsOutcome.DEFINITIVE_FAILURE,
                    error_code=serviceability.error_code or "pincode_unserviceable",
                )
            else:
                result = adapter.update_address(
                    awb=awb,
                    request=TmsAddressRequest(
                        line1=payload.address.line1,
                        city=payload.address.city or "",
                        landmark=payload.address.landmark,
                        pincode=payload.pincode,
                    ),
                    idempotency_key=idempotency_key,
                )
        elif payload.action == "switch_to_prepaid":
            result = adapter.request_payment_link(awb=awb, idempotency_key=idempotency_key)
        elif payload.action == "rto":
            result = adapter.rto(awb=awb, reason="Customer explicitly confirmed order was not theirs", idempotency_key=idempotency_key)
        else:
            raise ResolutionConflictError("unsupported resolution action")
    except TimeoutError:
        result = TmsResult(outcome=TmsOutcome.TIMEOUT, error_code="timeout")
    except ResolutionConflictError:
        raise
    except Exception:
        result = TmsResult(outcome=TmsOutcome.UNKNOWN, error_code="unknown_adapter_error")

    with session_factory() as db:
        action = finalize_resolution_action(db, action_id, result)
        db.commit()
        return action
