"""Phase 9 tests: real read-only shipment status lookup and refusal state handling."""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())
os.environ.setdefault("HMAC_KEY", "test-hmac-key-for-phase9")

from app.agent.orchestrator import AgentOrchestrator, DeterministicMockIntentProvider
from app.agent.policy import PolicyEngine
from app.agent.schemas import ActionPayload, DeliverySlot, Intent
from app.core.auth import CSRF_COOKIE, issue_conversation_access_token
from app.core.database import Base, SessionLocal
from app.core.security import encrypt_text
from app.main import app
from app.models import (
    AuditLog,
    AuthSession,
    Conversation,
    ConversationAccessToken,
    Message,
    NdrEvent,
    ResolutionAction,
    Shipment,
    ShipmentItem,
    ShipmentPrivateData,
)
from app.services.ndr_ingestion import ingest_ndr_event
from app.services.ndr_poller import initiate_rescue_conversation
from app.services.shipment_lookup import format_shipment_status_response, get_shipment_status
from app.api.schemas import NdrEventCreate


def _make_memory_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autocommit=False, autoflush=False)


class _ReadOnlySpyTms:
    def __init__(self, remote_status: str = "NDR_PENDING"):
        self.remote_status = remote_status
        self.get_calls: list[str] = []
        self.write_calls: list[str] = []

    def get_shipment(self, *, awb: str):
        self.get_calls.append(awb)
        return {"awb": awb, "status": self.remote_status}

    def reattempt(self, **kwargs):
        self.write_calls.append("reattempt")
        raise AssertionError("tracking must never call reattempt")

    def update_address(self, **kwargs):
        self.write_calls.append("update_address")
        raise AssertionError("tracking must never call update_address")

    def rto(self, **kwargs):
        self.write_calls.append("rto")
        raise AssertionError("tracking must never call rto")

    def opt_out(self, **kwargs):
        self.write_calls.append("opt_out")
        raise AssertionError("tracking must never call opt_out")


def _seed_ndr(db, *, awb: str = "DLV-P9-001", reason_code: str = "CUSTOMER_NOT_REACHABLE", attempt_no: int = 1):
    payload = NdrEventCreate(
        ndr_id=f"NDR-{awb}-{attempt_no}",
        awb=awb,
        brand="Snitch",
        reason_code=reason_code,
        courier_remark="Remark",
        attempt_no=attempt_no,
        attempted_at=datetime(2026, 12, 27, 9, 0, tzinfo=timezone.utc),
        payment_mode="COD",
        cod_amount="799.00",
        customer={"name": "Test Customer", "phone": "9876543210", "preferred_language": "en"},
        address={"line1": "10 Main St", "city": "Pune", "pincode": "411001"},
        items=[{"sku": "SKU-1", "name": "Shirt", "qty": 1}],
    )
    res = ingest_ndr_event(db, payload)
    initiate_rescue_conversation(
        db,
        conversation=res.conversation,
        ndr_event=res.ndr_event,
        shipment=res.shipment,
        phone_hmac_value=res.shipment.private_data.customer_phone_hmac,
    )
    db.commit()
    return res


@pytest.mark.parametrize(
    "query",
    [
        "where is my order?",
        "Track my order",
        "Show my delivery status",
        "What happened to my shipment?",
        "When will it arrive?",
        "Has it been dispatched?",
        "mera order kahan hai?",
        "मेरा ऑर्डर कहाँ है?",
    ],
)
def test_tracking_queries_invoke_db_lookup_and_never_write_tms(query):
    sf = _make_memory_session()
    with sf() as db:
        res = _seed_ndr(db, awb="DLV-P9-TRACK", reason_code="ADDRESS_ISSUE", attempt_no=1)
        # Add a second NDR event with a newer attempt_no to verify latest reason is used.
        _seed_ndr(db, awb="DLV-P9-TRACK", reason_code="CUSTOMER_NOT_REACHABLE", attempt_no=2)

        spy = _ReadOnlySpyTms()
        orch = AgentOrchestrator(
            db=db,
            intent_provider=DeterministicMockIntentProvider(),
            policy=PolicyEngine(),
            tms_adapter=spy,
        )
        decision = orch.process(res.conversation.id, query, customer_phone_hmac=res.shipment.private_data.customer_phone_hmac)
        assert decision.intent == Intent.DELIVERY_STATUS_QUERY
        assert decision.reason_code == "shipment_status_retrieved"
        assert "delivery issue" in decision.customer_response.lower()
        assert "customer not reachable" in decision.customer_response.lower()
        assert spy.get_calls == ["DLV-P9-TRACK"]
        assert spy.write_calls == []


def test_rescheduled_lookup_reads_persisted_action_date_and_slot():
    sf = _make_memory_session()
    with sf() as db:
        res = _seed_ndr(db, awb="DLV-P9-RESCHED")
        res.shipment.status = "RESCHEDULED"
        payload = ActionPayload(
            action="reschedule_delivery",
            requested_delivery_date=date(2026, 12, 28),
            requested_time_slot=DeliverySlot.EVENING,
        )
        db.add(
            ResolutionAction(
                conversation_id=res.conversation.id,
                action_type="reschedule_delivery",
                encrypted_payload=encrypt_text(json.dumps(payload.model_dump(mode="json"))),
                idempotency_key="resched-p9-1",
                status="SUCCEEDED",
            )
        )
        db.commit()

        snapshot = get_shipment_status(res.conversation.id, db)
        text = format_shipment_status_response(snapshot)
        assert snapshot.shipment_status == "RESCHEDULED"
        assert "2026-12-28" in text
        assert "evening" in text


