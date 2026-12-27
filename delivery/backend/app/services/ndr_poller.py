"""Automatic polling-based TMS NDR discovery and rescue conversation initiation."""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.agent.delivery import queue_automated_reply
from app.agent.exceptions import ReplyNotAuthorized
from app.agent.schemas import AgentDecision, DecisionType
from app.agent.state import customer_is_opted_out, load_state
from app.api.schemas import NdrEventCreate
from app.core.database import SessionLocal
from app.core.tms import TmsPollingConfig, create_tms_adapter, get_tms_polling_config
from app.models import AuditLog, Conversation, Message, NdrEvent, Shipment, TmsPollState
from app.services.ndr_ingestion import NdrConflictError, ingest_ndr_event
from app.services.tms_http import TmsReadError

logger = logging.getLogger(__name__)

POLL_STATE_NAME = "ndr_poller"
_RETRYABLE_ERROR_CODES = frozenset({"http_429", "timeout", "connection_error"})


def _normalize_language(language: str | None) -> str:
    value = (language or "en").strip().lower()
    if value in {"hi", "hindi"}:
        return "hi"
    if value in {"hinglish", "hi-en", "hi_en"}:
        return "hinglish"
    if value in {"ta", "tamil"}:
        return "ta"
    return "en"


def _reason_bucket(reason_code: str) -> str:
    code = (reason_code or "").upper()
    if "ADDRESS" in code or "PINCODE" in code or "LOCATION" in code:
        return "address"
    if "COD" in code or "CASH" in code or "PAYMENT" in code:
        return "cod"
    if "REFUS" in code or "NOT_ORDERED" in code or "CANCEL" in code:
        return "refused"
    return "unreachable"


