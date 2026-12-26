"""PostgreSQL integration tests for Stage 2 customer messaging."""

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from app.agent.orchestrator import DeterministicMockIntentProvider
from app.api.schemas import InboundMessageCreate
from app.core.auth import CSRF_COOKIE, issue_conversation_access_token
from app.core.database import SessionLocal
from app.core.security import encrypt_text, phone_hmac
from app.main import app
from app.models import (
    AuthSession,
    ConversationAccessToken,
    EvalConversation,
    AuditLog,
    Conversation,
    CustomerOptout,
    Message,
    NdrEvent,
    ResolutionAction,
    Shipment,
    ShipmentItem,
    ShipmentPrivateData,
)
from app.services.customer_messaging import process_inbound_message


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL must point to a dedicated PostgreSQL test database",
)


def ndr_payload(prefix: str) -> dict:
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
def conversation_context():
    engine = create_engine(TEST_DATABASE_URL, pool_pre_ping=True)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    prefix = f"MSG-{uuid4().hex[:12]}".upper()
    with TestClient(app) as client:
        response = client.post("/api/v1/ndr-events", json=ndr_payload(prefix))
    assert response.status_code == 201, response.text
    context = response.json()
    try:
        yield session_factory, prefix, context
    finally:
        db = session_factory()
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


def _authenticate_customer(client, conversation_id: int) -> dict:
    with SessionLocal() as db:
        raw_token = issue_conversation_access_token(db, conversation_id)
        db.commit()
    response = client.post("/api/v1/auth/customer/session", json={"access_token": raw_token})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": client.cookies.get(CSRF_COOKIE) or ""}


def send(conversation_id: int, message_id: str, text: str):
    with TestClient(app) as client:
        headers = _authenticate_customer(client, conversation_id)
        return client.post(
            f"/api/v1/conversations/{conversation_id}/messages",
            json={
                "channel_message_id": message_id,
                "text": text,
                "channel": "webchat",
                "channel_metadata": {"source": "integration-test"},
            },
            headers=headers,
        )


def send_action(conversation_id: int, action: str, context_id: str):
    with TestClient(app) as client:
        headers = _authenticate_customer(client, conversation_id)
        return client.post(
            f"/api/v1/conversations/{conversation_id}/messages",
            json={"action": action, "context_id": context_id, "channel": "webchat"},
            headers=headers,
        )


def add_outbound(session_factory, conversation_id: int, status: str, kind: str, suffix: str) -> None:
    db = session_factory()
    try:
        db.add(
            Message(
                conversation_id=conversation_id,
                direction="OUTBOUND",
                encrypted_body=encrypt_text(f"outbound-{suffix}"),
                channel_message_id=f"OUTBOUND-{suffix}",
                delivery_status=status,
                message_kind=kind,
            )
        )
        db.commit()
    finally:
        db.close()


def test_valid_inbound_message_and_policy_decision_persisted(conversation_context):
    session_factory, _, context = conversation_context
    response = send(context["conversation_id"], "MSG-1", "I need help")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["processing_status"] == "processed"
    assert body["decision_type"] == "ask_clarification"
    assert body["outbound_message_id"] is not None
    assert isinstance(body["assistant_message"], str)

    db = session_factory()
    try:
        inbound = db.get(Message, body["message_id"])
        assert inbound.direction == "INBOUND"
        assert inbound.delivery_status == "RECEIVED"
        assert inbound.message_kind == "inbound"
        conversation = db.get(Conversation, context["conversation_id"])
        assert conversation.status == "awaiting_customer"
        assert db.scalar(select(AuditLog).where(AuditLog.entity_id == str(inbound.id))) is not None
    finally:
        db.close()


def test_duplicate_inbound_message_is_not_processed_twice(conversation_context):
    session_factory, _, context = conversation_context
    first = send(context["conversation_id"], "MSG-DUP", "I need help")
    second = send(context["conversation_id"], "MSG-DUP", "I need help")
    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["created"] is False
    db = session_factory()
    try:
        assert db.scalar(select(Message).where(Message.channel_message_id == "MSG-DUP", Message.direction == "INBOUND")) is not None
        assert db.scalar(select(Message).where(Message.conversation_id == context["conversation_id"], Message.direction == "OUTBOUND")) is not None
        assert db.query(Message).filter(Message.conversation_id == context["conversation_id"], Message.direction == "OUTBOUND").count() == 1
    finally:
        db.close()


