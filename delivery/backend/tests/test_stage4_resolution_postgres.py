"""PostgreSQL integration tests for Stage 4 non-reschedule actions."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

from app.agent.schemas import ActionPayload
from app.agent.state import TakeoverReason, take_over
from app.core.auth import CSRF_COOKIE, issue_conversation_access_token
from app.core.database import SessionLocal
from app.core.security import decrypt_text
from app.main import app
from app.models import AuditLog, AuthSession, Conversation, ConversationAccessToken, EvalConversation, CustomerOptout, Message, NdrEvent, ResolutionAction, Shipment, ShipmentItem, ShipmentPrivateData
from app.services.resolution_engine import (
    MockTMSAdapter,
    ResolutionActionStatus,
    ResolutionConflictError,
    TmsOutcome,
    create_pending_resolution_action,
    execute_resolution_action,
)


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL must point to a dedicated PostgreSQL test database",
)
IST = ZoneInfo("Asia/Kolkata")


def valid_date() -> date:
    today = datetime.now(IST).date()
    result = today + timedelta(days=1)
    if result.weekday() == 6:
        result += timedelta(days=1)
    return result


def ndr_payload(prefix: str, payment_mode: str = "COD") -> dict:
    return {
        "ndr_id": f"{prefix}-NDR",
        "awb": f"{prefix}-AWB",
        "brand": "Test Brand",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "attempt_no": 1,
        "attempted_at": "2026-12-24T10:00:00+05:30",
        "payment_mode": payment_mode,
        "cod_amount": "399.00" if payment_mode == "COD" else None,
        "customer": {"name": "Test Customer", "phone": "9876543210"},
        "address": {"line1": "Old Street", "city": "Pune", "pincode": "411001"},
        "items": [{"sku": "TEST-SKU", "name": "Test Item", "qty": 1}],
    }


@pytest.fixture
def context():
    engine = create_engine(TEST_DATABASE_URL, pool_pre_ping=True)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    prefix = f"ST4-{uuid4().hex[:12]}".upper()
    with TestClient(app) as client:
        response = client.post("/api/v1/ndr-events", json=ndr_payload(prefix))
    assert response.status_code == 201, response.text
    data = response.json()
    try:
        yield factory, prefix, data
    finally:
        db = factory()
        try:
            shipment_ids = list(db.scalars(select(Shipment.id).where(Shipment.awb.like(f"{prefix}%"))))
            conversation_ids = list(db.scalars(select(Conversation.id).where(Conversation.shipment_id.in_(shipment_ids)))) if shipment_ids else []
            event_ids = list(db.scalars(select(NdrEvent.id).where(NdrEvent.shipment_id.in_(shipment_ids)))) if shipment_ids else []
            message_ids = list(db.scalars(select(Message.id).where(Message.conversation_id.in_(conversation_ids)))) if conversation_ids else []
            hmacs = list(db.scalars(select(ShipmentPrivateData.customer_phone_hmac).where(ShipmentPrivateData.shipment_id.in_(shipment_ids)))) if shipment_ids else []
            if conversation_ids:
                db.execute(delete(Message).where(Message.conversation_id.in_(conversation_ids)))
                db.execute(delete(ResolutionAction).where(ResolutionAction.conversation_id.in_(conversation_ids)))
                db.execute(delete(EvalConversation).where(EvalConversation.conversation_id.in_(conversation_ids)))
                db.execute(delete(AuthSession).where(AuthSession.conversation_id.in_(conversation_ids)))
                db.execute(delete(ConversationAccessToken).where(ConversationAccessToken.conversation_id.in_(conversation_ids)))
                db.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
            if event_ids:
                db.execute(delete(AuditLog).where(AuditLog.entity_id.in_([str(x) for x in event_ids])))
            if message_ids:
                db.execute(delete(AuditLog).where(AuditLog.entity_id.in_([str(x) for x in message_ids])))
            if hmacs:
                db.execute(delete(CustomerOptout).where(CustomerOptout.customer_phone_hmac.in_(hmacs)))
            if shipment_ids:
                db.execute(delete(NdrEvent).where(NdrEvent.shipment_id.in_(shipment_ids)))
                db.execute(delete(ShipmentItem).where(ShipmentItem.shipment_id.in_(shipment_ids)))
                db.execute(delete(ShipmentPrivateData).where(ShipmentPrivateData.shipment_id.in_(shipment_ids)))
                db.execute(delete(Shipment).where(Shipment.id.in_(shipment_ids)))
            db.commit()
        finally:
            db.close()
            engine.dispose()


def make_action(ctx, payload: ActionPayload):
    factory, _, data = ctx
    db = factory()
    try:
        action, created = create_pending_resolution_action(db, data["conversation_id"], payload)
        db.commit()
        return action.id, created
    finally:
        db.close()


def address_payload() -> ActionPayload:
    return ActionPayload(
        action="validate_address",
        address={"line1": "New Street 10", "city": "Pune", "landmark": "Near Mall"},
        pincode="411001",
    )


def test_valid_address_update_and_unserviceable_pincode(context):
    action_id, _ = make_action(context, address_payload())
    execute_resolution_action(action_id, MockTMSAdapter(serviceable=True), session_factory=context[0])
    db = context[0]()
    try:
        assert db.get(ResolutionAction, action_id).status == ResolutionActionStatus.SUCCEEDED.value
        private = db.scalar(select(ShipmentPrivateData).where(ShipmentPrivateData.shipment_id == context[2]["shipment_id"]))
        assert decrypt_text(private.encrypted_address_line1) == "New Street 10"
    finally:
        db.close()

    action_id, _ = make_action(context, ActionPayload(action="validate_address", address={"line1": "Another", "city": "Pune"}, pincode="411002"))
    adapter = MockTMSAdapter(serviceable=False)
    execute_resolution_action(action_id, adapter, session_factory=context[0])
    assert not adapter.calls
    db = context[0]()
    try:
        assert db.get(ResolutionAction, action_id).status == ResolutionActionStatus.FAILED.value
    finally:
        db.close()


def _customer_headers(client, conversation_id: int) -> dict:
    with SessionLocal() as db:
        raw_token = issue_conversation_access_token(db, conversation_id)
        db.commit()
    login = client.post("/api/v1/auth/customer/session", json={"access_token": raw_token})
    assert login.status_code == 200, login.text
    return {"X-CSRF-Token": client.cookies.get(CSRF_COOKIE) or ""}


def test_incomplete_address_is_rejected(context):
    with pytest.raises(ValueError):
        ActionPayload(action="validate_address", address={"line1": "Incomplete"})
    with TestClient(app) as client:
        headers = _customer_headers(client, context[2]["conversation_id"])
        response = client.post(
            f"/api/v1/conversations/{context[2]['conversation_id']}/messages",
            json={"channel_message_id": "ST4-ADDR-INCOMPLETE", "text": "My address is New Street", "channel": "webchat"},
            headers=headers,
        )
    assert response.status_code == 201
    assert response.json()["resolution_action_id"] is None


def test_prepaid_payment_link_remains_pending_and_confirmation_changes_shipment(context):
    payload = ActionPayload(action="switch_to_prepaid", payment_preference="prepaid")
    action_id, _ = make_action(context, payload)
    execute_resolution_action(action_id, MockTMSAdapter(), session_factory=context[0])
    db = context[0]()
    try:
        action = db.get(ResolutionAction, action_id)
        shipment = db.get(Shipment, context[2]["shipment_id"])
        assert action.status == ResolutionActionStatus.REQUIRES_RECONCILIATION.value
        assert shipment.payment_mode == "COD"
        assert db.scalar(select(AuditLog).where(AuditLog.entity_id == str(action_id))) is None
        outbound = db.scalars(select(Message).where(Message.conversation_id == context[2]["conversation_id"], Message.direction == "OUTBOUND")).all()
        assert outbound and "mock.invalid/payment" in decrypt_text(outbound[-1].encrypted_body)
    finally:
        db.close()

    action_id, _ = make_action(context, ActionPayload(action="switch_to_prepaid", payment_preference="prepaid"))
    execute_resolution_action(action_id, MockTMSAdapter(payment_outcome=TmsOutcome.CONFIRMED), session_factory=context[0], reconcile=True)
    db = context[0]()
    try:
        assert db.get(Shipment, context[2]["shipment_id"]).payment_mode == "PREPAID"
    finally:
        db.close()


def test_prepaid_rejects_non_cod_shipment(context):
    db = context[0]()
    try:
        db.get(Shipment, context[2]["shipment_id"]).payment_mode = "PREPAID"
        db.commit()
        with pytest.raises(ResolutionConflictError):
            create_pending_resolution_action(db, context[2]["conversation_id"], ActionPayload(action="switch_to_prepaid", payment_preference="prepaid"))
        db.rollback()
    finally:
        db.close()


def test_rto_requires_explicit_confirmation_and_ambiguous_reply_does_not_execute(context):
    with pytest.raises(ValueError):
        ActionPayload(action="rto")
    with TestClient(app) as client:
        headers = _customer_headers(client, context[2]["conversation_id"])
        first = client.post(
            f"/api/v1/conversations/{context[2]['conversation_id']}/messages",
            json={"channel_message_id": "ST4-RTO-1", "text": "I never ordered this", "channel": "webchat"},
            headers=headers,
        )
        ambiguous = client.post(
            f"/api/v1/conversations/{context[2]['conversation_id']}/messages",
            json={"channel_message_id": "ST4-RTO-2", "text": "maybe", "channel": "webchat"},
            headers=headers,
        )
    assert first.status_code == 201 and first.json()["resolution_action_id"] is None
    assert ambiguous.status_code == 201 and ambiguous.json()["resolution_action_id"] is None

    with TestClient(app) as client:
        headers = _customer_headers(client, context[2]["conversation_id"])
        confirmed = client.post(
            f"/api/v1/conversations/{context[2]['conversation_id']}/messages",
            json={"channel_message_id": "ST4-RTO-3", "text": "no", "channel": "webchat"},
            headers=headers,
        )
    assert confirmed.status_code == 201
    db = context[0]()
    try:
        action = db.scalar(select(ResolutionAction).where(ResolutionAction.conversation_id == context[2]["conversation_id"], ResolutionAction.action_type == "rto"))
        assert action.status == ResolutionActionStatus.SUCCEEDED.value
        assert db.get(Shipment, context[2]["shipment_id"]).status == "RTO"
    finally:
        db.close()


def test_duplicate_and_concurrent_address_actions(context):
    payload = address_payload()
    first_id, first_created = make_action(context, payload)
    second_id, second_created = make_action(context, payload)
    assert first_created is True and second_created is False and first_id == second_id


def test_concurrent_duplicate_address_creation(context):
    factory, _, data = context
    payload = address_payload()

    def create(_):
        db = factory()
        try:
            action, created = create_pending_resolution_action(db, data["conversation_id"], payload)
            db.commit()
            return action.id, created
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, range(2)))
    assert len({action_id for action_id, _ in results}) == 1
    assert sum(created for _, created in results) == 1


def test_adapter_failures_are_uncertain_and_do_not_claim_success(context):
    action_id, _ = make_action(context, address_payload())
    execute_resolution_action(action_id, MockTMSAdapter(outcome=TmsOutcome.TIMEOUT), session_factory=context[0])
    db = context[0]()
    try:
        assert db.get(ResolutionAction, action_id).status == ResolutionActionStatus.REQUIRES_RECONCILIATION.value
        assert db.get(Shipment, context[2]["shipment_id"]).status == "NDR_PENDING"
        outbound = db.scalars(select(Message).where(Message.conversation_id == context[2]["conversation_id"], Message.direction == "OUTBOUND")).all()
        assert "successfully" not in decrypt_text(outbound[-1].encrypted_body).lower()
    finally:
        db.close()


def test_stop_and_takeover_prevent_pending_action_execution(context):
    action_id, _ = make_action(context, address_payload())
    db = context[0]()
    try:
        take_over(db, context[2]["conversation_id"], TakeoverReason.OPERATOR_REQUESTED, "operator-1")
        db.commit()
    finally:
        db.close()
    adapter = MockTMSAdapter()
    execute_resolution_action(action_id, adapter, session_factory=context[0])
    assert not adapter.calls
    db = context[0]()
    try:
        assert db.get(ResolutionAction, action_id).status == ResolutionActionStatus.FAILED.value
    finally:
        db.close()


def test_reschedule_regression_remains_intact(context):
    payload = ActionPayload(action="reschedule_delivery", requested_delivery_date=valid_date(), requested_time_slot="morning")
    action_id, _ = make_action(context, payload)
    execute_resolution_action(action_id, MockTMSAdapter(), session_factory=context[0])
    db = context[0]()
    try:
        assert db.get(ResolutionAction, action_id).status == ResolutionActionStatus.SUCCEEDED.value
        assert db.get(Shipment, context[2]["shipment_id"]).status == "RESCHEDULED"
    finally:
        db.close()
