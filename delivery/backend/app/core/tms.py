"""Configuration and construction for TMS adapters and NDR polling."""

from __future__ import annotations

import os
from dataclasses import dataclass

from app.services.resolution_engine import MockTMSAdapter, TmsAdapter
from app.services.tms_http import RealTMSAdapter

DEFAULT_TMS_BASE_URL = "https://em6eedf3kv.ap-south-1.awsapprunner.com"


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int, *, minimum: int, maximum: int) -> int:
    if value is None or not value.strip():
        return default
    try:
        parsed = int(value.strip())
    except ValueError:
        return default
    return max(minimum, min(maximum, parsed))


def _parse_float(value: str | None, default: float, *, minimum: float, maximum: float) -> float:
    if value is None or not value.strip():
        return default
    try:
        parsed = float(value.strip())
    except ValueError:
        return default
    return max(minimum, min(maximum, parsed))


@dataclass(frozen=True)
class TmsPollingConfig:
    enabled: bool = False
    interval_seconds: int = 60
    page_size: int = 50
    max_pages_per_run: int = 10
    status_filter: str = "open"
    min_request_interval_seconds: float = 2.1
    max_retries: int = 3
    backoff_base_seconds: float = 1.0
    backoff_max_seconds: float = 30.0
    stale_lock_seconds: int = 300


def get_tms_polling_config() -> TmsPollingConfig:
    status_filter = os.getenv("TMS_POLL_STATUS", "open").strip().lower()
    if status_filter not in {"open", "closed", ""}:
        status_filter = "open"
    return TmsPollingConfig(
        enabled=_parse_bool(os.getenv("TMS_POLLING_ENABLED"), default=False),
        interval_seconds=_parse_int(os.getenv("TMS_POLL_INTERVAL_SECONDS"), 60, minimum=10, maximum=3600),
        page_size=_parse_int(os.getenv("TMS_POLL_PAGE_SIZE"), 50, minimum=1, maximum=50),
        max_pages_per_run=_parse_int(os.getenv("TMS_POLL_MAX_PAGES_PER_RUN"), 10, minimum=1, maximum=100),
        status_filter=status_filter,
        min_request_interval_seconds=_parse_float(
            os.getenv("TMS_MIN_REQUEST_INTERVAL_SECONDS"), 2.1, minimum=0.0, maximum=60.0
        ),
        max_retries=_parse_int(os.getenv("TMS_MAX_RETRIES"), 3, minimum=0, maximum=10),
        backoff_base_seconds=_parse_float(
            os.getenv("TMS_BACKOFF_BASE_SECONDS"), 1.0, minimum=0.1, maximum=30.0
        ),
        backoff_max_seconds=_parse_float(
            os.getenv("TMS_BACKOFF_MAX_SECONDS"), 30.0, minimum=1.0, maximum=300.0
        ),
        stale_lock_seconds=_parse_int(os.getenv("TMS_POLL_STALE_LOCK_SECONDS"), 300, minimum=30, maximum=3600),
    )


def create_tms_adapter() -> TmsAdapter:
    adapter_name = os.getenv("TMS_ADAPTER", "mock").strip().lower()
    if adapter_name == "mock":
        return MockTMSAdapter()
    if adapter_name != "real":
        raise RuntimeError("TMS_ADAPTER must be 'mock' or 'real'")

    token = os.getenv("TMS_BEARER_TOKEN", "")
    if not token:
        raise RuntimeError("TMS_BEARER_TOKEN is required when TMS_ADAPTER=real")
    return RealTMSAdapter(
        base_url=os.getenv("TMS_BASE_URL", DEFAULT_TMS_BASE_URL),
        bearer_token=token,
    )
