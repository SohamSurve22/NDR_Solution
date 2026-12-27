"""Read-only shipment status lookup for authenticated customer conversations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.agent.schemas import ActionPayload
from app.core.security import decrypt_text
from app.models import Conversation, NdrEvent, ResolutionAction, Shipment
from app.services.resolution_engine import ResolutionActionStatus, TmsAdapter
from app.services.tms_http import TmsReadError


@dataclass(frozen=True)
class ShipmentStatusSnapshot:
    found: bool
    shipment_status: str | None = None
    payment_mode: str | None = None
    latest_ndr_reason: str | None = None
    rescheduled_date: str | None = None
    rescheduled_slot: str | None = None
    tms_status: str | None = None


def _extract_reschedule_details(action: ResolutionAction | None) -> tuple[str | None, str | None]:
    if action is None or not action.encrypted_payload:
        return None, None
    try:
        payload = ActionPayload.model_validate_json(decrypt_text(action.encrypted_payload))
    except Exception:
        return None, None
    date_str = payload.requested_delivery_date.isoformat() if payload.requested_delivery_date else None
    slot_str = payload.requested_time_slot.value if payload.requested_time_slot else None
    return date_str, slot_str


def get_shipment_status(
    conversation_id: int,
    db: Session,
    tms_adapter: TmsAdapter | None = None,
) -> ShipmentStatusSnapshot:
    """Read-only status lookup scoped strictly to ``conversation_id``.

    Queries persisted Shipment, NdrEvent, and ResolutionAction rows, and
    optionally reads GET /v1/shipments/{awb} when ``tms_adapter`` is supplied.
    Never modifies database state and never executes TMS write operations.
    """
    conversation = db.get(Conversation, conversation_id)
    if conversation is None or conversation.shipment is None:
        return ShipmentStatusSnapshot(found=False)

    shipment: Shipment = conversation.shipment
    latest_ndr = (
        db.query(NdrEvent)
        .filter(NdrEvent.shipment_id == shipment.id)
        .order_by(NdrEvent.attempt_no.desc(), NdrEvent.id.desc())
        .first()
    )
    latest_reschedule = (
        db.query(ResolutionAction)
        .filter(
            ResolutionAction.conversation_id == conversation_id,
            ResolutionAction.action_type == "reschedule_delivery",
            ResolutionAction.status == ResolutionActionStatus.SUCCEEDED.value,
        )
        .order_by(ResolutionAction.id.desc())
        .first()
    )
    rescheduled_date, rescheduled_slot = _extract_reschedule_details(latest_reschedule)

    tms_status: str | None = None
    if tms_adapter is not None and hasattr(tms_adapter, "get_shipment"):
        try:
            body = tms_adapter.get_shipment(awb=shipment.awb)
            if isinstance(body, dict) and isinstance(body.get("status"), str):
                candidate = body["status"].strip().upper()
                if candidate and candidate != "UNKNOWN":
                    tms_status = candidate
        except (TmsReadError, Exception):
            tms_status = None

    local_status = (shipment.status or "").strip().upper() or None
    # Preserve authoritative local resolution states over stale remote statuses.
    if local_status in {"RESCHEDULED", "RTO", "DELIVERED", "CANCELLED"}:
        effective_status = local_status
    elif tms_status == "DELIVERED":
        effective_status = "DELIVERED"
    else:
        effective_status = local_status or tms_status

    return ShipmentStatusSnapshot(
        found=True,
        shipment_status=effective_status,
        payment_mode=(shipment.payment_mode or "").strip().upper() or None,
        latest_ndr_reason=latest_ndr.reason_code if latest_ndr else None,
        rescheduled_date=rescheduled_date,
        rescheduled_slot=rescheduled_slot,
        tms_status=tms_status,
    )


def format_shipment_status_response(snapshot: ShipmentStatusSnapshot) -> str:
    if not snapshot.found or not snapshot.shipment_status:
        return "I couldn't retrieve the latest shipment status right now. Please try again shortly."

    status = snapshot.shipment_status
    if status == "DELIVERED":
        return "Your shipment is marked as delivered."
    if status == "RTO":
        return "Your shipment is marked for return to origin (RTO)."
    if status == "RESCHEDULED":
        if snapshot.rescheduled_date and snapshot.rescheduled_slot:
            return (
                f"Your delivery has been rescheduled for {snapshot.rescheduled_date} "
                f"({snapshot.rescheduled_slot}), subject to carrier confirmation."
            )
        return "Your delivery has been rescheduled, subject to carrier confirmation."
    if status == "NDR_PENDING":
        reason = snapshot.latest_ndr_reason.replace("_", " ").lower() if snapshot.latest_ndr_reason else "delivery attempt failed"
        return (
            f"Your order is currently marked as having a delivery issue. "
            f"The latest recorded reason is {reason}. Would you like to arrange another delivery attempt?"
        )
    return f"Your shipment's current recorded status is {status.replace('_', ' ').lower()}."