def test_invalid_conversation_and_payload(conversation_context):
    own_id = conversation_context[2]["conversation_id"]
    with TestClient(app) as client:
        unauthenticated = client.post(
            "/api/v1/conversations/999999999/messages",
            json={"channel_message_id": "MSG-NOT-FOUND", "text": "hello", "channel": "webchat"},
        )
        assert unauthenticated.status_code == 401
        headers = _authenticate_customer(client, own_id)
        unknown = client.post(
            "/api/v1/conversations/999999999/messages",
            json={"channel_message_id": "MSG-NOT-FOUND", "text": "hello", "channel": "webchat"},
            headers=headers,
        )
        assert unknown.status_code in (403, 404)
        response = client.post(
            f"/api/v1/conversations/{own_id}/messages",
            json={"channel_message_id": "bad id", "text": ""},
            headers=headers,
        )
    assert response.status_code == 422


def test_stop_persists_optout_cancels_pending_and_blocks_future_processing(conversation_context):
    session_factory, _, context = conversation_context
    first = send(context["conversation_id"], "MSG-BEFORE-STOP", "I need help")
    assert first.status_code == 201
    stop = send(context["conversation_id"], "MSG-STOP", "STOP")
    assert stop.status_code == 201
    assert stop.json()["processing_status"] == "blocked"

    db = session_factory()
    try:
        private = db.scalar(select(ShipmentPrivateData).where(ShipmentPrivateData.shipment_id == context["shipment_id"]))
        assert db.scalar(select(CustomerOptout).where(CustomerOptout.customer_phone_hmac == private.customer_phone_hmac)) is not None
        pending = db.scalars(select(Message).where(Message.conversation_id == context["conversation_id"], Message.direction == "OUTBOUND")).all()
        assert pending and all(message.delivery_status == "CANCELLED" for message in pending)
    finally:
        db.close()

    future = send(context["conversation_id"], "MSG-AFTER-STOP", "hello again")
    assert future.status_code == 201, future.text
    assert future.json()["processing_status"] == "blocked"
    db = session_factory()
    try:
        assert db.query(Message).filter(Message.conversation_id == context["conversation_id"], Message.direction == "OUTBOUND").count() == 1
    finally:
        db.close()


def test_natural_language_optout_persists_and_blocks_future_processing(conversation_context):
    session_factory, _, context = conversation_context

    response = send(context["conversation_id"], "MSG-NATURAL-OPTOUT", "Please stop messaging me")

    assert response.status_code == 201
    assert response.json()["processing_status"] == "blocked"
    db = session_factory()
    try:
        private = db.scalar(select(ShipmentPrivateData).where(ShipmentPrivateData.shipment_id == context["shipment_id"]))
        assert db.scalar(select(CustomerOptout).where(CustomerOptout.customer_phone_hmac == private.customer_phone_hmac)) is not None
    finally:
        db.close()

    future = send(context["conversation_id"], "MSG-NATURAL-OPTOUT-AFTER", "Can you help with delivery?")

    assert future.status_code == 201
    assert future.json()["processing_status"] == "blocked"


def test_human_takeover_blocks_automated_reply(conversation_context):
    from app.agent.state import TakeoverReason, take_over

    session_factory, _, context = conversation_context
    db = session_factory()
    try:
        take_over(db, context["conversation_id"], TakeoverReason.OPERATOR_REQUESTED, "operator-1")
        db.commit()
    finally:
        db.close()
    response = send(context["conversation_id"], "MSG-HUMAN", "I need help")
    assert response.status_code == 201, response.text
    assert response.json()["processing_status"] == "blocked"
    db = session_factory()
    try:
        assert db.scalar(select(Message).where(Message.conversation_id == context["conversation_id"], Message.direction == "OUTBOUND")) is None
    finally:
        db.close()


