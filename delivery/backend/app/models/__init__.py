
from datetime import datetime, timezone

from sqlalchemy import (
    Column,
    Integer,
    String,
    Text,
    Boolean,
    DateTime,
    ForeignKey,
    Numeric,
    LargeBinary,
    JSON,
)
from sqlalchemy.orm import relationship

from app.core.database import Base


def utc_now():
    return datetime.now(timezone.utc)


# --------------------------------------------------
# 1. SHIPMENTS
# --------------------------------------------------

class Shipment(Base):
    __tablename__ = "shipments"

    id = Column(Integer, primary_key=True, index=True)

    awb = Column(String(100), unique=True, nullable=False, index=True)
    brand = Column(String(150), nullable=False)

    payment_mode = Column(String(20), nullable=False)
    cod_amount = Column(Numeric(10, 2), nullable=True)

    status = Column(String(50), default="NDR_PENDING", nullable=False)

    created_at = Column(DateTime(timezone=True), default=utc_now)

    private_data = relationship(
        "ShipmentPrivateData",
        back_populates="shipment",
        uselist=False,
        cascade="all, delete-orphan",
    )

    ndr_events = relationship(
        "NdrEvent",
        back_populates="shipment",
    )

    items = relationship(
        "ShipmentItem",
        back_populates="shipment",
        cascade="all, delete-orphan",
    )

    conversation = relationship(
        "Conversation",
        back_populates="shipment",
        uselist=False,
    )


# --------------------------------------------------
# 2. SHIPMENT PRIVATE DATA
# --------------------------------------------------

class ShipmentPrivateData(Base):
    __tablename__ = "shipment_private_data"

    id = Column(Integer, primary_key=True)

    shipment_id = Column(
        Integer,
        ForeignKey("shipments.id"),
        unique=True,
        nullable=False,
    )

    # Encrypted values. Never store raw customer PII here.
    encrypted_name = Column(LargeBinary, nullable=False)
    encrypted_phone = Column(LargeBinary, nullable=False)

    encrypted_address_line1 = Column(LargeBinary, nullable=False)
    encrypted_city = Column(LargeBinary, nullable=False)
    encrypted_pincode = Column(LargeBinary, nullable=False)

    # Stable, non-reversible customer identity used for opt-out and future
    # customer lookup. The phone itself remains encrypted above.
    customer_phone_hmac = Column(String(128), nullable=True, index=True)

    preferred_language = Column(String(20), nullable=True)

    shipment = relationship(
        "Shipment",
        back_populates="private_data",
    )


# --------------------------------------------------
# 3. NDR EVENTS
# --------------------------------------------------

class NdrEvent(Base):
    __tablename__ = "ndr_events"

    id = Column(Integer, primary_key=True)

    ndr_id = Column(String(100), unique=True, nullable=False, index=True)

    shipment_id = Column(
        Integer,
        ForeignKey("shipments.id"),
        nullable=False,
    )

    reason_code = Column(String(100), nullable=False)
    courier_remark = Column(Text, nullable=True)

    attempt_no = Column(Integer, nullable=False)
    attempted_at = Column(DateTime(timezone=True), nullable=False)

    created_at = Column(DateTime(timezone=True), default=utc_now)

    shipment = relationship(
        "Shipment",
        back_populates="ndr_events",
    )


# --------------------------------------------------
# 4. SHIPMENT ITEMS
# --------------------------------------------------

class ShipmentItem(Base):
    __tablename__ = "shipment_items"

    id = Column(Integer, primary_key=True)

    shipment_id = Column(
        Integer,
        ForeignKey("shipments.id"),
        nullable=False,
    )

    sku = Column(String(100), nullable=False)
    name = Column(String(200), nullable=False)
    quantity = Column(Integer, nullable=False)

    shipment = relationship(
        "Shipment",
        back_populates="items",
    )


# --------------------------------------------------
# 5. CONVERSATIONS
# --------------------------------------------------

