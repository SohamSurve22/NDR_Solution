from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.schemas import NdrEventCreate
from app.core.security import decrypt_text, encrypt_text, phone_hmac
from app.models import (
    AuditLog,
    Conversation,
    NdrEvent,
    Shipment,
    ShipmentItem,
    ShipmentPrivateData,
)


class NdrConflictError(ValueError):
    """The idempotency key or shipment identity conflicts with existing data."""


@dataclass(frozen=True)
class NdrIngestionResult:
    ndr_event: NdrEvent
    shipment: Shipment
    conversation: Conversation
    created: bool


def normalize_phone(phone: str) -> str:
    value = phone.strip().replace(" ", "").replace("-", "")
    if value.startswith("00"):
        value = "+" + value[2:]
    if value.startswith("+91"):
        digits = value[1:]
    elif value.startswith("91") and len(value) == 12:
        digits = value
    elif len(value) == 10 and value.isdigit():
        digits = "91" + value
    else:
        raise ValueError("customer.phone must be a valid Indian phone number")
    if len(digits) != 12 or not digits.isdigit() or digits[2] not in "6789":
        raise ValueError("customer.phone must be a valid Indian phone number")
    return "+" + digits


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _validate_existing_shipment(
    shipment: Shipment, payload: NdrEventCreate, canonical_phone: str
) -> None:
    if shipment.awb != payload.awb:
        raise NdrConflictError("AWB does not match the existing shipment")
    if shipment.brand != payload.brand:
        raise NdrConflictError("brand conflicts with the existing shipment")
    if shipment.payment_mode != payload.payment_mode:
        raise NdrConflictError("payment_mode conflicts with the existing shipment")
    if shipment.cod_amount != payload.cod_amount:
        raise NdrConflictError("cod_amount conflicts with the existing shipment")
    if shipment.private_data is None:
        raise NdrConflictError("existing shipment has no customer identity")
    private_data = shipment.private_data
    stored_phone = decrypt_text(private_data.encrypted_phone)
    stored_name = decrypt_text(private_data.encrypted_name)
    stored_line1 = decrypt_text(private_data.encrypted_address_line1)
    stored_city = decrypt_text(private_data.encrypted_city)
    stored_pincode = decrypt_text(private_data.encrypted_pincode)
    if stored_phone != canonical_phone:
        raise NdrConflictError("customer identity conflicts with the existing AWB")
    if (
        stored_name != payload.customer.name
        or stored_line1 != payload.address.line1
        or stored_city != payload.address.city
        or stored_pincode != payload.address.pincode
    ):
        raise NdrConflictError("customer or address data conflicts with the existing AWB")


def _validate_existing_event(
    event: NdrEvent, payload: NdrEventCreate, canonical_phone: str
) -> NdrIngestionResult:
    shipment = event.shipment
    _validate_existing_shipment(shipment, payload, canonical_phone)
    if event.reason_code != payload.reason_code or event.attempt_no != payload.attempt_no:
        raise NdrConflictError("ndr_id conflicts with the existing event")
    if _utc(event.attempted_at) != _utc(payload.attempted_at):
        raise NdrConflictError("ndr_id conflicts with the existing event timestamp")
    if shipment.conversation is None:
        raise NdrConflictError("existing shipment has no conversation")
    return NdrIngestionResult(event, shipment, shipment.conversation, False)


def _audit(db: Session, payload: NdrEventCreate, event: NdrEvent, shipment: Shipment) -> None:
    db.add(
        AuditLog(
            actor="TMS",
            action="ndr_ingested",
            entity_type="NdrEvent",
            entity_id=str(event.id),
            details={
                "ndr_id": payload.ndr_id,
                "awb": shipment.awb,
                "reason_code": payload.reason_code,
                "created": True,
            },
        )
    )


def ingest_ndr_event(db: Session, payload: NdrEventCreate) -> NdrIngestionResult:
    """Persist one NDR event in the caller-owned transaction.

    The savepoint makes unique-constraint races recoverable without committing
    or rolling back the caller's outer transaction.
    """
    canonical_phone = normalize_phone(payload.customer.phone)
    identity_hmac = phone_hmac(canonical_phone)

    existing = db.query(NdrEvent).filter(NdrEvent.ndr_id == payload.ndr_id).one_or_none()
    if existing is not None:
        return _validate_existing_event(existing, payload, canonical_phone)

    try:
        with db.begin_nested():
            shipment = (
                db.query(Shipment)
                .filter(Shipment.awb == payload.awb)
                .with_for_update()
                .one_or_none()
            )
            if shipment is None:
                shipment = Shipment(
                    awb=payload.awb,
                    brand=payload.brand,
                    payment_mode=payload.payment_mode,
                    cod_amount=payload.cod_amount,
                    status="NDR_PENDING",
                )
                db.add(shipment)
                db.flush()
                db.add(
                    ShipmentPrivateData(
                        shipment_id=shipment.id,
                        encrypted_name=encrypt_text(payload.customer.name),
                        encrypted_phone=encrypt_text(canonical_phone),
                        encrypted_address_line1=encrypt_text(payload.address.line1),
                        encrypted_city=encrypt_text(payload.address.city),
                        encrypted_pincode=encrypt_text(payload.address.pincode),
                        customer_phone_hmac=identity_hmac,
                        preferred_language=payload.customer.preferred_language,
                    )
                )
                db.add_all(
                    [
                        ShipmentItem(
                            shipment_id=shipment.id,
                            sku=item.sku,
                            name=item.name,
                            quantity=item.quantity,
                        )
                        for item in payload.items
                    ]
                )
                conversation = Conversation(
                    shipment_id=shipment.id,
                    channel="webchat",
                    language=payload.customer.preferred_language or "en",
                    status="OPEN",
                )
                db.add(conversation)
                db.flush()
            else:
                _validate_existing_shipment(shipment, payload, canonical_phone)
                conversation = shipment.conversation
                if conversation is None:
                    raise NdrConflictError("existing shipment has no conversation")

            event = NdrEvent(
                ndr_id=payload.ndr_id,
                shipment_id=shipment.id,
                reason_code=payload.reason_code,
                courier_remark=payload.courier_remark,
                attempt_no=payload.attempt_no,
                attempted_at=_utc(payload.attempted_at),
            )
            db.add(event)
            db.flush()
            _audit(db, payload, event, shipment)
            db.flush()
            return NdrIngestionResult(event, shipment, conversation, True)
    except IntegrityError:
        # Another transaction may have won the NDR or AWB uniqueness race.
        existing = db.query(NdrEvent).filter(NdrEvent.ndr_id == payload.ndr_id).one_or_none()
        if existing is not None:
            return _validate_existing_event(existing, payload, canonical_phone)
        raise
