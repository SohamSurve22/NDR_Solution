"""PostgreSQL-backed smoke coverage for the operations-console boundary."""
import os
from uuid import uuid4

import pytest
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

from app.main import app
from app.models import AuditLog, AuthSession, Conversation, ConversationAccessToken, EvalConversation, CustomerOptout, Message, NdrEvent, ResolutionAction, Shipment, ShipmentItem, ShipmentPrivateData

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL must point to a dedicated PostgreSQL test database")


def payload(prefix: str) -> dict:
    return {"ndr_id": f"{prefix}-NDR", "awb": f"{prefix}-AWB", "brand": "Console Brand", "reason_code": "NO_ANSWER", "attempt_no": 1, "attempted_at": "2026-12-24T10:00:00+05:30", "payment_mode": "COD", "cod_amount": "100.00", "customer": {"name": "Console Customer", "phone": "9876543210"}, "address": {"line1": "Private Street", "city": "Pune", "pincode": "411001"}, "items": [{"sku": "SKU", "name": "Item", "qty": 1}]}


@pytest.fixture
def console_context():
    from app.core.auth import CSRF_COOKIE, hash_password
    from app.core.database import SessionLocal
    from app.models import AuthSession, Operator

    engine = create_engine(TEST_DATABASE_URL, pool_pre_ping=True)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    prefix = f"OPS-{uuid4().hex[:12]}".upper()
    client = TestClient(app)
    username = f"ops-test-{uuid4().hex[:8]}"
    with SessionLocal() as db:
        operator = Operator(username=username, password_hash=hash_password("secret-test-password"), role="OPERATOR", is_active=True)
        db.add(operator)
        db.commit()
        operator_id = operator.id
    login = client.post("/api/v1/auth/operator/login", json={"username": username, "password": "secret-test-password"})
    assert login.status_code == 200, login.text
    client.headers.update({"X-CSRF-Token": client.cookies.get(CSRF_COOKIE) or ""})
    response = client.post("/api/v1/ndr-events", json=payload(prefix))
    assert response.status_code == 201, response.text
    context = response.json()
    try:
        yield client, prefix, context
    finally:
        with SessionLocal() as db:
            db.query(AuthSession).filter(AuthSession.operator_id == operator_id).delete()
            db.query(Operator).filter(Operator.id == operator_id).delete()
            db.commit()
        db = factory()
        try:
            shipment_ids = list(db.scalars(select(Shipment.id).where(Shipment.awb.like(f"{prefix}%"))))
            conversation_ids = list(db.scalars(select(Conversation.id).where(Conversation.shipment_id.in_(shipment_ids)))) if shipment_ids else []
            if conversation_ids:
                db.execute(delete(AuditLog).where(AuditLog.entity_id.in_([str(x) for x in conversation_ids])))
                db.execute(delete(Message).where(Message.conversation_id.in_(conversation_ids)))
                db.execute(delete(ResolutionAction).where(ResolutionAction.conversation_id.in_(conversation_ids)))
                db.execute(delete(EvalConversation).where(EvalConversation.conversation_id.in_(conversation_ids)))
                db.execute(delete(AuthSession).where(AuthSession.conversation_id.in_(conversation_ids)))
                db.execute(delete(ConversationAccessToken).where(ConversationAccessToken.conversation_id.in_(conversation_ids)))
                db.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
            if shipment_ids:
                db.execute(delete(NdrEvent).where(NdrEvent.shipment_id.in_(shipment_ids)))
                db.execute(delete(ShipmentItem).where(ShipmentItem.shipment_id.in_(shipment_ids)))
                db.execute(delete(ShipmentPrivateData).where(ShipmentPrivateData.shipment_id.in_(shipment_ids)))
                db.execute(delete(Shipment).where(Shipment.id.in_(shipment_ids)))
            db.commit()
        finally:
            db.close(); engine.dispose()
        client.close()


def auth():
    return {}


def test_operator_auth_and_overview(console_context):
    client, _, context = console_context
    with TestClient(app) as anonymous:
        denied = anonymous.get("/api/v1/operator/overview")
        assert denied.status_code == 401
    response = client.get("/api/v1/operator/overview", **auth())
    assert response.status_code == 200
    assert response.json()["total_ndr_shipments"] >= 1
    assert "phone" not in response.text.lower()


def test_conversation_list_detail_redacts_private_data(console_context):
    client, _, context = console_context
    listing = client.get("/api/v1/operator/conversations?page=1&page_size=10", **auth())
    assert listing.status_code == 200
    assert any(item["conversation_id"] == context["conversation_id"] for item in listing.json()["items"])
    detail = client.get(f"/api/v1/operator/conversations/{context['conversation_id']}", **auth())
    assert detail.status_code == 200
    assert "Private Street" not in detail.text
    assert "9876543210" not in detail.text


def test_takeover_operator_message_handback(console_context):
    client, _, context = console_context
    conversation_id = context["conversation_id"]
    takeover = client.post(f"/api/v1/operator/conversations/{conversation_id}/takeover", json={"reason": "operator_requested"}, **auth())
    assert takeover.status_code == 200
    message = client.post(f"/api/v1/operator/conversations/{conversation_id}/messages", json={"text": "We are reviewing this delivery."}, **auth())
    assert message.status_code == 201
    handback = client.post(f"/api/v1/operator/conversations/{conversation_id}/handback", **auth())
    assert handback.status_code == 200
    assert handback.json()["human_takeover"] is False
