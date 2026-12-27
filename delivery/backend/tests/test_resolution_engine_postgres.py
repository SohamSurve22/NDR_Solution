"""PostgreSQL integration tests for Stage 3A resolution execution."""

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
from app.api.schemas import InboundMessageCreate
from app.core.auth import CSRF_COOKIE, issue_conversation_access_token
from app.core.database import SessionLocal
from app.core.security import decrypt_text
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
from app.services.resolution_engine import (
    MockTMSAdapter,
    ResolutionActionStatus,
    ResolutionConflictError,
    TmsOutcome,
    TmsResult,
    claim_resolution_action,
    classify_http_result,
    create_pending_reschedule_action,
    execute_resolution_action,
    finalize_resolution_action,
)


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL must point to a dedicated PostgreSQL test database",
)

IST = ZoneInfo("Asia/Kolkata")


def next_valid_date() -> date:
    today = datetime.now(IST).date()
    candidate = today + timedelta(days=1)
    if candidate.weekday() == 6:
        candidate += timedelta(days=1)
    return candidate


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
        "customer": {"name": "Test Customer", "phone": "9876543210"},
        "address": {"line1": "Test Street", "city": "Pune", "pincode": "411001"},
        "items": [{"sku": "TEST-SKU", "name": "Test Item", "qty": 1}],
    }


@pytest.fixture
def resolution_context():
    engine = create_engine(TEST_DATABASE_URL, pool_pre_ping=True)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    prefix = f"RES-{uuid4().hex[:12]}".upper()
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


def action_payload() -> ActionPayload:
    return ActionPayload(
        action="reschedule_delivery",
        requested_delivery_date=next_valid_date(),
        requested_time_slot="evening",
    )


def create_action(context, payload=None):
    session_factory, _, data = context
    db = session_factory()
    try:
        action, created = create_pending_reschedule_action(
            db, data["conversation_id"], payload or action_payload()
        )
        db.commit()
        return action.id, created
    finally:
        db.close()


def _customer_headers(client, conversation_id: int) -> dict:
    with SessionLocal() as db:
        raw_token = issue_conversation_access_token(db, conversation_id)
        db.commit()
    login = client.post("/api/v1/auth/customer/session", json={"access_token": raw_token})
    assert login.status_code == 200, login.text
    return {"X-CSRF-Token": client.cookies.get(CSRF_COOKIE) or ""}


def test_successful_rescheduling_via_customer_message(resolution_context):
    _, _, context = resolution_context
    target = next_valid_date().isoformat()
    with TestClient(app) as client:
        headers = _customer_headers(client, context["conversation_id"])
        first = client.post(
            f"/api/v1/conversations/{context['conversation_id']}/messages",
            json={
                "channel_message_id": "RES-MSG-1",
                "text": f"Please reschedule my delivery to {target} evening",
                "channel": "webchat",
            },
            headers=headers,
        )
        assert first.status_code == 201, first.text
        assert first.json()["reason_code"] == "reschedule_confirmation"
        assert first.json()["resolution_action_id"] is None

        response = client.post(
            f"/api/v1/conversations/{context['conversation_id']}/messages",
            json={
                "channel_message_id": "RES-MSG-2",
                "text": "yes",
                "channel": "webchat",
            },
            headers=headers,
        )
    assert response.status_code == 201, response.text
    assert response.json()["resolution_action_id"] is not None
    db = resolution_context[0]()
    try:
        action = db.get(ResolutionAction, response.json()["resolution_action_id"])
        assert action.status == ResolutionActionStatus.SUCCEEDED.value
        assert db.get(Shipment, context["shipment_id"]).status == "RESCHEDULED"
        outbound = db.scalars(select(Message).where(Message.conversation_id == context["conversation_id"], Message.direction == "OUTBOUND").order_by(Message.id.asc())).all()
        assert len(outbound) == 2
        assert "rescheduled successfully" in decrypt_text(outbound[-1].encrypted_body)
    finally:
        db.close()


def test_invalid_date_sunday_beyond_range_and_missing_slot(resolution_context):
    session_factory, _, context = resolution_context
    today = datetime.now(IST).date()
    invalid_dates = [today - timedelta(days=1), today + timedelta(days=4)]
    sunday = today + timedelta(days=(6 - today.weekday()) % 7)
    if sunday <= today:
        sunday += timedelta(days=7)
    for requested in invalid_dates + [sunday]:
        db = session_factory()
        try:
            with pytest.raises(ResolutionConflictError):
                create_pending_reschedule_action(
                    db,
                    context["conversation_id"],
                    ActionPayload(action="reschedule_delivery", requested_delivery_date=requested, requested_time_slot="morning"),
                )
            db.rollback()
        finally:
            db.close()
    with pytest.raises(ValueError):
        ActionPayload(action="reschedule_delivery", requested_delivery_date=next_valid_date())


