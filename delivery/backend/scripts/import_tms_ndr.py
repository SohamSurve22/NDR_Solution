"""Explicit, read-only one-time importer for Dellivery TMS NDR records.

Reuses RealTMSAdapter (GET /v1/ndr only), NdrPollingService, ingest_ndr_event,
and initiate_rescue_conversation. Never performs TMS POST/write requests, never
logs customer PII or credentials, and never drops or resets database tables.
"""

from __future__ import annotations

import argparse
import os
import sys
from urllib.parse import urlparse

import psycopg
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

load_dotenv()

from app.core.database import SessionLocal
from app.core.tms import DEFAULT_TMS_BASE_URL, TmsPollingConfig
from app.models import Conversation, Message, NdrEvent, Shipment
from app.services.ndr_poller import NdrPollingService
from app.services.tms_http import RealTMSAdapter

EXPECTED_HEAD = "e0f1a2b3c4d5"


def _verify_database() -> tuple[str, str]:
    db_url = os.getenv("DATABASE_URL", "")
    if not db_url:
        raise RuntimeError("DATABASE_URL is not configured")
    parsed = urlparse(db_url)
    db_name = parsed.path.lstrip("/")
    with psycopg.connect(db_url.replace("postgresql+psycopg://", "postgresql://")) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            actual_db = cur.fetchone()[0]
            cur.execute("SELECT version_num FROM alembic_version")
            rows = cur.fetchall()
    if len(rows) != 1 or rows[0][0] != EXPECTED_HEAD:
        raise RuntimeError(f"Database '{actual_db}' is not at expected migration head {EXPECTED_HEAD}")
    return db_name, rows[0][0]


def main() -> int:
    parser = argparse.ArgumentParser(description="Safely import real NDR events from TMS GET /v1/ndr.")
    parser.add_argument("--page-size", type=int, default=50, help="Records per page (max 50).")
    parser.add_argument("--max-pages", type=int, default=1, help="Maximum pages to import in this run.")
    parser.add_argument("--status", default="open", choices=("open", "closed", ""), help="TMS NDR status filter.")
    args = parser.parse_args()

    token = os.getenv("TMS_BEARER_TOKEN", "").strip()
    if not token:
        print({"status": "error", "error": "TMS_BEARER_TOKEN is not configured"}, file=sys.stderr)
        return 2
    base_url = os.getenv("TMS_BASE_URL", DEFAULT_TMS_BASE_URL)

    db_name, head = _verify_database()
    config = TmsPollingConfig(
        enabled=False,
        interval_seconds=60,
        page_size=max(1, min(args.page_size, 50)),
        max_pages_per_run=max(1, min(args.max_pages, 100)),
        status_filter=args.status,
        min_request_interval_seconds=2.1,
        max_retries=3,
        backoff_base_seconds=1.0,
        backoff_max_seconds=30.0,
        stale_lock_seconds=300,
    )
    service = NdrPollingService(
        session_factory=SessionLocal,
        config=config,
        adapter_factory=lambda: RealTMSAdapter(base_url=base_url, bearer_token=token),
    )
    summary = service.poll_once()

    with SessionLocal() as db:
        totals = {
            "ndr_events": db.query(NdrEvent).count(),
            "shipments": db.query(Shipment).count(),
            "conversations": db.query(Conversation).count(),
            "initial_messages": db.query(Message).filter(Message.message_kind == "initial_ndr").count(),
        }

    print({
        "database": db_name,
        "alembic_head": head,
        "skipped": summary.skipped,
        "pages_fetched": summary.pages_fetched,
        "records_seen": summary.records_seen,
        "events_ingested": summary.events_ingested,
        "duplicates_skipped": summary.duplicates_skipped,
        "conversations_initiated": summary.conversations_initiated,
        "ops_routed": summary.ops_routed,
        "error_code": summary.error_code,
        "db_totals": totals,
    })
    return 0 if not summary.error_code else 1


if __name__ == "__main__":
    raise SystemExit(main())