def test_closed_conversation_is_blocked(conversation_context):
    session_factory, _, context = conversation_context
    db = session_factory()
    try:
        db.get(Conversation, context["conversation_id"]).status = "CLOSED"
        db.commit()
    finally:
        db.close()
    response = send(context["conversation_id"], "MSG-CLOSED", "hello")
    assert response.status_code == 201, response.text
    assert response.json()["processing_status"] == "blocked"


def test_deterministic_stop_variant_and_optout_identity(conversation_context):
    session_factory, _, context = conversation_context
    response = send(context["conversation_id"], "MSG-UNSUB", "unsubscribe")
    assert response.status_code == 201
    assert response.json()["reason_code"] == "opt_out"
    db = session_factory()
    try:
        private = db.scalar(select(ShipmentPrivateData).where(ShipmentPrivateData.shipment_id == context["shipment_id"]))
        assert private.customer_phone_hmac == phone_hmac("+919876543210")
    finally:
        db.close()


def test_concurrent_duplicate_message_processing(conversation_context):
    _, _, context = conversation_context

    def submit(_):
        return send(context["conversation_id"], "MSG-CONCURRENT", "I need help")

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(submit, range(2)))
    assert sorted(response.status_code for response in responses) == [200, 201]


def test_service_rolls_back_inbound_on_processing_failure(conversation_context):
    session_factory, _, context = conversation_context

    class FailingProvider:
        def classify(self, message):
            raise RuntimeError("intent provider failure")

    db = session_factory()
    try:
        with pytest.raises(RuntimeError):
            process_inbound_message(
                db,
                context["conversation_id"],
                InboundMessageCreate(channel_message_id="MSG-ROLLBACK", text="hello"),
                intent_provider=FailingProvider(),
            )
        db.rollback()
        assert db.scalar(select(Message).where(Message.channel_message_id == "MSG-ROLLBACK")) is None
    finally:
        db.close()


def test_structured_request_human_persists_takeover_and_is_idempotent(conversation_context):
    session_factory, _, context = conversation_context
    first = send_action(context["conversation_id"], "REQUEST_HUMAN", "ACTION-HUMAN-1")
    duplicate = send_action(context["conversation_id"], "REQUEST_HUMAN", "ACTION-HUMAN-1")
    assert first.status_code == 201 and first.json()["action_status"] == "applied"
    assert duplicate.status_code == 200 and duplicate.json()["action_status"] == "already_processed"
    db = session_factory()
    try:
        conversation = db.get(Conversation, context["conversation_id"])
        assert conversation.status == "human_takeover"
        assert conversation.human_takeover is True
        assert conversation.takeover_reason == "customer_requested"
        assert db.query(Message).filter(Message.conversation_id == conversation.id, Message.direction == "OUTBOUND").count() == 0
    finally:
        db.close()


def test_structured_optout_cancels_pending_after_takeover_and_blocks_future_messages(conversation_context):
    session_factory, _, context = conversation_context
    first = send(context["conversation_id"], "ACTION-BEFORE-OPTOUT", "I need help")
    assert first.status_code == 201
    takeover = send_action(context["conversation_id"], "REQUEST_HUMAN", "ACTION-HUMAN-2")
    assert takeover.status_code == 201
    optout = send_action(context["conversation_id"], "OPT_OUT", "ACTION-OPTOUT-1")
    duplicate = send_action(context["conversation_id"], "OPT_OUT", "ACTION-OPTOUT-1")
    assert optout.status_code == 201 and optout.json()["action_status"] == "applied"
    assert duplicate.status_code == 200 and duplicate.json()["action_status"] == "already_processed"
    db = session_factory()
    try:
        private = db.scalar(select(ShipmentPrivateData).where(ShipmentPrivateData.shipment_id == context["shipment_id"]))
        conversation = db.get(Conversation, context["conversation_id"])
        assert db.scalar(select(CustomerOptout).where(CustomerOptout.customer_phone_hmac == private.customer_phone_hmac)) is not None
        assert conversation.resolution_status == "opted_out"
        assert conversation.status == "closed"
        outbound = db.scalars(select(Message).where(Message.conversation_id == conversation.id, Message.direction == "OUTBOUND")).all()
        assert outbound and all(message.delivery_status == "CANCELLED" for message in outbound)
        assert db.scalar(select(AuditLog).where(AuditLog.entity_type == "CONVERSATION", AuditLog.entity_id == str(conversation.id), AuditLog.action == "customer_opt_out")) is not None
    finally:
        db.close()
    future = send(context["conversation_id"], "ACTION-AFTER-OPTOUT", "hello")
    assert future.status_code == 201
    assert future.json()["processing_status"] == "blocked"