def build_initial_ndr_message(
    *,
    reason_code: str,
    language: str | None,
    brand: str,
    payment_mode: str,
    cod_amount: Decimal | None = None,
) -> str:
    """Build a PII-safe, reason- and language-appropriate initial rescue message."""
    lang = _normalize_language(language)
    bucket = _reason_bucket(reason_code)
    brand_label = (brand or "your order").strip()[:80]
    cod_note = ""
    if payment_mode.upper() == "COD" and cod_amount is not None:
        cod_note = f" (COD ₹{cod_amount})"

    if lang == "hi":
        if bucket == "address":
            return (
                f"नमस्ते! {brand_label} का आपका ऑर्डर{cod_note} पते में समस्या के कारण डिलीवर नहीं हो पाया। "
                "कृपया अपना सही पता (मकान नंबर, लैंडमार्क और 6 अंकों का पिनकोड) भेजें।"
            )
        if bucket == "cod":
            return (
                f"नमस्ते! {brand_label} का आपका ऑर्डर{cod_note} कैश उपलब्ध न होने के कारण डिलीवर नहीं हो पाया। "
                "आप ऑनलाइन (प्रीपेड) भुगतान का विकल्प चुन सकते हैं या नया डिलीवरी स्लॉट बता सकते हैं।"
            )
        if bucket == "refused":
            return (
                f"नमस्ते! {brand_label} के ऑर्डर की डिलीवरी अस्वीकार हुई है। "
                "कृपया पुष्टि करें कि क्या आपने यह ऑर्डर किया था — यदि नहीं, तो हम इसे वापस (RTO) कर देंगे।"
            )
        return (
            f"नमस्ते! {brand_label} का आपका ऑर्डर{cod_note} आज डिलीवर नहीं हो पाया। "
            "कृपया अगले 3 दिनों में से अपनी पसंदीदा तारीख और स्लॉट (सुबह/दोपहर/शाम) बताएं।"
        )

    if lang == "hinglish":
        if bucket == "address":
            return (
                f"Namaste! {brand_label} ka aapka order{cod_note} address issue ki wajah se deliver nahi ho paya. "
                "Kripya apna sahi address (house no, landmark aur 6-digit pincode) share karein."
            )
        if bucket == "cod":
            return (
                f"Namaste! {brand_label} ka aapka order{cod_note} cash ready na hone ki wajah se deliver nahi ho paya. "
                "Aap prepaid (online payment) switch kar sakte hain ya naya delivery slot bata sakte hain."
            )
        if bucket == "refused":
            return (
                f"Namaste! {brand_label} ke order ki delivery refuse hui hai. "
                "Kripya confirm karein kya aapne ye order kiya tha? Agar nahi, to hum RTO process kar denge."
            )
        return (
            f"Namaste! {brand_label} ka aapka order{cod_note} aaj deliver nahi ho paya. "
            "Kripya agle 3 din (Sunday chhodkar) mein apni preferred date aur slot (morning/afternoon/evening) batayein."
        )

    if lang == "ta":
        if bucket == "address":
            return (
                f"வணக்கம்! {brand_label} உங்கள் ஆர்டர்{cod_note} முகவரி சிக்கலால் வழங்கப்படவில்லை. "
                "சரியான முகவரியை (வீட்டு எண், அடையாளம், 6 இலக்க பின்கோடு) பகிரவும்."
            )
        if bucket == "cod":
            return (
                f"வணக்கம்! {brand_label} உங்கள் ஆர்டர்{cod_note} பணம் தயாராக இல்லாததால் வழங்கப்படவில்லை. "
                "நீங்கள் ஆன்லைன் (ப்ரீபெய்ட்) கட்டணத்திற்கு மாற்றலாம் அல்லது புதிய நேரத்தைத் தெரிவிக்கலாம்."
            )
        if bucket == "refused":
            return (
                f"வணக்கம்! {brand_label} ஆர்டர் விநியோகம் மறுக்கப்பட்டுள்ளது. "
                "இந்த ஆர்டரை நீங்கள் செய்தீர்களா என்பதை உறுதிப்படுத்தவும்."
            )
        return (
            f"வணக்கம்! {brand_label} உங்கள் ஆர்டர்{cod_note} இன்று வழங்கப்படவில்லை. "
            "அடுத்த 3 நாட்களில் உங்களுக்கு வசதியான தேதி மற்றும் நேரத்தை (காலை/மதியம்/மாலை) தெரிவிக்கவும்."
        )

    if bucket == "address":
        return (
            f"Hello! We could not deliver your {brand_label} order{cod_note} due to an address issue. "
            "Please share your updated address including house number, landmark, and 6-digit pincode."
        )
    if bucket == "cod":
        return (
            f"Hello! We could not deliver your {brand_label} order{cod_note} because cash was not ready. "
            "Would you like to switch to prepaid (online payment) or reschedule your delivery slot?"
        )
    if bucket == "refused":
        return (
            f"Hello! Delivery for your {brand_label} order{cod_note} was marked as refused. "
            "Please confirm if you placed this order — reply 'yes' to reschedule or 'no' to initiate a return."
        )
    return (
        f"Hello! We missed you while trying to deliver your {brand_label} order{cod_note}. "
        "Please reply with your preferred delivery date (today to 3 days ahead, excluding Sunday) "
        "and slot (morning, afternoon, or evening)."
    )


def initiate_rescue_conversation(
    db: Session,
    *,
    conversation: Conversation,
    ndr_event: NdrEvent,
    shipment: Shipment,
    phone_hmac_value: str | None,
) -> Message | None:
    """Queue exactly one initial rescue message for a conversation if allowed."""
    if not phone_hmac_value:
        return None
    if customer_is_opted_out(db, phone_hmac_value):
        return None
    state = load_state(conversation)
    if not state.automated_processing_allowed:
        return None

    init_message_id = f"ndr-init-{conversation.id}"
    existing = (
        db.query(Message.id)
        .filter(
            (Message.channel_message_id == init_message_id)
            | (
                (Message.conversation_id == conversation.id)
                & (Message.message_kind == "initial_ndr")
            )
        )
        .first()
    )
    if existing is not None:
        return None

    body = build_initial_ndr_message(
        reason_code=ndr_event.reason_code,
        language=conversation.language,
        brand=shipment.brand,
        payment_mode=shipment.payment_mode,
        cod_amount=shipment.cod_amount,
    )
    decision = AgentDecision(
        decision_type=DecisionType.NO_ACTION,
        customer_response=body,
        reason_code="initial_ndr_outreach",
        automated_message_permitted=True,
    )
    try:
        message = queue_automated_reply(db, conversation.id, decision)
    except ReplyNotAuthorized:
        return None
    message.channel_message_id = init_message_id
    message.message_kind = "initial_ndr"
    if _reason_bucket(ndr_event.reason_code) == "refused" and not conversation.pending_action:
        conversation.pending_action = {
            "action": "order_not_recognized_confirmation",
            "status": "pending",
        }
        conversation.status = "awaiting_customer"
    conversation.last_message_at = datetime.now(timezone.utc)
    db.flush()
    return message


