"""Automated tests for TMS NDR polling, checkpointing, idempotency, and rescue workflow."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())
os.environ.setdefault("HMAC_KEY", "test-hmac-key-for-polling-tests")

from app.agent.state import ConversationStatus, TakeoverReason, record_customer_optout, take_over
from app.core.database import Base
from app.core.security import decrypt_text, phone_hmac
from app.core.tms import TmsPollingConfig, get_tms_polling_config
from app.models import AuditLog, Conversation, Message, NdrEvent, Shipment, TmsPollState
from app.services.ndr_poller import (
    POLL_STATE_NAME,
    NdrPollingService,
    build_initial_ndr_message,
)
from app.services.resolution_engine import sanitize_tms_response_summary
from app.services.tms_http import TmsReadError


def _make_session_factory():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autocommit=False, autoflush=False)


def _ndr_record(
    ndr_id: str = "NDR-1",
    awb: str = "DLV100001",
    reason_code: str = "CUSTOMER_NOT_REACHABLE",
    attempt_no: int = 1,
    phone: str = "9876543210",
    language: str | None = "en",
    payment_mode: str = "COD",
    cod_amount: float | None = 399.0,
) -> dict[str, Any]:
    return {
        "ndr_id": ndr_id,
        "awb": awb,
        "brand": "Wakefit",
        "reason_code": reason_code,
        "courier_remark": "Not reachable",
        "attempt_no": attempt_no,
        "attempted_at": "2026-12-26T10:00:00Z",
        "payment_mode": payment_mode,
        "cod_amount": cod_amount,
        "customer": {"name": "Test Customer", "phone": phone, "preferred_language": language},
        "address": {"line1": "12 MG Road", "city": "Pune", "pincode": "411001"},
        "items": [{"sku": "SKU-1", "name": "Pillow", "qty": 1}],
    }


class _FakeNdrAdapter:
    def __init__(self, responses: list[Any]):
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def get_ndr(self, *, params=None):
        self.calls.append(dict(params or {}))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.closed = True


def _config(**overrides) -> TmsPollingConfig:
    defaults = dict(
        enabled=True,
        interval_seconds=60,
        page_size=50,
        max_pages_per_run=10,
        status_filter="open",
        min_request_interval_seconds=0.0,
        max_retries=2,
        backoff_base_seconds=0.1,
        backoff_max_seconds=1.0,
        stale_lock_seconds=300,
    )
    defaults.update(overrides)
    return TmsPollingConfig(**defaults)


def test_polling_config_defaults_are_safe(monkeypatch):
    for key in (
        "TMS_POLLING_ENABLED",
        "TMS_POLL_INTERVAL_SECONDS",
        "TMS_POLL_PAGE_SIZE",
        "TMS_POLL_MAX_PAGES_PER_RUN",
        "TMS_POLL_STATUS",
    ):
        monkeypatch.delenv(key, raising=False)
    cfg = get_tms_polling_config()
    assert cfg.enabled is False
    assert cfg.interval_seconds == 60
    assert cfg.page_size == 50
    assert cfg.status_filter == "open"

    monkeypatch.setenv("TMS_POLL_PAGE_SIZE", "999")
    assert get_tms_polling_config().page_size == 50


def test_multi_page_polling_ingests_and_initiates_conversations():
    sf = _make_session_factory()
    adapter = _FakeNdrAdapter([
        {"data": [_ndr_record("NDR-1", "DLV100001")], "page": 1, "per_page": 1, "total": 2, "next_page": 2},
        {"data": [_ndr_record("NDR-2", "DLV100002", reason_code="ADDRESS_INCOMPLETE", language="hinglish")], "page": 2, "per_page": 1, "total": 2, "next_page": None},
    ])
    service = NdrPollingService(
        session_factory=sf,
        config=_config(page_size=1),
        adapter_factory=lambda: adapter,
        sleep_fn=lambda _: None,
    )

    summary = service.poll_once()
    assert summary.pages_fetched == 2
    assert summary.events_ingested == 2
    assert summary.conversations_initiated == 2
    assert summary.last_page == 1
    assert adapter.closed is True

    with sf() as db:
        assert db.query(NdrEvent).count() == 2
        assert db.query(Shipment).count() == 2
        assert db.query(Conversation).count() == 2
        messages = db.query(Message).order_by(Message.id.asc()).all()
        assert len(messages) == 2
        assert all(m.message_kind == "initial_ndr" and m.delivery_status == "PENDING" for m in messages)
        assert "address" in decrypt_text(messages[1].encrypted_body).lower()
        state = db.query(TmsPollState).filter_by(name=POLL_STATE_NAME).one()
        assert state.is_running is False
        assert state.last_page == 1
        assert state.events_ingested_total == 2


def test_empty_page_completes_cleanly():
    sf = _make_session_factory()
    adapter = _FakeNdrAdapter([
        {"data": [], "page": 1, "per_page": 50, "total": 0, "next_page": None},
    ])
    service = NdrPollingService(session_factory=sf, config=_config(), adapter_factory=lambda: adapter, sleep_fn=lambda _: None)
    summary = service.poll_once()
    assert summary.pages_fetched == 1
    assert summary.events_ingested == 0
    assert summary.error_code is None


def test_retries_on_429_5xx_and_timeout_with_backoff():
    sf = _make_session_factory()
    sleeps: list[float] = []
    adapter = _FakeNdrAdapter([
        TmsReadError("rate limited", status_code=429, error_code="http_429", retry_after_seconds=0.5),
        TmsReadError("server error", status_code=503, error_code="http_503"),
        {"data": [_ndr_record("NDR-RETRY", "DLV100099")], "page": 1, "per_page": 50, "total": 1, "next_page": None},
    ])
    service = NdrPollingService(
        session_factory=sf,
        config=_config(max_retries=2),
        adapter_factory=lambda: adapter,
        sleep_fn=sleeps.append,
        jitter_fn=lambda _a, _b: 0.0,
    )
    summary = service.poll_once()
    assert summary.events_ingested == 1
    assert len(sleeps) == 2
    assert sleeps[0] == 0.5


def test_malformed_response_persists_error_and_releases_lock():
    sf = _make_session_factory()
    adapter = _FakeNdrAdapter([TmsReadError("bad schema", error_code="invalid_schema")])
    service = NdrPollingService(session_factory=sf, config=_config(), adapter_factory=lambda: adapter, sleep_fn=lambda _: None)
    summary = service.poll_once()
    assert summary.error_code == "invalid_schema"
    with sf() as db:
        state = db.query(TmsPollState).filter_by(name=POLL_STATE_NAME).one()
        assert state.is_running is False
        assert state.last_error_code == "invalid_schema"


def test_overlap_prevention_via_db_lock():
    sf = _make_session_factory()
    with sf() as db:
        db.add(TmsPollState(name=POLL_STATE_NAME, is_running=True, last_poll_started_at=datetime.now(timezone.utc)))
        db.commit()

    called = False

    def factory():
        nonlocal called
        called = True
        return _FakeNdrAdapter([])

    service = NdrPollingService(session_factory=sf, config=_config(), adapter_factory=factory)
    summary = service.poll_once()
    assert summary.skipped is True
    assert called is False


def test_stale_lock_is_recovered_and_restarts_sweep_from_page_one():
    sf = _make_session_factory()
    with sf() as db:
        db.add(
            TmsPollState(
                name=POLL_STATE_NAME,
                last_page=2,
                is_running=True,
                last_poll_started_at=datetime.now(timezone.utc) - timedelta(minutes=10),
            )
        )
        db.commit()

    adapter = _FakeNdrAdapter([
        {"data": [_ndr_record("NDR-NEW-P1", "DLV100055")], "page": 1, "per_page": 50, "total": 1, "next_page": None},
    ])
    service = NdrPollingService(session_factory=sf, config=_config(), adapter_factory=lambda: adapter, sleep_fn=lambda _: None)
    summary = service.poll_once()
    assert summary.events_ingested == 1
    assert adapter.calls[0]["page"] == 1
    assert summary.last_page == 1


def test_duplicate_ndr_and_second_ndr_for_same_shipment_create_one_conversation_and_one_init_message():
    sf = _make_session_factory()
    adapter = _FakeNdrAdapter([
        {"data": [_ndr_record("NDR-A", "DLV100001", attempt_no=1)], "page": 1, "per_page": 50, "total": 1, "next_page": None},
        {"data": [_ndr_record("NDR-A", "DLV100001", attempt_no=1)], "page": 1, "per_page": 50, "total": 1, "next_page": None},
        {"data": [_ndr_record("NDR-B", "DLV100001", attempt_no=2)], "page": 1, "per_page": 50, "total": 1, "next_page": None},
    ])
    service = NdrPollingService(session_factory=sf, config=_config(), adapter_factory=lambda: adapter, sleep_fn=lambda _: None)
    s1 = service.poll_once()
    s2 = service.poll_once()
    s3 = service.poll_once()

    assert (s1.events_ingested, s1.conversations_initiated) == (1, 1)
    assert (s2.events_ingested, s2.duplicates_skipped, s2.conversations_initiated) == (0, 1, 0)
    assert (s3.events_ingested, s3.conversations_initiated) == (1, 0)

    with sf() as db:
        assert db.query(NdrEvent).count() == 2
        assert db.query(Conversation).count() == 1
        assert db.query(Message).filter_by(message_kind="initial_ndr").count() == 1


def test_opted_out_customer_is_not_messaged():
    sf = _make_session_factory()
    with sf() as db:
        record_customer_optout(db, phone_hmac("+919876543210"), source="CUSTOMER_ACTION")
        db.commit()

    adapter = _FakeNdrAdapter([
        {"data": [_ndr_record("NDR-OPT", "DLV100077", phone="9876543210")], "page": 1, "per_page": 50, "total": 1, "next_page": None},
    ])
    service = NdrPollingService(session_factory=sf, config=_config(), adapter_factory=lambda: adapter, sleep_fn=lambda _: None)
    summary = service.poll_once()
    assert summary.events_ingested == 1
    assert summary.conversations_initiated == 0
    with sf() as db:
        assert db.query(Message).count() == 0


def test_human_takeover_and_closed_conversations_are_not_messaged():
    sf = _make_session_factory()
    adapter = _FakeNdrAdapter([
        {"data": [_ndr_record("NDR-H1", "DLV100088", attempt_no=1)], "page": 1, "per_page": 50, "total": 1, "next_page": None},
        {"data": [_ndr_record("NDR-H2", "DLV100088", attempt_no=2)], "page": 1, "per_page": 50, "total": 1, "next_page": None},
    ])
    service = NdrPollingService(session_factory=sf, config=_config(), adapter_factory=lambda: adapter, sleep_fn=lambda _: None)
    service.poll_once()
    with sf() as db:
        conv = db.query(Conversation).one()
        take_over(db, conv.id, TakeoverReason.OPERATOR_REQUESTED, operator_id="ops-1")
        db.query(Message).delete()
        db.commit()

    s2 = service.poll_once()
    assert s2.events_ingested == 1
    assert s2.conversations_initiated == 0
    with sf() as db:
        conv = db.query(Conversation).one()
        assert conv.status == ConversationStatus.HUMAN_TAKEOVER.value
        assert db.query(Message).count() == 0


def test_invalid_customer_phone_routes_to_ops_without_dropping_valid_records():
    sf = _make_session_factory()
    adapter = _FakeNdrAdapter([
        {
            "data": [
                _ndr_record("NDR-BAD", "DLV100010", phone="12345"),
                _ndr_record("NDR-GOOD", "DLV100011", phone="9876543210"),
            ],
            "page": 1,
            "per_page": 50,
            "total": 2,
            "next_page": None,
        },
    ])
    service = NdrPollingService(session_factory=sf, config=_config(), adapter_factory=lambda: adapter, sleep_fn=lambda _: None)
    summary = service.poll_once()
    assert summary.ops_routed == 1
    assert summary.events_ingested == 1
    assert summary.conversations_initiated == 1
    with sf() as db:
        audit = db.query(AuditLog).filter_by(action="ndr_ingestion_requires_ops").one()
        assert "12345" not in repr(audit.details)
        assert audit.details["awb_masked"] == "***0010"


@pytest.mark.parametrize(
    "lang,reason,expected_substring",
    [
        ("en", "COD_NOT_READY", "prepaid"),
        ("hi", "ADDRESS_INCOMPLETE", "पते"),
        ("hinglish", "CUSTOMER_NOT_REACHABLE", "Namaste"),
        ("ta", "COD_NOT_READY", "வணக்கம்"),
    ],
)
def test_initial_message_respects_reason_and_language(lang, reason, expected_substring):
    msg = build_initial_ndr_message(
        reason_code=reason,
        language=lang,
        brand="Wakefit",
        payment_mode="COD",
        cod_amount=Decimal("499.00"),
    )
    assert expected_substring in msg


def test_sanitize_tms_response_summary_strips_pii_and_secrets():
    summary = sanitize_tms_response_summary({
        "status": "scheduled",
        "reference": "TMS-123",
        "phone": "9876543210",
        "address": "12 MG Road",
        "payment_link": "https://secret.link",
        "authorization": "Bearer secret",
    })
    assert summary == {"status": "scheduled", "reference": "TMS-123"}
