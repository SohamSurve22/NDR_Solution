"""PostgreSQL-backed authentication, RBAC, WebSocket and evaluation-hook tests."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.api import realtime
from app.core.auth import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    hash_password,
    issue_conversation_access_token,
    session_ttl_seconds,
)
from app.core.database import SessionLocal
from app.main import app
from app.models import (
    AuditLog,
    AuthSession,
    Conversation,
    ConversationAccessToken,
    CustomerOptout,
    EvalConversation,
    Message,
    NdrEvent,
    Operator,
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


class DeterministicOnlyIntentProvider:
    """Avoid external Gemini calls in tests; keep deterministic behavior."""

    def __init__(self, *, fallback, **kwargs):
        self.fallback = fallback

    def classify(self, message):
        return self.fallback.classify(message)


@pytest.fixture(autouse=True)
def deterministic_intents(monkeypatch):
    monkeypatch.setattr(
        "app.services.customer_messaging.GeminiIntentProvider",
        DeterministicOnlyIntentProvider,
    )


@pytest.fixture
def operator_account():
    username = f"ops-{uuid4().hex[:12]}"
    password = "test-operator-pass-123"
    with SessionLocal() as db:
        operator = Operator(
            username=username,
            password_hash=hash_password(password),
            role="OPERATOR",
            is_active=True,
        )
        db.add(operator)
        db.commit()
        operator_id = operator.id
    try:
        yield username, password
    finally:
        with SessionLocal() as db:
            db.execute(delete(AuthSession).where(AuthSession.operator_id == operator_id))
            db.execute(
                delete(AuditLog).where(
                    AuditLog.entity_type == "OPERATOR",
                    AuditLog.entity_id == str(operator_id),
                )
            )
            db.execute(delete(Operator).where(Operator.id == operator_id))
            db.commit()


def _ndr_payload(prefix: str) -> dict:
    return {
        "ndr_id": f"{prefix}-NDR",
        "awb": f"{prefix}-AWB",
        "brand": "Auth Test Brand",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "courier_remark": "Test",
        "attempt_no": 1,
        "attempted_at": "2026-12-24T10:00:00+05:30",
        "payment_mode": "COD",
        "cod_amount": "199.00",
        "customer": {"name": "Auth Customer", "phone": "9876543210", "preferred_language": "en"},
        "address": {"line1": "Auth Street", "city": "Pune", "pincode": "411001"},
        "items": [{"sku": "AUTH-SKU", "name": "Item", "qty": 1}],
    }


def _cleanup_conversation_prefix(prefix: str, extra_awb_prefixes: tuple[str, ...] = ()) -> None:
    with SessionLocal() as db:
        awb_patterns = [f"{prefix}%", *[f"{item}%" for item in extra_awb_prefixes]]
        shipment_ids: list[int] = []
        for pattern in awb_patterns:
            shipment_ids.extend(db.scalars(select(Shipment.id).where(Shipment.awb.like(pattern))))
        conversation_ids = (
            list(db.scalars(select(Conversation.id).where(Conversation.shipment_id.in_(shipment_ids))))
            if shipment_ids
            else []
        )
        event_ids = (
            list(db.scalars(select(NdrEvent.id).where(NdrEvent.shipment_id.in_(shipment_ids))))
            if shipment_ids
            else []
        )
        if conversation_ids:
            eval_rows = list(
                db.scalars(select(EvalConversation).where(EvalConversation.conversation_id.in_(conversation_ids)))
            )
            for row in eval_rows:
                db.delete(row)
            db.flush()
            db.execute(delete(AuthSession).where(AuthSession.conversation_id.in_(conversation_ids)))
            db.execute(
                delete(ConversationAccessToken).where(ConversationAccessToken.conversation_id.in_(conversation_ids))
            )
            db.execute(
                delete(AuditLog).where(
                    AuditLog.entity_type == "CONVERSATION",
                    AuditLog.entity_id.in_([str(item) for item in conversation_ids]),
                )
            )
            db.execute(delete(Message).where(Message.conversation_id.in_(conversation_ids)))
            db.execute(delete(ResolutionAction).where(ResolutionAction.conversation_id.in_(conversation_ids)))
            db.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
        if event_ids:
            db.execute(delete(AuditLog).where(AuditLog.entity_id.in_([str(item) for item in event_ids])))
        if shipment_ids:
            db.execute(delete(NdrEvent).where(NdrEvent.shipment_id.in_(shipment_ids)))
            db.execute(delete(ShipmentItem).where(ShipmentItem.shipment_id.in_(shipment_ids)))
            db.execute(delete(ShipmentPrivateData).where(ShipmentPrivateData.shipment_id.in_(shipment_ids)))
            db.execute(delete(Shipment).where(Shipment.id.in_(shipment_ids)))
        db.commit()


@pytest.fixture
def conversation_factory():
    prefixes: list[str] = []

    def create() -> dict:
        prefix = f"AUTH-{uuid4().hex[:12]}".upper()
        prefixes.append(prefix)
        with TestClient(app) as client:
            response = client.post("/api/v1/ndr-events", json=_ndr_payload(prefix))
        assert response.status_code == 201, response.text
        return response.json()

    try:
        yield create
    finally:
        for prefix in prefixes:
            _cleanup_conversation_prefix(prefix)


@pytest.fixture
def conversation(conversation_factory):
    return conversation_factory()


def login_operator(client: TestClient, username: str, password: str):
    return client.post("/api/v1/auth/operator/login", json={"username": username, "password": password})


def csrf_headers(client: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": client.cookies.get(CSRF_COOKIE) or ""}


def login_customer(client: TestClient, conversation_id: int):
    with SessionLocal() as db:
        raw_token = issue_conversation_access_token(db, conversation_id)
        db.commit()
    return client.post("/api/v1/auth/customer/session", json={"access_token": raw_token})


# 1. Successful operator login
def test_operator_login_success_sets_httponly_cookie(operator_account):
    username, password = operator_account
    with TestClient(app) as client:
        response = login_operator(client, username, password)
        assert response.status_code == 200, response.text
        assert response.json() == {"role": "OPERATOR", "username": username, "conversation_id": None}
        set_cookie = response.headers.get("set-cookie", "")
        assert "httponly" in set_cookie.lower()
        assert "samesite=lax" in set_cookie.lower()
        me = client.get("/api/v1/auth/me")
        assert me.status_code == 200
        assert me.json()["role"] == "OPERATOR"
    with SessionLocal() as db:
        operator = db.query(Operator).filter(Operator.username == username).one()
        assert operator.password_hash.startswith("$argon2id$")
        assert password not in operator.password_hash


# 2. Invalid operator credentials
def test_operator_login_invalid_credentials(operator_account):
    username, _ = operator_account
    with TestClient(app) as client:
        wrong_password = login_operator(client, username, "wrong-password-000")
        assert wrong_password.status_code == 401
        assert client.cookies.get(SESSION_COOKIE) is None
        unknown_user = login_operator(client, "no-such-operator", "wrong-password-000")
        assert unknown_user.status_code == 401


# 3. Customer conversation access
def test_customer_conversation_access_via_access_credential(conversation):
    conversation_id = conversation["conversation_id"]
    with TestClient(app) as client:
        demo = client.post("/api/v1/demo/conversations")
        assert demo.status_code == 201
        token = demo.json()["customer_access_token"]
        exchanged = client.post("/api/v1/auth/customer/session", json={"access_token": token})
        assert exchanged.status_code == 200, exchanged.text
        assert exchanged.json()["role"] == "CUSTOMER"
        assert "httponly" in exchanged.headers.get("set-cookie", "").lower()
        me = client.get("/api/v1/auth/me")
        assert me.json()["role"] == "CUSTOMER"
        # Access credential is single-use and stored only as a hash.
        reused = TestClient(app).post("/api/v1/auth/customer/session", json={"access_token": token})
        assert reused.status_code == 401

    with SessionLocal() as client_db:
        session_rows = client_db.query(AuthSession).filter(AuthSession.role == "CUSTOMER").all()
        assert all(len(row.token_hash) == 64 for row in session_rows)
        token_rows = client_db.query(ConversationAccessToken).all()
        assert all(len(row.token_hash) == 64 for row in token_rows)

    with TestClient(app) as client:
        assert login_customer(client, conversation_id).status_code == 200
        response = client.post(
            f"/api/v1/conversations/{conversation_id}/messages",
            json={"channel_message_id": f"cust-{uuid4().hex}", "text": "I need help", "channel": "webchat"},
            headers=csrf_headers(client),
        )
        assert response.status_code == 201, response.text


def test_customer_invalid_or_expired_access_credential_rejected(conversation):
    with SessionLocal() as db:
        raw = issue_conversation_access_token(db, conversation["conversation_id"], ttl_seconds=-5)
        db.commit()
    with TestClient(app) as client:
        assert client.post("/api/v1/auth/customer/session", json={"access_token": raw}).status_code == 401
        assert client.post("/api/v1/auth/customer/session", json={"access_token": "x" * 43}).status_code == 401


# 4. Customer attempting to access another conversation
def test_customer_cannot_access_another_conversation(conversation_factory):
    first = conversation_factory()
    second = conversation_factory()
    with TestClient(app) as client:
        assert login_customer(client, first["conversation_id"]).status_code == 200
        denied_msg = client.post(
            f"/api/v1/conversations/{second['conversation_id']}/messages",
            json={"channel_message_id": f"x-{uuid4().hex}", "text": "hello", "channel": "webchat"},
            headers=csrf_headers(client),
        )
        assert denied_msg.status_code == 403
        with pytest.raises(Exception):
            with client.websocket_connect(f"/api/v1/ws/conversations/{second['conversation_id']}"):
                pass


# 5. Customer attempting to access operator APIs
def test_customer_cannot_access_operator_apis(conversation):
    with TestClient(app) as client:
        assert login_customer(client, conversation["conversation_id"]).status_code == 200
        assert client.get("/api/v1/operator/overview").status_code == 403
        assert client.get("/api/v1/operator/conversations").status_code == 403
        assert client.get(f"/api/v1/operator/conversations/{conversation['conversation_id']}").status_code == 403
        takeover = client.post(
            f"/api/v1/operator/conversations/{conversation['conversation_id']}/takeover",
            json={"reason": "operator_requested"},
            headers=csrf_headers(client),
        )
        assert takeover.status_code == 403


# 6. Operator access to dashboard
def test_operator_can_access_dashboard(operator_account, conversation):
    username, password = operator_account
    with TestClient(app) as client:
        assert login_operator(client, username, password).status_code == 200
        overview = client.get("/api/v1/operator/overview")
        assert overview.status_code == 200
        assert "phone" not in overview.text.lower()
        listing = client.get("/api/v1/operator/conversations?page=1&page_size=100")
        assert listing.status_code == 200
        assert any(
            item["conversation_id"] == conversation["conversation_id"]
            for item in listing.json()["items"]
        )
        detail = client.get(f"/api/v1/operator/conversations/{conversation['conversation_id']}")
        assert detail.status_code == 200
        # Operator role cannot use the customer chat endpoint as a customer.
        denied = client.post(
            f"/api/v1/conversations/{conversation['conversation_id']}/messages",
            json={"channel_message_id": f"op-{uuid4().hex}", "text": "hi", "channel": "webchat"},
            headers=csrf_headers(client),
        )
        assert denied.status_code == 403


# 7. Unauthenticated HTTP requests
def test_unauthenticated_http_requests_are_rejected(conversation):
    conversation_id = conversation["conversation_id"]
    with TestClient(app) as client:
        assert client.get("/api/v1/auth/me").status_code == 401
        assert client.get("/api/v1/operator/overview").status_code == 401
        assert client.get("/api/v1/operator/conversations").status_code == 401
        assert (
            client.post(
                f"/api/v1/operator/conversations/{conversation_id}/takeover",
                json={"reason": "operator_requested"},
            ).status_code
            == 401
        )
        assert (
            client.post(
                f"/api/v1/conversations/{conversation_id}/messages",
                json={"channel_message_id": f"unauth-{uuid4().hex}", "text": "hi", "channel": "webchat"},
            ).status_code
            == 401
        )


# 8. Unauthenticated WebSocket connection
def test_unauthenticated_websocket_is_rejected(conversation):
    with TestClient(app) as client:
        with pytest.raises(Exception):
            with client.websocket_connect(
                f"/api/v1/ws/conversations/{conversation['conversation_id']}?role=operator"
            ):
                pass


# 9. Customer WebSocket ownership validation
def test_customer_websocket_ownership_validation(conversation_factory):
    first = conversation_factory()
    second = conversation_factory()
    with TestClient(app) as client:
        assert login_customer(client, first["conversation_id"]).status_code == 200
        with client.websocket_connect(f"/api/v1/ws/conversations/{first['conversation_id']}?role=operator") as socket:
            socket.send_json({"type": "conversation.join", "conversation_id": first["conversation_id"]})
            joined = socket.receive_json()
            assert joined["type"] == "conversation.join"
            assert joined["role"] == "customer"
        with pytest.raises(Exception):
            with client.websocket_connect(f"/api/v1/ws/conversations/{second['conversation_id']}"):
                pass


# 10. Operator WebSocket authorization
def test_operator_websocket_authorization(operator_account, conversation):
    username, password = operator_account
    with TestClient(app) as client:
        assert login_operator(client, username, password).status_code == 200
        with client.websocket_connect(f"/api/v1/ws/conversations/{conversation['conversation_id']}") as socket:
            socket.send_json({"type": "conversation.join", "conversation_id": conversation["conversation_id"]})
            assert socket.receive_json()["role"] == "operator"
            socket.send_json({"type": "operator.typing", "active": True})
            typing = socket.receive_json()
            assert typing["type"] == "operator.typing"
    with TestClient(app) as anonymous:
        with pytest.raises(Exception):
            with anonymous.websocket_connect(f"/api/v1/ws/conversations/{conversation['conversation_id']}"):
                pass


# 11. Customer attempting takeover (WebSocket)
def test_customer_cannot_perform_takeover_over_websocket(conversation):
    conversation_id = conversation["conversation_id"]
    with TestClient(app) as client:
        assert login_customer(client, conversation_id).status_code == 200
        with client.websocket_connect(f"/api/v1/ws/conversations/{conversation_id}") as socket:
            socket.send_json({"type": "conversation.join", "conversation_id": conversation_id})
            socket.receive_json()
            socket.send_json({"type": "operator.takeover"})
            error = socket.receive_json()
            assert error["type"] == "connection.error"
            assert error["code"] == "forbidden_event"


def _recv_until(socket, expected_type: str, limit: int = 30) -> dict:
    for _ in range(limit):
        payload = socket.receive_json()
        if payload.get("type") == expected_type:
            return payload
    raise AssertionError(f"did not receive event type {expected_type}")


# 12. Operator takeover and handback, AI blocked/resumed
def test_operator_takeover_blocks_ai_and_handback_resumes_it(operator_account, conversation):
    username, password = operator_account
    conversation_id = conversation["conversation_id"]
    with TestClient(app) as operator_client:
        assert login_operator(operator_client, username, password).status_code == 200
        with operator_client.websocket_connect(f"/api/v1/ws/conversations/{conversation_id}") as operator_socket:
            operator_socket.send_json({"type": "conversation.join", "conversation_id": conversation_id})
            operator_socket.receive_json()

            with TestClient(app) as customer_client:
                assert login_customer(customer_client, conversation_id).status_code == 200
                with customer_client.websocket_connect(f"/api/v1/ws/conversations/{conversation_id}") as customer_socket:
                    customer_socket.send_json({"type": "conversation.join", "conversation_id": conversation_id})
                    customer_socket.receive_json()

                    operator_socket.send_json({"type": "operator.takeover"})
                    assert _recv_until(operator_socket, "operator.takeover")["human_takeover"] is True
                    assert _recv_until(customer_socket, "operator.takeover")["human_takeover"] is True
                    with SessionLocal() as db:
                        row = db.get(Conversation, conversation_id)
                        assert row.human_takeover is True
                        assert row.status == "human_takeover"

                    # Customer message during takeover produces no AI reply.
                    with SessionLocal() as db:
                        outbound_before = db.query(Message).filter(
                            Message.conversation_id == conversation_id,
                            Message.direction == "OUTBOUND",
                            Message.message_kind != "operator",
                        ).count()
                    customer_socket.send_json(
                        {"type": "message.send", "client_message_id": f"custmsg-{uuid4().hex}", "text": "Please reschedule delivery tomorrow"}
                    )
                    assert _recv_until(customer_socket, "message.ack")["accepted"] is True
                    _recv_until(customer_socket, "message.received")
                    with SessionLocal() as db:
                        outbound_after = db.query(Message).filter(
                            Message.conversation_id == conversation_id,
                            Message.direction == "OUTBOUND",
                            Message.message_kind != "operator",
                        ).count()
                    assert outbound_after == outbound_before

                    # Operator message during takeover is accepted and persisted.
                    operator_socket.send_json(
                        {"type": "message.send", "client_message_id": f"opmsg-{uuid4().hex}", "text": "I am here to help."}
                    )
                    assert _recv_until(operator_socket, "message.ack")["accepted"] is True
                    with SessionLocal() as db:
                        operator_messages = db.query(Message).filter(
                            Message.conversation_id == conversation_id,
                            Message.message_kind == "operator",
                        ).count()
                    assert operator_messages == 1

                    operator_socket.send_json({"type": "operator.handback"})
                    assert _recv_until(operator_socket, "operator.handback")["human_takeover"] is False
                    assert _recv_until(customer_socket, "operator.handback")["human_takeover"] is False
                    with SessionLocal() as db:
                        row = db.get(Conversation, conversation_id)
                        assert row.human_takeover is False

                    customer_socket.send_json(
                        {"type": "message.send", "client_message_id": f"custmsg-{uuid4().hex}", "text": "I need help"}
                    )
                    assert _recv_until(customer_socket, "message.ack")["accepted"] is True
                    _recv_until(customer_socket, "conversation.updated")
                    with SessionLocal() as db:
                        outbound_final = db.query(Message).filter(
                            Message.conversation_id == conversation_id,
                            Message.direction == "OUTBOUND",
                            Message.message_kind != "operator",
                        ).count()
                    assert outbound_final > outbound_after


# 13. Session expiration and logout
def test_session_expiration_and_logout(operator_account):
    username, password = operator_account
    with TestClient(app) as client:
        assert login_operator(client, username, password).status_code == 200
        assert client.get("/api/v1/operator/overview").status_code == 200

        # Logout requires the CSRF token; without it the request is rejected.
        no_csrf = client.post("/api/v1/auth/logout")
        assert no_csrf.status_code == 403

        old_token = client.cookies.get(SESSION_COOKIE)
        assert client.post("/api/v1/auth/logout", headers=csrf_headers(client)).status_code == 200
        assert client.get("/api/v1/auth/me").status_code == 401
        assert client.get("/api/v1/operator/overview").status_code == 401
        # Replaying the revoked cookie fails.
        replayed = TestClient(app)
        replayed.cookies.set(SESSION_COOKIE, old_token)
        assert replayed.get("/api/v1/operator/overview").status_code == 401

    # Expired sessions are rejected server-side.
    with TestClient(app) as client:
        assert login_operator(client, username, password).status_code == 200
        token = client.cookies.get(SESSION_COOKIE)
        with SessionLocal() as db:
            from app.core.auth import hash_token

            session = db.query(AuthSession).filter(AuthSession.token_hash == hash_token(token)).one()
            session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()
        assert client.get("/api/v1/auth/me").status_code == 401
        assert client.get("/api/v1/operator/overview").status_code == 401


def test_session_ttl_is_configurable(monkeypatch):
    monkeypatch.setenv("SESSION_TTL_SECONDS", "120")
    assert session_ttl_seconds() == 120
    monkeypatch.setenv("SESSION_TTL_SECONDS", "not-a-number")
    assert session_ttl_seconds() > 0


# 14. Evaluation endpoints retain exact contracts
def test_eval_endpoints_exact_contracts(monkeypatch):
    monkeypatch.setenv("EVAL_API_ENABLED", "true")
    awb = f"EVALAUTH{uuid4().hex[:10]}".upper()
    api_key = f"tms_eval_{uuid4().hex}"
    scope_prefix = f"EVAL-{__import__('hashlib').sha256(api_key.encode()).hexdigest()[:12].upper()}"
    try:
        with TestClient(app) as client:
            created = client.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": api_key})
            assert created.status_code == 200, created.text
            body = created.json()
            assert set(body.keys()) == {"conversation_id", "messages"}
            assert isinstance(body["conversation_id"], int)
            assert isinstance(body["messages"], list)
            assert all(set(item.keys()) == {"text"} for item in body["messages"])
            conversation_id = body["conversation_id"]

            reply = client.post(
                f"/api/eval/conversations/{conversation_id}/messages",
                json={"text": "I need help"},
                headers={"X-TMS-Api-Key": api_key},
            )
            assert reply.status_code == 200, reply.text
            reply_body = reply.json()
            assert set(reply_body.keys()) == {"messages"}
            assert isinstance(reply_body["messages"], list)
            assert all(set(item.keys()) == {"text"} for item in reply_body["messages"])

            # Isolation: another API key cannot use this conversation.
            other_key = f"tms_eval_{uuid4().hex}"
            denied = client.post(
                f"/api/eval/conversations/{conversation_id}/messages",
                json={"text": "I need help"},
                headers={"X-TMS-Api-Key": other_key},
            )
            assert denied.status_code == 403
            # The official harness sends only {"text"}; that keeps working for
            # evaluation conversations while non-eval conversations stay closed.
            no_key = client.post(
                f"/api/eval/conversations/{conversation_id}/messages",
                json={"text": "I need help"},
            )
            assert no_key.status_code == 200
            assert set(no_key.json().keys()) == {"messages"}

            # Same key + AWB is idempotent.
            again = client.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": api_key})
            assert again.status_code == 200
            assert again.json()["conversation_id"] == conversation_id
    finally:
        _cleanup_conversation_prefix(scope_prefix)


def test_eval_endpoints_disabled_by_flag(monkeypatch):
    monkeypatch.delenv("EVAL_API_ENABLED", raising=False)
    monkeypatch.delenv("EVAL_ENDPOINTS_ENABLED", raising=False)
    with TestClient(app) as client:
        assert client.post("/api/eval/conversations", json={"awb": "AWB1", "tms_api_key": "key"}).status_code == 404
        assert (
            client.post("/api/eval/conversations/1/messages", json={"text": "hello"}).status_code == 404
        )


# 15. Existing REST compatibility endpoints
def test_existing_rest_compatibility_endpoints(conversation_factory):
    created = conversation_factory()
    assert created["created"] is True
    assert created["conversation_id"]
    with TestClient(app) as client:
        demo = client.post("/api/v1/demo/conversations")
        assert demo.status_code == 201
        demo_body = demo.json()
        assert {"conversation_id", "brand", "status", "resolution_status"}.issubset(demo_body.keys())
        assert demo_body["customer_access_token"]

        assert login_customer(client, created["conversation_id"]).status_code == 200
        first = client.post(
            f"/api/v1/conversations/{created['conversation_id']}/messages",
            json={"channel_message_id": f"compat-{uuid4().hex}", "text": "I need help", "channel": "webchat"},
            headers=csrf_headers(client),
        )
        assert first.status_code == 201, first.text
        assert first.json()["processing_status"] == "processed"