def test_ineligible_shipment_is_rejected(resolution_context):
    session_factory, _, context = resolution_context
    db = session_factory()
    try:
        db.get(Shipment, context["shipment_id"]).status = "DELIVERED"
        db.commit()
        with pytest.raises(ResolutionConflictError):
            create_pending_reschedule_action(db, context["conversation_id"], action_payload())
        db.rollback()
    finally:
        db.close()


def test_duplicate_action_creation_is_idempotent(resolution_context):
    first_id, first_created = create_action(resolution_context)
    second_id, second_created = create_action(resolution_context)
    assert first_created is True
    assert second_created is False
    assert second_id == first_id


def test_concurrent_claiming_allows_only_one_execution_claim(resolution_context):
    action_id, _ = create_action(resolution_context)
    session_factory = resolution_context[0]

    def claim(_):
        db = session_factory()
        try:
            action, claimed = claim_resolution_action(db, action_id)
            db.commit()
            return action.status, action.attempt_count, claimed
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, range(2)))
    assert sum(claimed for _, _, claimed in results) == 1
    assert all(status == ResolutionActionStatus.EXECUTING.value for status, _, _ in results)


def test_successful_execution_and_same_key_retry(resolution_context):
    action_id, _ = create_action(resolution_context)
    adapter = MockTMSAdapter(outcome=TmsOutcome.CONFIRMED)
    execute_resolution_action(action_id, adapter, session_factory=resolution_context[0])
    execute_resolution_action(action_id, adapter, session_factory=resolution_context[0])
    assert len(adapter.calls) == 1
    db = resolution_context[0]()
    try:
        action = db.get(ResolutionAction, action_id)
        assert action.status == ResolutionActionStatus.SUCCEEDED.value
        assert action.attempt_count == 1
    finally:
        db.close()


@pytest.mark.parametrize(
    "outcome,status,error_code",
    [
        (TmsOutcome.DEFINITIVE_FAILURE, ResolutionActionStatus.FAILED.value, "http_400"),
        (TmsOutcome.RATE_LIMITED, ResolutionActionStatus.REQUIRES_RECONCILIATION.value, "http_429"),
        (TmsOutcome.TRANSIENT_FAILURE, ResolutionActionStatus.REQUIRES_RECONCILIATION.value, "http_500"),
        (TmsOutcome.TIMEOUT, ResolutionActionStatus.REQUIRES_RECONCILIATION.value, "timeout"),
        (TmsOutcome.UNKNOWN, ResolutionActionStatus.REQUIRES_RECONCILIATION.value, "unknown"),
    ],
)
def test_failure_and_uncertain_outcomes(outcome, status, error_code, resolution_context):
    action_id, _ = create_action(resolution_context)
    adapter = MockTMSAdapter(outcome=outcome, error_code=error_code)
    execute_resolution_action(action_id, adapter, session_factory=resolution_context[0])
    db = resolution_context[0]()
    try:
        action = db.get(ResolutionAction, action_id)
        assert action.status == status
        assert action.error_code == error_code
        assert db.get(Shipment, resolution_context[2]["shipment_id"]).status == "NDR_PENDING"
        outbound = db.scalars(select(Message).where(Message.conversation_id == resolution_context[2]["conversation_id"], Message.direction == "OUTBOUND")).all()
        assert len(outbound) == 1
        assert "rescheduled successfully" not in decrypt_text(outbound[0].encrypted_body)
    finally:
        db.close()


def test_rollback_during_finalization_preserves_executing_state(resolution_context):
    action_id, _ = create_action(resolution_context)
    db = resolution_context[0]()
    try:
        claim_resolution_action(db, action_id)
        db.commit()
        try:
            finalize_resolution_action(db, action_id, TmsResult(outcome=TmsOutcome.CONFIRMED))
            raise RuntimeError("simulated finalization failure")
        except RuntimeError:
            db.rollback()
    finally:
        db.close()
    db = resolution_context[0]()
    try:
        assert db.get(ResolutionAction, action_id).status == ResolutionActionStatus.EXECUTING.value
    finally:
        db.close()


def test_http_classifier_does_not_invent_success_from_undocumented_body():
    assert classify_http_result(200).outcome == TmsOutcome.UNKNOWN
    assert classify_http_result(400).outcome == TmsOutcome.DEFINITIVE_FAILURE
    assert classify_http_result(429, 12).retry_after_seconds == 12
    assert classify_http_result(500).outcome == TmsOutcome.TRANSIENT_FAILURE
