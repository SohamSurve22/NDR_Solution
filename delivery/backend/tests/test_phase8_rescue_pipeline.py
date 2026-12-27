"""End-to-end Phase 8 rescue pipeline tests on PostgreSQL (MockTMSAdapter only)."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

from app.api import realtime
from app.core.auth import CSRF_COOKIE, hash_password
from app.core.database import SessionLocal
from app.main import app
from app.models import (
    AuditLog,
    AuthSession,
    Conversation,
    ConversationAccessToken,
    CustomerOptout,
    Message,
    NdrEvent,
    Operator,
    ResolutionAction,
    Shipment,
    ShipmentItem,
    ShipmentPrivateData,
)
from app.services.ndr_poller import initiate_rescue_conversation
from app.services.resolution_engine import MockTMSAdapter

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL must point to a dedicated PostgreSQL test database",
)


class _DeterministicOnlyIntentProvider:
    def __init__(self, *, fallback, **kwargs):
        self.fallback = fallback

    def classify(self, message):
        return self.fallback.classify(message)


@pytest.fixture(autouse=True)
def deterministic_intents(monkeypatch):
    monkeypatch.setattr("app.services.customer_messaging.GeminiIntentProvider", _DeterministicOnlyIntentProvider)


@pytest.fixture
def operator_creds():
    username = f"ops-p8-{uuid4().hex[:10]}"
    password = "ops-p8-password-123"
    with SessionLocal() as db:
        op = Operator(username=username, password_hash=hash_password(password), role="OPERATOR", is_active=True)
        db.add(op)
        db.commit()
        op_id = op.id
    try:
        yield username, password
    finally:
        with SessionLocal() as db:
            db.execute(delete(AuthSession).where(AuthSession.operator_id == op_id))
            db.execute(delete(AuditLog).where(AuditLog.entity_type == "OPERATOR", AuditLog.entity_id == str(op_id)))
            db.execute(delete(Operator).where(Operator.id == op_id))
            db.commit()


def _create_imported_ndr(prefix: str, *, reason_code: str = "CUSTOMER_NOT_REACHABLE", phone: str = "9876543210") -> dict:
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/ndr-events",
            json={
                "ndr_id": f"{prefix}-NDR",
                "awb": f"{prefix}-AWB",
                "brand": "Phase8 Brand",
                "reason_code": reason_code,
                "courier_remark": "Test remark",
                "attempt_no": 1,
                "attempted_at": datetime(2026, 12, 27, 9, 0, tzinfo=timezone.utc).isoformat(),
                "payment_mode": "COD",
                "cod_amount": "499.00",
                "customer": {"name": "Test Customer", "phone": phone, "preferred_language": "en"},
                "address": {"line1": "10 Main Rd", "city": "Pune", "pincode": "411001"},
                "items": [{"sku": "SKU-P8", "name": "Item", "qty": 1}],
            },
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
    with SessionLocal() as db:
        conv = db.get(Conversation, data["conversation_id"])
        ndr = db.get(NdrEvent, data["ndr_event_id"])
        ship = db.get(Shipment, data["shipment_id"])
        initiate_rescue_conversation(
            db,
            conversation=conv,
            ndr_event=ndr,
            shipment=ship,
            phone_hmac_value=ship.private_data.customer_phone_hmac,
        )
        db.commit()
    return data


def _cleanup_prefix(prefix: str) -> None:
    with SessionLocal() as db:
        ship_ids = list(db.scalars(select(Shipment.id).where(Shipment.awb.like(f"{prefix}%"))))
        if not ship_ids:
            return
        conv_ids = list(db.scalars(select(Conversation.id).where(Conversation.shipment_id.in_(ship_ids))))
        hmacs = list(db.scalars(select(ShipmentPrivateData.customer_phone_hmac).where(ShipmentPrivateData.shipment_id.in_(ship_ids))))
        if conv_ids:
            db.execute(delete(AuthSession).where(AuthSession.conversation_id.in_(conv_ids)))
            db.execute(delete(ConversationAccessToken).where(ConversationAccessToken.conversation_id.in_(conv_ids)))
            db.execute(delete(Message).where(Message.conversation_id.in_(conv_ids)))
            db.execute(delete(ResolutionAction).where(ResolutionAction.conversation_id.in_(conv_ids)))
            db.execute(delete(Conversation).where(Conversation.id.in_(conv_ids)))
        db.execute(delete(NdrEvent).where(NdrEvent.shipment_id.in_(ship_ids)))
        db.execute(delete(ShipmentItem).where(ShipmentItem.shipment_id.in_(ship_ids)))
        db.execute(delete(ShipmentPrivateData).where(ShipmentPrivateData.shipment_id.in_(ship_ids)))
        db.execute(delete(Shipment).where(Shipment.id.in_(ship_ids)))
        if hmacs:
            db.execute(delete(CustomerOptout).where(CustomerOptout.customer_phone_hmac.in_(hmacs)))
        db.commit()


def _op_login(client: TestClient, username: str, password: str) -> dict[str, str]:
    res = client.post("/api/v1/auth/operator/login", json={"username": username, "password": password})
    assert res.status_code == 200
    return {"X-CSRF-Token": client.cookies.get(CSRF_COOKIE)}


def _simulate_and_connect(op_client: TestClient, op_headers: dict[str, str], conv_id: int) -> TestClient:
    sim = op_client.post(f"/api/v1/operator/conversations/{conv_id}/simulate-customer", headers=op_headers)
    assert sim.status_code == 200, sim.text
    token = sim.json()["customer_access_token"]
    cust_client = TestClient(app)
    ex = cust_client.post("/api/v1/auth/customer/session", json={"access_token": token})
    assert ex.status_code == 200, ex.text
    assert ex.json()["conversation_id"] == conv_id
    return cust_client


def _send_ws(ws, conv_id: int, text: str) -> list[dict]:
    cid = f"ws-{uuid4().hex[:10]}"
    ws.send_json({"version": "1", "type": "message.send", "conversation_id": conv_id, "client_message_id": cid, "text": text})
    events = []
    for _ in range(12):
        ev = ws.receive_json()
        events.append(ev)
        if ev["type"] == "conversation.updated":
            break
    return events


def test_phase8_reschedule_address_prepaid_rto_and_stop_journeys(operator_creds, monkeypatch):
    username, password = operator_creds
    prefix = f"P8-{uuid4().hex[:8].upper()}"
    mock_adapter = MockTMSAdapter()
    monkeypatch.setattr(realtime, "create_tms_adapter", lambda: mock_adapter)

    try:
        # 1. Reschedule journey (also verifies PENDING -> DELIVERED and metrics)
        d1 = _create_imported_ndr(f"{prefix}-1")
        with TestClient(app) as op:
            op_headers = _op_login(op, username, password)
            before = op.get("/api/v1/operator/overview").json()
            assert before["contacted_shipments"] == 0
            assert before["rescued_shipments"] == 0

            with _simulate_and_connect(op, op_headers, d1["conversation_id"]) as cust:
                # Customer role cannot call operator simulate endpoint
                assert cust.post(f"/api/v1/operator/conversations/{d1['conversation_id']}/simulate-customer").status_code == 403
                with cust.websocket_connect(f"/api/v1/ws/conversations/{d1['conversation_id']}") as ws:
                    ws.send_json({"version": "1", "type": "conversation.join", "conversation_id": d1["conversation_id"]})
                    joined = ws.receive_json()
                    assert joined["type"] == "conversation.join"
                    assert len(joined["history"]) == 1
                    assert joined["history"][0]["delivery_status"] == "DELIVERED"

                    after_join = op.get("/api/v1/operator/overview").json()
                    assert after_join["contacted_shipments"] == 1

                    ev1 = _send_ws(ws, d1["conversation_id"], "Please reschedule my delivery to tomorrow evening")
                    assert any("confirm" in e.get("message", {}).get("text", "").lower() for e in ev1 if e["type"] == "message.created")
                    assert len(mock_adapter.calls) == 0

                    ev2 = _send_ws(ws, d1["conversation_id"], "yes")
                    assert any("rescheduled successfully" in e.get("message", {}).get("text", "").lower() for e in ev2 if e["type"] == "message.created")
                    assert len(mock_adapter.calls) == 1

                    # Duplicate confirmation does not trigger a second TMS write
                    _send_ws(ws, d1["conversation_id"], "yes")
                    assert len(mock_adapter.calls) == 1

            after_resched = op.get("/api/v1/operator/overview").json()
            assert after_resched["rescued_shipments"] == 1
            assert after_resched["resolved_shipments"] == 1

        # 2. Address correction journey
        d2 = _create_imported_ndr(f"{prefix}-2", reason_code="ADDRESS_ISSUE", phone="9876543211")
        with TestClient(app) as op:
            op_headers = _op_login(op, username, password)
            with _simulate_and_connect(op, op_headers, d2["conversation_id"]) as cust:
                with cust.websocket_connect(f"/api/v1/ws/conversations/{d2['conversation_id']}") as ws:
                    ws.send_json({"version": "1", "type": "conversation.join", "conversation_id": d2["conversation_id"]})
                    ws.receive_json()
                    _send_ws(ws, d2["conversation_id"], "I need to correct my address")
                    ev_addr = _send_ws(ws, d2["conversation_id"], "My address is 12 MG Road, Pune, pincode 411001")
                    assert any("address has been updated" in e.get("message", {}).get("text", "").lower() for e in ev_addr if e["type"] == "message.created")
                    assert len(mock_adapter.calls) == 2

        # 3. Prepaid journey (payment link generated, NOT marked prepaid/confirmed)
        d3 = _create_imported_ndr(f"{prefix}-3", reason_code="COD_NOT_READY", phone="9876543212")
        with TestClient(app) as op:
            op_headers = _op_login(op, username, password)
            with _simulate_and_connect(op, op_headers, d3["conversation_id"]) as cust:
                with cust.websocket_connect(f"/api/v1/ws/conversations/{d3['conversation_id']}") as ws:
                    ws.send_json({"version": "1", "type": "conversation.join", "conversation_id": d3["conversation_id"]})
                    ws.receive_json()
                    ev_pay = _send_ws(ws, d3["conversation_id"], "I want to pay online")
                    assert any("remain cod until payment is confirmed" in e.get("message", {}).get("text", "").lower() for e in ev_pay if e["type"] == "message.created")

        # 4. Refusal -> RTO (resolved, NOT counted as rescued)
        d4 = _create_imported_ndr(f"{prefix}-4", reason_code="CUSTOMER_NOT_REACHABLE", phone="9876543213")
        with TestClient(app) as op:
            op_headers = _op_login(op, username, password)
            with _simulate_and_connect(op, op_headers, d4["conversation_id"]) as cust:
                with cust.websocket_connect(f"/api/v1/ws/conversations/{d4['conversation_id']}") as ws:
                    ws.send_json({"version": "1", "type": "conversation.join", "conversation_id": d4["conversation_id"]})
                    ws.receive_json()
                    _send_ws(ws, d4["conversation_id"], "I did not order this")
                    ev_rto = _send_ws(ws, d4["conversation_id"], "no")
                    assert any("return of this shipment" in e.get("message", {}).get("text", "").lower() for e in ev_rto if e["type"] == "message.created")

            after_rto = op.get("/api/v1/operator/overview").json()
            assert after_rto["rescued_shipments"] == 2
            assert after_rto["resolved_shipments"] == 3

        # 5. STOP -> Opt-out
        d5 = _create_imported_ndr(f"{prefix}-5", phone="9876543214")
        with TestClient(app) as op:
            op_headers = _op_login(op, username, password)
            with _simulate_and_connect(op, op_headers, d5["conversation_id"]) as cust:
                with cust.websocket_connect(f"/api/v1/ws/conversations/{d5['conversation_id']}") as ws:
                    ws.send_json({"version": "1", "type": "conversation.join", "conversation_id": d5["conversation_id"]})
                    ws.receive_json()
                    _send_ws(ws, d5["conversation_id"], "STOP")
            with SessionLocal() as db:
                conv5 = db.get(Conversation, d5["conversation_id"])
                assert conv5.resolution_status == "opted_out"
                assert conv5.status == "closed"

        # 6. Same-browser cookie jar: customer simulation must NOT overwrite operator session!
        d6 = _create_imported_ndr(f"{prefix}-6", phone="9876543215")
        with TestClient(app) as shared_browser:
            op_headers = _op_login(shared_browser, username, password)
            sim = shared_browser.post(
                f"/api/v1/operator/conversations/{d6['conversation_id']}/simulate-customer",
                headers=op_headers,
            )
            assert sim.status_code == 200
            ex = shared_browser.post(
                "/api/v1/auth/customer/session",
                json={"access_token": sim.json()["customer_access_token"]},
            )
            assert ex.status_code == 200
            # Operator endpoints and operator WebSocket MUST still succeed in the same browser!
            assert shared_browser.get("/api/v1/operator/overview").status_code == 200
            assert shared_browser.get("/api/v1/operator/conversations").status_code == 200
            assert shared_browser.get("/api/v1/auth/me?scope=operator").json()["role"] == "OPERATOR"
            assert shared_browser.get("/api/v1/auth/me?scope=customer").json()["role"] == "CUSTOMER"
            with shared_browser.websocket_connect("/api/v1/ws/operator") as op_ws:
                op_ws.send_text("ping")
            with shared_browser.websocket_connect(f"/api/v1/ws/conversations/{d6['conversation_id']}?client=customer") as cust_ws:
                cust_ws.send_json({"version": "1", "type": "conversation.join", "conversation_id": d6["conversation_id"]})
                assert cust_ws.receive_json()["type"] == "conversation.join"
    finally:
        _cleanup_prefix(f"{prefix}-1")
        _cleanup_prefix(f"{prefix}-2")
        _cleanup_prefix(f"{prefix}-3")
        _cleanup_prefix(f"{prefix}-4")
        _cleanup_prefix(f"{prefix}-5")
        _cleanup_prefix(f"{prefix}-6")