def test_delivered_and_missing_shipment_fallbacks():
    sf = _make_memory_session()
    with sf() as db:
        missing = get_shipment_status(999999, db)
        assert missing.found is False
        assert "couldn't retrieve" in format_shipment_status_response(missing).lower()

        res = _seed_ndr(db, awb="DLV-P9-DELIV")
        res.shipment.status = "DELIVERED"
        db.commit()
        delivered = get_shipment_status(res.conversation.id, db)
        assert "marked as delivered" in format_shipment_status_response(delivered).lower()


def test_tracking_preserves_pending_rto_and_single_no_resolves_refusal():
    sf = _make_memory_session()
    for reply in ("no", "nahi", "I didn't order", "not mine", "नहीं"):
        with sf() as db:
            awb = f"DLV-REF-{uuid4().hex[:6].upper()}"
            res = _seed_ndr(db, awb=awb, reason_code="CUSTOMER_REFUSED")
            assert res.conversation.pending_action == {
                "action": "order_not_recognized_confirmation",
                "status": "pending",
            }

            orch = AgentOrchestrator(
                db=db,
                intent_provider=DeterministicMockIntentProvider(),
                policy=PolicyEngine(),
            )
            hmac_val = res.shipment.private_data.customer_phone_hmac

            # Tracking query must NOT erase pending_action!
            track_dec = orch.process(res.conversation.id, "where is my order?", customer_phone_hmac=hmac_val)
            assert track_dec.intent == Intent.DELIVERY_STATUS_QUERY
            db.refresh(res.conversation)
            assert res.conversation.pending_action == {
                "action": "order_not_recognized_confirmation",
                "status": "pending",
            }

            # Single negative reply must immediately trigger RTO (no repeated question).
            rto_dec = orch.process(res.conversation.id, reply, customer_phone_hmac=hmac_val)
            assert rto_dec.decision_type.value == "execute_action"
            assert rto_dec.action_payload is not None
            assert rto_dec.action_payload.action == "rto"


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")


@pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL required for cross-conversation RBAC test")
def test_customer_cannot_query_another_conversations_shipment_postgres():
    prefix1 = f"P9A-{uuid4().hex[:6].upper()}"
    prefix2 = f"P9B-{uuid4().hex[:6].upper()}"
    with SessionLocal() as db:
        r1 = _seed_ndr(db, awb=f"{prefix1}-AWB")
        r2 = _seed_ndr(db, awb=f"{prefix2}-AWB")
        tok1 = issue_conversation_access_token(db, r1.conversation.id)
        db.commit()
        c1, c2 = r1.conversation.id, r2.conversation.id
    try:
        with TestClient(app) as client:
            assert client.post("/api/v1/auth/customer/session", json={"access_token": tok1}).status_code == 200
            csrf = {"X-CSRF-Token": client.cookies.get(CSRF_COOKIE)}
            denied = client.post(
                f"/api/v1/conversations/{c2}/messages",
                json={"channel_message_id": "cross-1", "text": "where is my order?", "channel": "webchat"},
                headers=csrf,
            )
            assert denied.status_code == 403
            allowed = client.post(
                f"/api/v1/conversations/{c1}/messages",
                json={"channel_message_id": "own-1", "text": "where is my order?", "channel": "webchat"},
                headers=csrf,
            )
            assert allowed.status_code == 201
            assert "delivery issue" in (allowed.json()["assistant_message"] or "").lower()
    finally:
        with SessionLocal() as db:
            for pfx in (prefix1, prefix2):
                s_ids = list(db.scalars(select(Shipment.id).where(Shipment.awb.like(f"{pfx}%"))))
                c_ids = list(db.scalars(select(Conversation.id).where(Conversation.shipment_id.in_(s_ids))))
                n_ids = [str(i) for i in db.scalars(select(NdrEvent.id).where(NdrEvent.shipment_id.in_(s_ids)))]
                if n_ids:
                    db.execute(delete(AuditLog).where(AuditLog.entity_type == "NdrEvent", AuditLog.entity_id.in_(n_ids)))
                if c_ids:
                    db.execute(delete(AuthSession).where(AuthSession.conversation_id.in_(c_ids)))
                    db.execute(delete(ConversationAccessToken).where(ConversationAccessToken.conversation_id.in_(c_ids)))
                    db.execute(delete(Message).where(Message.conversation_id.in_(c_ids)))
                    db.execute(delete(ResolutionAction).where(ResolutionAction.conversation_id.in_(c_ids)))
                    db.execute(delete(Conversation).where(Conversation.id.in_(c_ids)))
                db.execute(delete(NdrEvent).where(NdrEvent.shipment_id.in_(s_ids)))
                db.execute(delete(ShipmentItem).where(ShipmentItem.shipment_id.in_(s_ids)))
                db.execute(delete(ShipmentPrivateData).where(ShipmentPrivateData.shipment_id.in_(s_ids)))
                db.execute(delete(Shipment).where(Shipment.id.in_(s_ids)))
            db.commit()
