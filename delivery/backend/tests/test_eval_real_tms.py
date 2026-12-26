"""Tests for evaluator endpoint real-TMS integration (mocked HTTP only, zero live writes)."""

from __future__ import annotations

import os
from datetime import datetime, timezone

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())
os.environ.setdefault("HMAC_KEY", "test-hmac-key-for-eval-tests")

from app.api import eval as eval_api
from app.core.database import Base, get_db
from app.main import app
from app.models import EvalConversation, Message, ResolutionAction
from app.services.tms_http import RealTMSAdapter


@pytest.fixture
def eval_client(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    def override_get_db():
        with TestingSession() as db:
            yield db

    monkeypatch.setenv("EVAL_API_ENABLED", "true")
    monkeypatch.setenv("EVAL_TMS_ADAPTER", "real")
    monkeypatch.setenv("TMS_BEARER_TOKEN", "GLOBAL-ENV-TOKEN-MUST-NOT-BE-USED")
    app.dependency_overrides[get_db] = override_get_db
    with eval_api._EPHEMERAL_KEYS_LOCK:
        eval_api._EPHEMERAL_KEYS.clear()

    try:
        with TestClient(app) as client:
            yield client, TestingSession
    finally:
        app.dependency_overrides.clear()
        with eval_api._EPHEMERAL_KEYS_LOCK:
            eval_api._EPHEMERAL_KEYS.clear()


def _ndr_page(awb: str = "DLV900001"):
    return {
        "data": [{
            "ndr_id": f"NDR-{awb}",
            "awb": awb,
            "brand": "Wakefit",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "courier_remark": "Not reachable",
            "attempt_no": 1,
            "attempted_at": "2026-12-26T10:00:00Z",
            "payment_mode": "COD",
            "cod_amount": 399,
            "customer": {"name": "Test Customer", "phone": "9876543210", "preferred_language": "en"},
            "address": {"line1": "12 MG Road", "city": "Pune", "pincode": "411001"},
            "items": [{"sku": "SKU-1", "name": "Pillow", "qty": 1}],
        }],
        "page": 1,
        "per_page": 1,
        "total": 1,
        "next_page": None,
    }


def test_eval_uses_evaluator_key_not_global_token_and_never_persists_key(eval_client, monkeypatch):
    client, Session = eval_client
    seen_auth: list[str] = []
    seen_paths: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization", ""))
        seen_paths.append((request.method, request.url.path))
        if request.url.path == "/v1/ndr":
            return httpx.Response(200, json=_ndr_page("DLV900001"))
        return httpx.Response(200, json={"status": "confirmed", "reference": "TMS-OK"})

    def factory(api_key: str):
        return RealTMSAdapter(
            base_url="https://tms.test",
            bearer_token=api_key,
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )

    monkeypatch.setattr(eval_api, "_build_eval_adapter", factory)
    eval_key = "EVALUATOR-SECRET-KEY-123"
    resp = client.post("/api/eval/conversations", json={"awb": "DLV900001", "tms_api_key": eval_key})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body.keys()) == {"conversation_id", "messages"}
    assert seen_auth == [f"Bearer {eval_key}"]
    assert "GLOBAL-ENV-TOKEN-MUST-NOT-BE-USED" not in seen_auth[0]
    assert seen_paths == [("GET", "/v1/ndr")]

    with Session() as db:
        row = db.query(EvalConversation).one()
        assert eval_key not in row.api_key_hash
        assert row.conversation_id == body["conversation_id"]


def test_eval_handles_invalid_key_and_missing_awb_safely(eval_client, monkeypatch):
    client, _ = eval_client

    def unauthorized_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"code": "UNAUTHORIZED"}})

    def empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [], "page": 1, "per_page": 1, "total": 0, "next_page": None})

    monkeypatch.setattr(
        eval_api,
        "_build_eval_adapter",
        lambda key: RealTMSAdapter(
            base_url="https://tms.test",
            bearer_token=key,
            client=httpx.Client(transport=httpx.MockTransport(unauthorized_handler)),
        ),
    )
    assert client.post("/api/eval/conversations", json={"awb": "DLV1", "tms_api_key": "bad"}).status_code == 401

    monkeypatch.setattr(
        eval_api,
        "_build_eval_adapter",
        lambda key: RealTMSAdapter(
            base_url="https://tms.test",
            bearer_token=key,
            client=httpx.Client(transport=httpx.MockTransport(empty_handler)),
        ),
    )
    assert client.post("/api/eval/conversations", json={"awb": "MISSING", "tms_api_key": "ok"}).status_code == 404