class Conversation(Base):
    __tablename__ = "conversations"

    id = Column(Integer, primary_key=True)

    shipment_id = Column(
        Integer,
        ForeignKey("shipments.id"),
        unique=True,
        nullable=False,
    )

    channel = Column(String(30), default="webchat")
    language = Column(String(20), nullable=True)

    status = Column(String(30), default="OPEN", nullable=False)

    # Agent state is deliberately separate from the lifecycle status above.
    resolution_status = Column(String(30), default="unresolved", nullable=False)
    pending_action = Column(JSON, nullable=True)
    clarification_request = Column(JSON, nullable=True)
    clarification_attempts = Column(Integer, default=0, nullable=False)
    reminder_sent = Column(Boolean, default=False, nullable=False)
    reminder_deadline = Column(DateTime(timezone=True), nullable=True)
    reminder_accepted_at = Column(DateTime(timezone=True), nullable=True)

    human_takeover = Column(Boolean, default=False, nullable=False)
    takeover_reason = Column(String(50), nullable=True)
    takeover_at = Column(DateTime(timezone=True), nullable=True)
    takeover_operator_id = Column(String(100), nullable=True)
    handback_at = Column(DateTime(timezone=True), nullable=True)
    handback_operator_id = Column(String(100), nullable=True)

    started_at = Column(DateTime(timezone=True), default=utc_now)
    last_message_at = Column(DateTime(timezone=True), nullable=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)

    shipment = relationship(
        "Shipment",
        back_populates="conversation",
    )

    messages = relationship(
        "Message",
        back_populates="conversation",
        cascade="all, delete-orphan",
    )

    actions = relationship(
        "ResolutionAction",
        back_populates="conversation",
    )


# --------------------------------------------------
# 6. MESSAGES
# --------------------------------------------------

class Message(Base):
    __tablename__ = "messages"

    id = Column(Integer, primary_key=True)

    conversation_id = Column(
        Integer,
        ForeignKey("conversations.id"),
        nullable=False,
    )

    direction = Column(String(20), nullable=False)

    # Message bodies may contain personal information.
    encrypted_body = Column(LargeBinary, nullable=False)

    channel_message_id = Column(String(150), nullable=True, unique=True)
    delivery_status = Column(String(30), default="PENDING")
    message_kind = Column(String(30), nullable=True)
    response_deadline = Column(DateTime(timezone=True), nullable=True)
    provider_accepted_at = Column(DateTime(timezone=True), nullable=True)
    delivered_at = Column(DateTime(timezone=True), nullable=True)
    failed_at = Column(DateTime(timezone=True), nullable=True)
    failure_reason = Column(String(100), nullable=True)

    created_at = Column(DateTime(timezone=True), default=utc_now)

    conversation = relationship(
        "Conversation",
        back_populates="messages",
    )


# --------------------------------------------------
# 7. RESOLUTION ACTIONS
# --------------------------------------------------

class ResolutionAction(Base):
    __tablename__ = "resolution_actions"

    id = Column(Integer, primary_key=True)

    conversation_id = Column(
        Integer,
        ForeignKey("conversations.id"),
        nullable=False,
    )

    action_type = Column(String(50), nullable=False)

    # May contain sensitive address or payment-related data.
    encrypted_payload = Column(LargeBinary, nullable=True)

    idempotency_key = Column(String(150), unique=True, nullable=False)

    status = Column(String(30), default="PENDING", nullable=False)

    tms_reference = Column(String(150), nullable=True)
    error_code = Column(String(100), nullable=True)

    created_at = Column(DateTime(timezone=True), default=utc_now)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    conversation = relationship(
        "Conversation",
        back_populates="actions",
    )


# --------------------------------------------------
# 8. CUSTOMER OPT-OUTS
# --------------------------------------------------

class CustomerOptout(Base):
    __tablename__ = "customer_optouts"

    id = Column(Integer, primary_key=True)

    # HMAC of the normalized phone number, not plain SHA-256.
    customer_phone_hmac = Column(String(128), unique=True, nullable=False)

    opted_out_at = Column(DateTime(timezone=True), default=utc_now)
    source = Column(String(50), default="WHATSAPP")


# --------------------------------------------------
# 9. AUDIT LOGS
# --------------------------------------------------

class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True)

    actor = Column(String(50), nullable=False)
    action = Column(String(100), nullable=False)

    entity_type = Column(String(50), nullable=False)
    entity_id = Column(String(100), nullable=True)

    # Only redacted, non-sensitive metadata belongs here.
    details = Column(JSON, nullable=True)

    correlation_id = Column(String(100), nullable=True)

    created_at = Column(DateTime(timezone=True), default=utc_now)
