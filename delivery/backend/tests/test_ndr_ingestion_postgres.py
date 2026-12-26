"""PostgreSQL integration tests for the Stage 1 ingestion workflow.

These tests intentionally require an explicit TEST_DATABASE_URL. They never
fall back to SQLite or the application's development DATABASE_URL, because a
test run must not mutate an operator's configured database.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

from app.core.security import decrypt_text
from app.main import app
from app.models import (
    AuthSession,
    ConversationAccessToken,
    EvalConversation,
    AuditLog,
    Conversation,
    Message,
    NdrEvent,
    ResolutionAction,
    Shipment,
    ShipmentItem,
    ShipmentPrivateData,
)


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL must point to a dedicated PostgreSQL test database",
)


def event_payload(prefix: str) -> dict:
    return {
        "ndr_id": f"{prefix}-NDR",
        "awb": f"{prefix}-AWB",
        "brand": "Test Brand",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "courier_remark": "No answer at door",
        "attempt_no": 1,
        "attempted_at": "2026-12-24T10:00:00+05:30",
        "payment_mode": "COD",
        "cod_amount": "399.00",
        "customer": {
            "name": "Test Customer",
            "phone": "9876543210",
            "preferred_language": None,
        },
        "address": {"line1": "Test Street", "city": "Pune", "pincode": "411001"},
        "items": [{"sku": "TEST-SKU", "name": "Test Item", "qty": 1}],
    }


@pytest.fixture
def postgres_test_db():
    engine = create_engine(TEST_DATABASE_URL, pool_pre_ping=True)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    prefix = f"IT-{uuid4().hex[:12]}".upper()
    try:
        yield session_factory, prefix
    finally:
        db = session_factory()
        try:
            shipment_ids = list(
                db.scalars(select(Shipment.id).where(Shipment.awb.like(f"{prefix}%")))
            )
            if shipment_ids:
                conversation_ids = list(
                    db.scalars(
                        select(Conversation.id).where(Conversation.shipment_id.in_(shipment_ids))
                    )
                )
                if conversation_ids:
                    db.execute(delete(Message).where(Message.conversation_id.in_(conversation_ids)))
                    db.execute(delete(ResolutionAction).where(ResolutionAction.conversation_id.in_(conversation_ids)))
                    db.execute(delete(EvalConversation).where(EvalConversation.conversation_id.in_(conversation_ids)))
                    db.execute(delete(AuthSession).where(AuthSession.conversation_id.in_(conversation_ids)))
                    db.execute(delete(ConversationAccessToken).where(ConversationAccessToken.conversation_id.in_(conversation_ids)))
                    db.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
                    event_ids = list(db.scalars(select(NdrEvent.id).where(NdrEvent.shipment_id.in_(shipment_ids))))
                    if event_ids:
                        db.execute(delete(AuditLog).where(AuditLog.entity_id.in_([str(event_id) for event_id in event_ids])))
                db.execute(delete(NdrEvent).where(NdrEvent.shipment_id.in_(shipment_ids)))
                db.execute(delete(ShipmentItem).where(ShipmentItem.shipment_id.in_(shipment_ids)))
                db.execute(delete(ShipmentPrivateData).where(ShipmentPrivateData.shipment_id.in_(shipment_ids)))
                db.execute(delete(Shipment).where(Shipment.id.in_(shipment_ids)))
                db.commit()
        finally:
            db.close()
            engine.dispose()


def test_successful_ingestion_and_encrypted_private_data(postgres_test_db):
    _, prefix = postgres_test_db
    with TestClient(app) as client:
        response = client.post("/api/v1/ndr-events", json=event_payload(prefix))
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["created"] is True

    db = postgres_test_db[0]()
    try:
        private = db.scalars(
            select(ShipmentPrivateData).where(ShipmentPrivateData.shipment_id == body["shipment_id"])
        ).one()
        assert decrypt_text(private.encrypted_phone) == "+919876543210"
        assert decrypt_text(private.encrypted_address_line1) == "Test Street"
        assert private.customer_phone_hmac
        assert db.scalars(select(AuditLog).where(AuditLog.entity_id == str(body["ndr_event_id"]))).one()
    finally:
        db.close()


def test_duplicate_ndr_is_idempotent(postgres_test_db):
    _, prefix = postgres_test_db
    payload = event_payload(prefix)
    with TestClient(app) as client:
        first = client.post("/api/v1/ndr-events", json=payload)
        second = client.post("/api/v1/ndr-events", json=payload)
    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json()["created"] is False
    assert second.json()["ndr_event_id"] == first.json()["ndr_event_id"]


def test_existing_shipment_accepts_new_ndr(postgres_test_db):
    _, prefix = postgres_test_db
    first_payload = event_payload(prefix)
    second_payload = event_payload(prefix)
    second_payload["ndr_id"] = f"{prefix}-NDR-2"
    second_payload["attempt_no"] = 2
    with TestClient(app) as client:
        first = client.post("/api/v1/ndr-events", json=first_payload)
        second = client.post("/api/v1/ndr-events", json=second_payload)
    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json()["created"] is True
    assert second.json()["shipment_id"] == first.json()["shipment_id"]
    assert second.json()["conversation_id"] == first.json()["conversation_id"]


def test_conflicting_customer_for_awb_is_rejected(postgres_test_db):
    _, prefix = postgres_test_db
    first_payload = event_payload(prefix)
    second_payload = event_payload(prefix)
    second_payload["ndr_id"] = f"{prefix}-NDR-2"
    second_payload["customer"]["phone"] = "9876543211"
    with TestClient(app) as client:
        assert client.post("/api/v1/ndr-events", json=first_payload).status_code == 201
        response = client.post("/api/v1/ndr-events", json=second_payload)
    assert response.status_code == 409


def test_invalid_payload_and_missing_language_are_handled(postgres_test_db):
    _, prefix = postgres_test_db
    payload = event_payload(prefix)
    del payload["customer"]["preferred_language"]
    with TestClient(app) as client:
        response = client.post("/api/v1/ndr-events", json=payload)
    assert response.status_code == 201

    invalid = event_payload(f"{prefix}-INVALID")
    invalid["attempt_no"] = 0
    with TestClient(app) as client:
        response = client.post("/api/v1/ndr-events", json=invalid)
    assert response.status_code == 422


def test_concurrent_duplicate_ndr_creates_one_event(postgres_test_db):
    _, prefix = postgres_test_db
    payload = event_payload(prefix)

    def send():
        with TestClient(app) as client:
            return client.post("/api/v1/ndr-events", json=payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: send(), range(2)))
    assert all(response.status_code == 201 for response in responses), [r.text for r in responses]
    assert {response.json()["ndr_event_id"] for response in responses}.__len__() == 1


def test_database_rollback_on_conflict_leaves_no_partial_shipment(postgres_test_db):
    _, prefix = postgres_test_db
    payload = event_payload(prefix)
    payload["customer"]["phone"] = "9876543211"
    with TestClient(app) as client:
        response = client.post("/api/v1/ndr-events", json=payload)
    assert response.status_code == 201

    conflict = event_payload(prefix)
    conflict["ndr_id"] = f"{prefix}-NDR-2"
    conflict["customer"]["phone"] = "9876543212"
    with TestClient(app) as client:
        response = client.post("/api/v1/ndr-events", json=conflict)
    assert response.status_code == 409

    db = postgres_test_db[0]()
    try:
        assert db.scalar(select(Shipment).where(Shipment.awb == f"{prefix}-AWB")) is not None
        assert db.scalar(select(NdrEvent).where(NdrEvent.ndr_id == f"{prefix}-NDR-2")) is None
    finally:
        db.close()