def test_structured_request_human_cancels_automated_but_preserves_operator_pending(conversation_context):
    session_factory, _, context = conversation_context
    add_outbound(session_factory, context["conversation_id"], "PENDING", "response", "REQUEST-AUTO-PENDING")
    add_outbound(session_factory, context["conversation_id"], "PENDING", "operator", "REQUEST-OPERATOR-PENDING")

    response = send_action(context["conversation_id"], "REQUEST_HUMAN", "ACTION-HUMAN-CANCEL-1")
    assert response.status_code == 201
    db = session_factory()
    try:
        rows = db.scalars(select(Message).where(Message.conversation_id == context["conversation_id"], Message.channel_message_id.like("OUTBOUND-REQUEST-%"))).all()
        statuses = {message.message_kind: message.delivery_status for message in rows}
        assert statuses == {"response": "CANCELLED", "operator": "PENDING"}
    finally:
        db.close()


def test_operator_takeover_cancels_automated_but_preserves_operator_claimed(conversation_context):
    from app.agent.state import TakeoverReason, take_over

    session_factory, _, context = conversation_context
    add_outbound(session_factory, context["conversation_id"], "CLAIMED", "response", "TAKEOVER-AUTO-CLAIMED")
    add_outbound(session_factory, context["conversation_id"], "CLAIMED", "operator", "TAKEOVER-OPERATOR-CLAIMED")
    db = session_factory()
    try:
        take_over(db, context["conversation_id"], TakeoverReason.OPERATOR_REQUESTED, "operator-1")
        db.commit()
        rows = db.scalars(select(Message).where(Message.conversation_id == context["conversation_id"], Message.channel_message_id.like("OUTBOUND-TAKEOVER-%"))).all()
        statuses = {message.message_kind: message.delivery_status for message in rows}
        assert statuses == {"response": "CANCELLED", "operator": "CLAIMED"}
    finally:
        db.close()


def test_structured_optout_cancels_pending_and_claimed_operator_messages(conversation_context):
    session_factory, _, context = conversation_context
    add_outbound(session_factory, context["conversation_id"], "PENDING", "response", "OPTOUT-AUTO-PENDING")
    add_outbound(session_factory, context["conversation_id"], "CLAIMED", "operator", "OPTOUT-OPERATOR-CLAIMED")

    response = send_action(context["conversation_id"], "OPT_OUT", "ACTION-OPTOUT-CANCEL-1")
    assert response.status_code == 201
    db = session_factory()
    try:
        rows = db.scalars(select(Message).where(Message.conversation_id == context["conversation_id"], Message.channel_message_id.like("OUTBOUND-OPTOUT-%"))).all()
        assert {message.delivery_status for message in rows} == {"CANCELLED"}
    finally:
        db.close()


def test_natural_language_stop_cancels_pending_and_claimed_operator_messages(conversation_context):
    session_factory, _, context = conversation_context
    add_outbound(session_factory, context["conversation_id"], "CLAIMED", "response", "STOP-AUTO-CLAIMED")
    add_outbound(session_factory, context["conversation_id"], "PENDING", "operator", "STOP-OPERATOR-PENDING")

    response = send(context["conversation_id"], "MSG-STOP-CANCEL-1", "STOP")
    assert response.status_code == 201
    db = session_factory()
    try:
        rows = db.scalars(select(Message).where(Message.conversation_id == context["conversation_id"], Message.channel_message_id.like("OUTBOUND-STOP-%"))).all()
        assert {message.delivery_status for message in rows} == {"CANCELLED"}
    finally:
        db.close()