def _is_retryable(error: TmsReadError) -> bool:
    if error.error_code in _RETRYABLE_ERROR_CODES:
        return True
    return error.status_code is not None and error.status_code >= 500


def _mask_awb(awb: str) -> str:
    value = (awb or "").strip()
    if len(value) <= 4:
        return "****"
    return f"***{value[-4:]}"


@dataclass(frozen=True)
class PollRunSummary:
    skipped: bool = False
    pages_fetched: int = 0
    records_seen: int = 0
    events_ingested: int = 0
    duplicates_skipped: int = 0
    conversations_initiated: int = 0
    ops_routed: int = 0
    last_page: int = 1
    error_code: str | None = None


class NdrPollingService:
    """Rate-limited, retry-safe, checkpointed poller for TMS /v1/ndr."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker = SessionLocal,
        config: TmsPollingConfig | None = None,
        adapter_factory: Callable[[], Any] = create_tms_adapter,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.session_factory = session_factory
        self.config = config or get_tms_polling_config()
        self.adapter_factory = adapter_factory
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._jitter = jitter_fn
        self._lock = threading.Lock()
        self._last_request_at: float | None = None

    def _respect_rate_limit(self) -> None:
        interval = self.config.min_request_interval_seconds
        if interval <= 0 or self._last_request_at is None:
            return
        elapsed = self._monotonic() - self._last_request_at
        remaining = interval - elapsed
        if remaining > 0:
            self._sleep(remaining)

    def _fetch_page_with_retry(self, adapter: Any, *, page: int) -> Mapping[str, Any]:
        params: dict[str, Any] = {
            "page": page,
            "per_page": min(self.config.page_size, 50),
        }
        if self.config.status_filter:
            params["status"] = self.config.status_filter

        attempt = 0
        while True:
            self._respect_rate_limit()
            self._last_request_at = self._monotonic()
            try:
                return adapter.get_ndr(params=params)
            except TmsReadError as error:
                if not _is_retryable(error) or attempt >= self.config.max_retries:
                    raise
                if error.retry_after_seconds is not None and error.retry_after_seconds > 0:
                    delay = min(float(error.retry_after_seconds), self.config.backoff_max_seconds)
                else:
                    base = min(
                        self.config.backoff_base_seconds * (2 ** attempt),
                        self.config.backoff_max_seconds,
                    )
                    delay = base + self._jitter(0.0, min(0.5, base * 0.25))
                logger.warning(
                    "TMS NDR poll retry scheduled",
                    extra={
                        "page": page,
                        "attempt": attempt + 1,
                        "error_code": error.error_code,
                        "status_code": error.status_code,
                        "delay_seconds": round(delay, 2),
                        "trace_id": error.trace_id,
                    },
                )
                self._sleep(delay)
                attempt += 1

    def _acquire_checkpoint(self, now: datetime) -> int | None:
        with self.session_factory() as db:
            row = (
                db.query(TmsPollState)
                .filter(TmsPollState.name == POLL_STATE_NAME)
                .with_for_update()
                .one_or_none()
            )
            if row is None:
                row = TmsPollState(
                    name=POLL_STATE_NAME,
                    last_page=1,
                    is_running=True,
                    last_poll_started_at=now,
                    events_ingested_total=0,
                    conversations_initiated_total=0,
                )
                db.add(row)
                db.commit()
                return 1

            stale_cutoff = now - timedelta(seconds=self.config.stale_lock_seconds)
            started_at = row.last_poll_started_at
            if started_at is not None and started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=timezone.utc)
            if row.is_running and started_at is not None and started_at > stale_cutoff:
                return None

            # Always begin each sweep at page 1: the documented TMS /v1/ndr API
            # exposes only page/per_page offset pagination without a stable
            # cursor or updated_since filter. DB uniqueness on ndr_id and
            # shipment_id makes re-scanning safe and prevents skipping records
            # shifted by inserts or status changes across pages or restarts.
            row.is_running = True
            row.last_poll_started_at = now
            row.last_error_code = None
            db.commit()
            return 1

    def _update_checkpoint(
        self,
        *,
        last_page: int,
        last_seen_ndr_id: str | None = None,
        events_delta: int = 0,
        conversations_delta: int = 0,
    ) -> None:
        with self.session_factory() as db:
            row = (
                db.query(TmsPollState)
                .filter(TmsPollState.name == POLL_STATE_NAME)
                .with_for_update()
                .one_or_none()
            )
            if row is None:
                return
            row.last_page = max(1, last_page)
            if last_seen_ndr_id:
                row.last_seen_ndr_id = last_seen_ndr_id[:100]
            row.events_ingested_total = (row.events_ingested_total or 0) + events_delta
            row.conversations_initiated_total = (row.conversations_initiated_total or 0) + conversations_delta
            db.commit()

    def _release_checkpoint(
        self,
        *,
        now: datetime,
        next_page: int,
        success: bool,
        error_code: str | None = None,
    ) -> None:
        with self.session_factory() as db:
            row = (
                db.query(TmsPollState)
                .filter(TmsPollState.name == POLL_STATE_NAME)
                .with_for_update()
                .one_or_none()
            )
            if row is None:
                return
            row.is_running = False
            row.last_poll_completed_at = now
            row.last_page = max(1, next_page)
            if success:
                row.last_success_at = now
                row.last_error_code = None
            else:
                row.last_error_code = (error_code or "unknown_error")[:100]
            db.commit()

    def _route_invalid_record_to_ops(self, record: Mapping[str, Any], reason: str) -> None:
        ndr_id = str(record.get("ndr_id") or "")[:100] or None
        awb = str(record.get("awb") or "")[:100]
        with self.session_factory() as db:
            db.add(
                AuditLog(
                    actor="TMS_POLLER",
                    action="ndr_ingestion_requires_ops",
                    entity_type="NdrEvent",
                    entity_id=ndr_id,
                    details={
                        "reason": reason[:100],
                        "awb_masked": _mask_awb(awb) if awb else None,
                    },
                )
            )
            db.commit()

    def _process_record(self, record: Mapping[str, Any]) -> tuple[bool, bool, bool]:
        """Return (ingested_new, initiated_new, ops_routed) for one NDR record."""
        try:
            payload = NdrEventCreate.model_validate(record)
        except ValidationError:
            self._route_invalid_record_to_ops(record, "invalid_ndr_or_customer_contact")
            return False, False, True

        with self.session_factory() as db:
            try:
                result = ingest_ndr_event(db, payload)
                phone_hmac_value = (
                    result.shipment.private_data.customer_phone_hmac
                    if result.shipment.private_data is not None
                    else None
                )
                initiated = initiate_rescue_conversation(
                    db,
                    conversation=result.conversation,
                    ndr_event=result.ndr_event,
                    shipment=result.shipment,
                    phone_hmac_value=phone_hmac_value,
                )
                db.commit()
                return result.created, initiated is not None, False
            except ValueError:
                db.rollback()
                self._route_invalid_record_to_ops(record, "invalid_customer_phone_or_data")
                return False, False, True
            except (NdrConflictError, IntegrityError):
                db.rollback()
                self._route_invalid_record_to_ops(record, "ndr_ingestion_conflict")
                return False, False, True

    def poll_once(self) -> PollRunSummary:
        if not self._lock.acquire(blocking=False):
            return PollRunSummary(skipped=True)

        now = datetime.now(timezone.utc)
        start_page = self._acquire_checkpoint(now)
        if start_page is None:
            self._lock.release()
            return PollRunSummary(skipped=True)

        pages_fetched = 0
        records_seen = 0
        events_ingested = 0
        duplicates_skipped = 0
        conversations_initiated = 0
        ops_routed = 0
        current_page = start_page
        adapter = None
        error_code: str | None = None

        try:
            adapter = self.adapter_factory()
            if not hasattr(adapter, "get_ndr"):
                error_code = "adapter_missing_get_ndr"
                self._release_checkpoint(
                    now=datetime.now(timezone.utc),
                    next_page=current_page,
                    success=False,
                    error_code=error_code,
                )
                return PollRunSummary(error_code=error_code, last_page=current_page)

            while pages_fetched < self.config.max_pages_per_run:
                body = self._fetch_page_with_retry(adapter, page=current_page)
                pages_fetched += 1
                data = body.get("data") or []
                records_seen += len(data)

                page_events = 0
                page_conversations = 0
                last_ndr_id: str | None = None
                for record in data:
                    if isinstance(record, Mapping):
                        last_ndr_id = str(record.get("ndr_id") or "") or last_ndr_id
                    created, initiated, routed = self._process_record(record)
                    if created:
                        page_events += 1
                    elif not routed:
                        duplicates_skipped += 1
                    if initiated:
                        page_conversations += 1
                    if routed:
                        ops_routed += 1

                events_ingested += page_events
                conversations_initiated += page_conversations

                next_page_value = body.get("next_page")
                if not data or next_page_value is None:
                    # Sweep complete: reset checkpoint to page 1 for the next run.
                    current_page = 1
                    self._update_checkpoint(
                        last_page=1,
                        last_seen_ndr_id=last_ndr_id,
                        events_delta=page_events,
                        conversations_delta=page_conversations,
                    )
                    break

                current_page = max(1, int(next_page_value))
                self._update_checkpoint(
                    last_page=current_page,
                    last_seen_ndr_id=last_ndr_id,
                    events_delta=page_events,
                    conversations_delta=page_conversations,
                )

            self._release_checkpoint(
                now=datetime.now(timezone.utc),
                next_page=current_page,
                success=True,
            )
            if events_ingested > 0 or conversations_initiated > 0:
                try:
                    from app.api.realtime import notify_operator_dashboard
                    notify_operator_dashboard("dashboard.updated")
                except Exception:
                    pass
            logger.info(
                "TMS NDR poll completed",
                extra={
                    "pages_fetched": pages_fetched,
                    "records_seen": records_seen,
                    "events_ingested": events_ingested,
                    "duplicates_skipped": duplicates_skipped,
                    "conversations_initiated": conversations_initiated,
                    "ops_routed": ops_routed,
                    "next_page": current_page,
                },
            )
            return PollRunSummary(
                pages_fetched=pages_fetched,
                records_seen=records_seen,
                events_ingested=events_ingested,
                duplicates_skipped=duplicates_skipped,
                conversations_initiated=conversations_initiated,
                ops_routed=ops_routed,
                last_page=current_page,
            )
        except TmsReadError as error:
            error_code = error.error_code
            logger.warning(
                "TMS NDR poll failed",
                extra={
                    "error_code": error.error_code,
                    "status_code": error.status_code,
                    "trace_id": error.trace_id,
                    "page": current_page,
                },
            )
            self._release_checkpoint(
                now=datetime.now(timezone.utc),
                next_page=current_page,
                success=False,
                error_code=error_code,
            )
            return PollRunSummary(
                pages_fetched=pages_fetched,
                records_seen=records_seen,
                events_ingested=events_ingested,
                duplicates_skipped=duplicates_skipped,
                conversations_initiated=conversations_initiated,
                ops_routed=ops_routed,
                last_page=current_page,
                error_code=error_code,
            )
        except Exception as exc:
            error_code = type(exc).__name__
            logger.exception("TMS NDR poll encountered unexpected error", extra={"page": current_page})
            self._release_checkpoint(
                now=datetime.now(timezone.utc),
                next_page=current_page,
                success=False,
                error_code=error_code,
            )
            return PollRunSummary(
                pages_fetched=pages_fetched,
                records_seen=records_seen,
                events_ingested=events_ingested,
                duplicates_skipped=duplicates_skipped,
                conversations_initiated=conversations_initiated,
                ops_routed=ops_routed,
                last_page=current_page,
                error_code=error_code,
            )
        finally:
            if adapter is not None and hasattr(adapter, "close"):
                try:
                    adapter.close()
                except Exception:
                    pass
            self._lock.release()


class NdrPollingWorker:
    """Background daemon thread running NdrPollingService on an interval."""

    def __init__(self, service: NdrPollingService | None = None) -> None:
        self.service = service or NdrPollingService()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="tms-ndr-poller", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def _run(self) -> None:
        interval = max(10, self.service.config.interval_seconds)
        while not self._stop_event.is_set():
            self.service.poll_once()
            self._stop_event.wait(timeout=interval)
