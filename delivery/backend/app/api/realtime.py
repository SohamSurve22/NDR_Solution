"""Native WebSocket transport for customer/operator conversation updates."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.agent.exceptions import AgentStateError
from app.agent.state import TakeoverReason, hand_back, take_over
from app.api.schemas import InboundMessageCreate
from app.core.auth import (
    CUSTOMER_SESSION_COOKIE,
    ROLE_CUSTOMER,
    ROLE_OPERATOR,
    SESSION_COOKIE,
    Principal,
    resolve_principal,
)
from app.core.database import SessionLocal
from app.core.security import decrypt_text, encrypt_text
from app.core.tms import create_tms_adapter
from app.models import AuditLog, Conversation, Message
from app.services.customer_messaging import ConversationNotFoundError, MessageConflictError, process_inbound_message
from app.services.resolution_engine import execute_resolution_action


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["realtime"])


class ConversationSocketManager:
    def __init__(self) -> None:
        self.connections: dict[int, set[WebSocket]] = defaultdict(set)

    async def connect(self, conversation_id: int, websocket: WebSocket) -> None:
        await websocket.accept()
        self.connections[conversation_id].add(websocket)

    def disconnect(self, conversation_id: int, websocket: WebSocket) -> None:
        peers = self.connections.get(conversation_id)
        if not peers:
            return
        peers.discard(websocket)
        if not peers:
            self.connections.pop(conversation_id, None)

    async def send(self, websocket: WebSocket, event: dict[str, Any]) -> None:
        try:
            await websocket.send_json(event)
        except Exception:
            # Disconnect cleanup is handled by the owning websocket loop.
            return

    async def broadcast(self, conversation_id: int, event: dict[str, Any]) -> None:
        peers = tuple(self.connections.get(conversation_id, ()))
        results = await asyncio.gather(*(self.send(peer, event) for peer in peers), return_exceptions=True)
        for peer, result in zip(peers, results):
            if isinstance(result, Exception):
                self.disconnect(conversation_id, peer)


manager = ConversationSocketManager()


class OperatorDashboardSocketManager:
    def __init__(self) -> None:
        self.connections: set[WebSocket] = set()
        self.loop: asyncio.AbstractEventLoop | None = None

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self.loop = asyncio.get_running_loop()
        self.connections.add(websocket)

    def disconnect(self, websocket: WebSocket) -> None:
        self.connections.discard(websocket)

    async def broadcast(self, event: dict[str, Any]) -> None:
        peers = tuple(self.connections)
        if not peers:
            return
        results = await asyncio.gather(*(manager.send(peer, event) for peer in peers), return_exceptions=True)
        for peer, result in zip(peers, results):
            if isinstance(result, Exception):
                self.disconnect(peer)


operator_manager = OperatorDashboardSocketManager()


def notify_operator_dashboard(event_type: str, conversation_id: int | None = None) -> None:
    """Thread-safe best-effort push to connected operator dashboard clients."""
    if not operator_manager.connections or operator_manager.loop is None:
        return
    payload = {
        "version": "1",
        "type": event_type,
        "conversation_id": conversation_id,
        "timestamp": _now(),
    }
    try:
        asyncio.run_coroutine_threadsafe(operator_manager.broadcast(payload), operator_manager.loop)
    except RuntimeError:
        pass


def _authenticate_operator_socket(raw_token: str | None) -> Principal | None:
    if not raw_token:
        logger.warning("Operator WebSocket rejected: missing_cookie")
        return None
    with SessionLocal() as db:
        principal = resolve_principal(db, raw_token)
        if principal is None:
            logger.warning("Operator WebSocket rejected: invalid_or_expired_session")
            return None
        if principal.role != ROLE_OPERATOR:
            logger.warning("Operator WebSocket rejected: wrong_role (%s)", principal.role)
            return None
        return principal


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _event(event_type: str, conversation_id: int, **payload: Any) -> dict[str, Any]:
    return {"version": "1", "type": event_type, "conversation_id": conversation_id, "timestamp": _now(), **payload}


def _authenticate_socket(raw_token: str | None, conversation_id: int) -> Principal | None:
    """Resolve the WebSocket identity and role only from the server-side session."""
    if not raw_token:
        return None
    with SessionLocal() as db:
        principal = resolve_principal(db, raw_token)
        if principal is None:
            logger.warning("WS auth detail (conv=%s): invalid_or_expired_token", conversation_id)
            return None
        if db.query(Conversation.id).filter(Conversation.id == conversation_id).first() is None:
            logger.warning("WS auth detail (conv=%s): conversation_not_found", conversation_id)
            return None
        if principal.role == ROLE_CUSTOMER and principal.conversation_id != conversation_id:
            logger.warning(
                "WS auth detail (conv=%s): customer_session_scoped_to_conv_%s",
                conversation_id,
                principal.conversation_id,
            )
            return None
        if principal.role not in {ROLE_CUSTOMER, ROLE_OPERATOR}:
            logger.warning("WS auth detail (conv=%s): unsupported_role_%s", conversation_id, principal.role)
            return None
        return principal


def _revalidate_socket(raw_token: str | None, conversation_id: int, role: str) -> Principal | None:
    principal = _authenticate_socket(raw_token, conversation_id)
    if principal is None or principal.role != role:
        return None
    return principal


def _mark_pending_delivered(conversation_id: int) -> None:
    updated = False
    with SessionLocal() as db:
        now = datetime.now(timezone.utc)
        rows = (
            db.query(Message)
            .filter(
                Message.conversation_id == conversation_id,
                Message.direction == "OUTBOUND",
                Message.delivery_status == "PENDING",
            )
            .all()
        )
        for message in rows:
            message.delivery_status = "DELIVERED"
            message.delivered_at = now
            updated = True
        if updated:
            db.commit()
    if updated:
        notify_operator_dashboard("dashboard.updated", conversation_id)


def _history(conversation_id: int) -> list[dict[str, Any]]:
    with SessionLocal() as db:
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            return []
        rows = sorted(conversation.messages, key=lambda message: (message.created_at or datetime.min.replace(tzinfo=timezone.utc), message.id))
        return [
            {
                "message_id": message.id,
                "client_message_id": message.channel_message_id,
                "direction": message.direction.lower(),
                "message_kind": message.message_kind,
                "delivery_status": message.delivery_status,
                "text": decrypt_text(message.encrypted_body),
                "created_at": message.created_at.isoformat() if message.created_at else _now(),
            }
            for message in rows
        ]


def _message_event(message: Message, text: str) -> dict[str, Any]:
    return {
        "message_id": message.id,
        "client_message_id": message.channel_message_id,
        "direction": message.direction.lower(),
        "message_kind": message.message_kind,
        "delivery_status": message.delivery_status,
        "text": text,
        "created_at": message.created_at.isoformat() if message.created_at else _now(),
    }


def _mark_outbound_delivered(message_id: int) -> None:
    with SessionLocal() as db:
        message = db.get(Message, message_id)
        if message is not None and message.direction == "OUTBOUND" and message.delivery_status == "PENDING":
            message.delivery_status = "DELIVERED"
            message.delivered_at = datetime.now(timezone.utc)
            db.commit()


def _process_customer(conversation_id: int, client_message_id: str, text: str, action: str | None = None) -> list[dict[str, Any]]:
    with SessionLocal() as db:
        payload = (
            InboundMessageCreate(action=action, context_id=client_message_id, channel="webchat")
            if action
            else InboundMessageCreate(channel_message_id=client_message_id, text=text, channel="webchat")
        )
        result = process_inbound_message(db, conversation_id, payload)
        db.commit()
        persisted = _message_event(result.message, text or f"[{action}]")
        events: list[dict[str, Any]] = [
            _event("message.created", conversation_id, message=persisted),
            _event("message.received", conversation_id, message=persisted),
        ]
        if not result.created:
            return events
        if result.resolution_action is not None:
            adapter = create_tms_adapter()
            try:
                execute_resolution_action(result.resolution_action.id, adapter)
            finally:
                if hasattr(adapter, "close"):
                    adapter.close()
            db.expire_all()
        if result.decision is not None and result.decision.decision_type.value == "opt_out":
            conversation = db.get(Conversation, conversation_id)
            if conversation is not None and conversation.shipment is not None:
                adapter = create_tms_adapter()
                try:
                    tms_result = adapter.opt_out(
                        awb=conversation.shipment.awb,
                        idempotency_key=f"opt-out-{conversation_id}",
                    )
                    db.add(
                        AuditLog(
                            actor="TMS",
                            action="tms_opt_out_writeback",
                            entity_type="CONVERSATION",
                            entity_id=str(conversation_id),
                            details={
                                "outcome": tms_result.outcome.value,
                                "http_status": tms_result.http_status,
                                "error_code": tms_result.error_code,
                                "trace_id": tms_result.trace_id or None,
                            },
                        )
                    )
                    db.commit()
                except Exception:
                    db.rollback()
                finally:
                    if hasattr(adapter, "close"):
                        adapter.close()
        outbound = (
            db.query(Message)
            .filter(Message.conversation_id == conversation_id, Message.direction == "OUTBOUND")
            .order_by(Message.id.desc())
            .first()
        )
        if outbound is not None:
            if outbound.delivery_status == "PENDING":
                outbound.delivery_status = "DELIVERED"
                outbound.delivered_at = datetime.now(timezone.utc)
                db.commit()
            events.append(_event("message.created", conversation_id, message=_message_event(outbound, decrypt_text(outbound.encrypted_body))))
        conversation = db.get(Conversation, conversation_id)
        if conversation is not None:
            events.append(_event("conversation.updated", conversation_id, status=conversation.status, resolution_status=conversation.resolution_status, human_takeover=bool(conversation.human_takeover)))
        return events


def _process_operator_message(conversation_id: int, operator: str, client_message_id: str, text: str) -> list[dict[str, Any]]:
    with SessionLocal() as db:
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            raise ConversationNotFoundError("conversation not found")
        if not conversation.human_takeover or conversation.status != "human_takeover":
            raise MessageConflictError("conversation must be under human takeover")
        existing = db.query(Message).filter(Message.channel_message_id == client_message_id).one_or_none()
        if existing is not None:
            return []
        message = Message(
            conversation_id=conversation_id,
            direction="OUTBOUND",
            encrypted_body=encrypt_text(text),
            channel_message_id=client_message_id,
            delivery_status="PENDING",
            message_kind="operator",
        )
        db.add(message)
        db.add(AuditLog(actor=f"operator:{operator}", action="operator_message_queued", entity_type="CONVERSATION", entity_id=str(conversation_id), details={"message_kind": "operator"}))
        db.flush()
        db.commit()
        persisted = _message_event(message, text)
        return [
            _event("message.created", conversation_id, message=persisted),
            _event("message.received", conversation_id, message=persisted),
        ]


def _change_takeover(conversation_id: int, operator: str, action: str) -> dict[str, Any]:
    with SessionLocal() as db:
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            raise ConversationNotFoundError("conversation not found")
        if action == "operator.takeover":
            state = take_over(db, conversation_id, TakeoverReason.OPERATOR_REQUESTED, operator_id=operator)
            db.add(AuditLog(actor=f"operator:{operator}", action="conversation_takeover", entity_type="CONVERSATION", entity_id=str(conversation_id), details={"reason": TakeoverReason.OPERATOR_REQUESTED.value}))
            db.commit()
            return _event(action, conversation_id, status=state.conversation_status.value, human_takeover=True)
        state = hand_back(db, conversation_id, operator_id=operator)
        db.add(AuditLog(actor=f"operator:{operator}", action="conversation_handback", entity_type="CONVERSATION", entity_id=str(conversation_id), details={}))
        db.commit()
        return _event(action, conversation_id, status=state.conversation_status.value, human_takeover=False)


async def _error(websocket: WebSocket, conversation_id: int, code: str, message: str) -> None:
    await manager.send(websocket, _event("connection.error", conversation_id, code=code, message=message))


def _resolve_socket_token(websocket: WebSocket, conversation_id: int) -> str | None:
    """Select the appropriate session cookie without trusting any role query parameter."""
    client_hint = websocket.query_params.get("client")
    op_token = websocket.cookies.get(SESSION_COOKIE)
    cust_token = websocket.cookies.get(CUSTOMER_SESSION_COOKIE)
    if client_hint == "operator":
        return op_token
    if client_hint == "customer":
        return cust_token or op_token
    if cust_token and _authenticate_socket(cust_token, conversation_id) is not None:
        return cust_token
    return op_token


@router.websocket("/ws/conversations/{conversation_id}")
async def conversation_socket(websocket: WebSocket, conversation_id: int) -> None:
    # The role query parameter is ignored. Identity and role come from the
    # authenticated HttpOnly session cookie validated on the server.
    raw_token = await asyncio.to_thread(_resolve_socket_token, websocket, conversation_id)
    principal = await asyncio.to_thread(_authenticate_socket, raw_token, conversation_id)
    if principal is None:
        logger.warning(
            "Conversation WebSocket rejected for conversation %s: %s (origin=%s)",
            conversation_id,
            "missing_cookie" if not raw_token else "invalid_session_or_forbidden",
            websocket.headers.get("origin", "none"),
        )
        await websocket.close(code=1008)
        return
    role = "operator" if principal.role == ROLE_OPERATOR else "customer"
    operator = principal.username if role == "operator" else None
    await manager.connect(conversation_id, websocket)
    joined = False
    try:
        while True:
            try:
                raw = await websocket.receive_text()
                event = json.loads(raw)
            except WebSocketDisconnect:
                raise
            except (json.JSONDecodeError, TypeError):
                await _error(websocket, conversation_id, "malformed_event", "Event must be valid JSON")
                continue
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                await _error(websocket, conversation_id, "invalid_event", "Event type is required")
                continue
            event_type = event["type"]
            if event_type == "conversation.join":
                joined = True
                if role == "customer":
                    await asyncio.to_thread(_mark_pending_delivered, conversation_id)
                history = await asyncio.to_thread(_history, conversation_id)
                await manager.send(websocket, _event("conversation.join", conversation_id, role=role, history=history))
                continue
            if not joined:
                await _error(websocket, conversation_id, "not_joined", "Join the conversation before sending events")
                continue
            if event_type in {"customer.typing", "operator.typing"}:
                if (role == "customer" and event_type != "customer.typing") or (role == "operator" and event_type != "operator.typing"):
                    await _error(websocket, conversation_id, "forbidden_event", "Typing event does not match connection role")
                else:
                    await manager.broadcast(conversation_id, _event(event_type, conversation_id, active=bool(event.get("active"))))
                continue
            if event_type == "message.send":
                current = await asyncio.to_thread(_revalidate_socket, raw_token, conversation_id, principal.role)
                if current is None:
                    await _error(websocket, conversation_id, "session_invalid", "Session is no longer valid")
                    await websocket.close(code=1008)
                    return
                if role == "operator":
                    operator = current.username
                text = event.get("text")
                client_message_id = event.get("client_message_id")
                action = event.get("action")
                valid_action = action in {"REQUEST_HUMAN", "OPT_OUT"}
                if (not valid_action and (not isinstance(text, str) or not text.strip() or len(text) > 4000)) or not isinstance(client_message_id, str) or not client_message_id.strip() or len(client_message_id) > 150:
                    await _error(websocket, conversation_id, "invalid_message", "Message text and client_message_id are required")
                    continue
                try:
                    if role == "customer":
                        await manager.broadcast(conversation_id, _event("agent.typing", conversation_id, active=True))
                        try:
                            events = await asyncio.to_thread(
                                _process_customer,
                                conversation_id,
                                client_message_id,
                                text.strip() if isinstance(text, str) else "",
                                action if valid_action else None,
                            )
                        finally:
                            await manager.broadcast(conversation_id, _event("agent.typing", conversation_id, active=False))
                    else:
                        if action:
                            await _error(websocket, conversation_id, "invalid_message", "Operator messages cannot contain customer actions")
                            continue
                        events = await asyncio.to_thread(_process_operator_message, conversation_id, operator or "operator", client_message_id, text.strip())
                    await manager.send(websocket, _event("message.ack", conversation_id, client_message_id=client_message_id, accepted=True))
                    for item in events:
                        if role == "operator" and item.get("type") == "message.created" and isinstance(item.get("message"), dict):
                            msg_id = item["message"].get("message_id")
                            if isinstance(msg_id, int) and len(manager.connections.get(conversation_id, ())) > 0:
                                await asyncio.to_thread(_mark_outbound_delivered, msg_id)
                                item["message"]["delivery_status"] = "DELIVERED"
                        await manager.broadcast(conversation_id, item)
                    await operator_manager.broadcast({"version": "1", "type": "dashboard.updated", "conversation_id": conversation_id, "timestamp": _now()})
                except (ConversationNotFoundError, MessageConflictError, ValueError) as exc:
                    await _error(websocket, conversation_id, "message_rejected", str(exc))
                except (IntegrityError, SQLAlchemyError):
                    await _error(websocket, conversation_id, "persistence_failed", "Message could not be persisted")
                continue
            if event_type in {"operator.takeover", "operator.handback"}:
                if role != "operator" or operator is None:
                    await _error(websocket, conversation_id, "forbidden_event", "Operator authorization is required")
                    continue
                current = await asyncio.to_thread(_revalidate_socket, raw_token, conversation_id, ROLE_OPERATOR)
                if current is None or not current.username:
                    await _error(websocket, conversation_id, "forbidden_event", "Operator authorization is required")
                    await websocket.close(code=1008)
                    return
                operator = current.username
                try:
                    changed = await asyncio.to_thread(_change_takeover, conversation_id, operator, event_type)
                    await manager.broadcast(conversation_id, changed)
                    await manager.broadcast(conversation_id, _event("conversation.updated", conversation_id, status=changed["status"], human_takeover=changed["human_takeover"]))
                    await operator_manager.broadcast({"version": "1", "type": "dashboard.updated", "conversation_id": conversation_id, "timestamp": _now()})
                except (AgentStateError, ConversationNotFoundError, ValueError) as exc:
                    await _error(websocket, conversation_id, "state_change_rejected", str(exc))
                except SQLAlchemyError:
                    await _error(websocket, conversation_id, "persistence_failed", "Conversation state could not be persisted")
                continue
            await _error(websocket, conversation_id, "unsupported_event", "Unsupported event type")
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(conversation_id, websocket)


@router.websocket("/ws/operator")
async def operator_dashboard_socket(websocket: WebSocket) -> None:
    raw_token = websocket.cookies.get(SESSION_COOKIE)
    principal = await asyncio.to_thread(_authenticate_operator_socket, raw_token)
    if principal is None:
        await websocket.close(code=1008)
        return
    await operator_manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        operator_manager.disconnect(websocket)

