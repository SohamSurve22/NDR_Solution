"""WebSocket event-contract tests without a database (authenticated as test principals)."""

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from app.api import realtime
from app.core.auth import ROLE_CUSTOMER, ROLE_OPERATOR, Principal
from app.main import app


CUSTOMER = Principal(role=ROLE_CUSTOMER, session_id=1, conversation_id=41)
OPERATOR = Principal(role=ROLE_OPERATOR, session_id=2, operator_id=1, username="operator")


@pytest.fixture
def stub_socket_auth(monkeypatch):
    """Authenticate sockets only when the test sets a session cookie."""
    def fake_auth(raw_token, conversation_id):
        if raw_token == "customer-token" and conversation_id == 41:
            return CUSTOMER
        if raw_token == "operator-token":
            return OPERATOR
        return None

    def fake_revalidate(raw_token, conversation_id, role):
        principal = fake_auth(raw_token, conversation_id)
        return principal if principal is not None and principal.role == role else None

    monkeypatch.setattr(realtime, "_authenticate_socket", fake_auth)
    monkeypatch.setattr(realtime, "_revalidate_socket", fake_revalidate)
    monkeypatch.setattr(realtime, "_history", lambda conversation_id: [])


def test_customer_join_message_ack_and_persistence_event(monkeypatch, stub_socket_auth):
    monkeypatch.setattr(
        realtime,
        "_process_customer",
        lambda conversation_id, client_message_id, text, action=None: [
            realtime._event(
                event_type,
                conversation_id,
                message={"message_id": 7, "client_message_id": client_message_id, "direction": "inbound", "text": text, "created_at": realtime._now()},
            )
            for event_type in ("message.created", "message.received")
        ],
    )
    with TestClient(app) as client:
        client.cookies.set("dellivery_session", "customer-token")
        with client.websocket_connect("/api/v1/ws/conversations/41") as socket:
            socket.send_json({"type": "conversation.join", "conversation_id": 41})
            joined = socket.receive_json()
            assert joined["type"] == "conversation.join"
            assert joined["role"] == "customer"
            socket.send_json({"type": "message.send", "client_message_id": "client-1", "text": "help"})
            assert socket.receive_json()["type"] == "agent.typing"
            assert socket.receive_json()["type"] == "agent.typing"
            assert socket.receive_json()["type"] == "message.ack"
            assert socket.receive_json()["type"] == "message.created"
            assert socket.receive_json()["type"] == "message.received"


def test_malformed_event_returns_structured_error(stub_socket_auth):
    with TestClient(app) as client:
        client.cookies.set("dellivery_session", "customer-token")
        with client.websocket_connect("/api/v1/ws/conversations/41") as socket:
            socket.send_text("not-json")
            error = socket.receive_json()
            assert error["type"] == "connection.error"
            assert error["code"] == "malformed_event"


def test_unauthenticated_socket_is_rejected(stub_socket_auth):
    with TestClient(app) as client:
        with pytest.raises(Exception):
            with client.websocket_connect("/api/v1/ws/conversations/41?role=operator"):
                pass


def test_role_query_parameter_is_ignored(stub_socket_auth):
    with TestClient(app) as client:
        client.cookies.set("dellivery_session", "customer-token")
        with client.websocket_connect("/api/v1/ws/conversations/41?role=operator") as socket:
            socket.send_json({"type": "conversation.join", "conversation_id": 41})
            assert socket.receive_json()["role"] == "customer"
            socket.send_json({"type": "operator.takeover"})
            error = socket.receive_json()
            assert error["type"] == "connection.error"
            assert error["code"] == "forbidden_event"


def test_operator_takeover_is_broadcast(stub_socket_auth, monkeypatch):
    monkeypatch.setattr(
        realtime,
        "_change_takeover",
        lambda conversation_id, operator, action: realtime._event(action, conversation_id, status="human_takeover", human_takeover=True),
    )
    with TestClient(app) as client:
        client.cookies.set("dellivery_session", "operator-token")
        with client.websocket_connect("/api/v1/ws/conversations/41") as socket:
            socket.send_json({"type": "conversation.join", "conversation_id": 41})
            assert socket.receive_json()["role"] == "operator"
            socket.send_json({"type": "operator.takeover"})
            assert socket.receive_json()["type"] == "operator.takeover"


def test_stale_operator_session_cannot_trigger_takeover(stub_socket_auth, monkeypatch):
    monkeypatch.setattr(realtime, "_revalidate_socket", lambda raw_token, conversation_id, role: None)
    with TestClient(app) as client:
        client.cookies.set("dellivery_session", "operator-token")
        with client.websocket_connect("/api/v1/ws/conversations/41") as socket:
            socket.send_json({"type": "conversation.join", "conversation_id": 41})
            socket.receive_json()
            socket.send_json({"type": "operator.takeover"})
            error = socket.receive_json()
            assert error["type"] == "connection.error"
            assert error["code"] == "forbidden_event"
