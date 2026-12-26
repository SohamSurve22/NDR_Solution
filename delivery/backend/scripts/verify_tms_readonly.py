"""Safely inspect live read-only TMS response shapes.

This script intentionally prints response metadata and type structure only. It
never prints request identifiers supplied by the operator or response values.
It makes only GET requests through RealTMSAdapter.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from app.core.tms import create_tms_adapter
from app.services.tms_http import RealTMSAdapter, TmsReadError


def _shape(value: Any, *, depth: int = 0) -> Any:
    """Return a value-free, bounded description of a JSON-compatible value."""
    if depth >= 4:
        return "<nested>"
    if value is None or isinstance(value, (bool, int, float, str)):
        return f"<{type(value).__name__}>"
    if isinstance(value, Mapping):
        return {str(key): _shape(item, depth=depth + 1) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        result: dict[str, Any] = {"type": "list", "length": len(value)}
        if value:
            result["item_shape"] = _shape(value[0], depth=depth + 1)
        return result
    return f"<{type(value).__name__}>"


def _classification(error: TmsReadError) -> str:
    if error.status_code in (401, 403):
        return "authentication_failure"
    if error.status_code == 404:
        return "invalid_test_identifier_or_not_found"
    if error.status_code == 429:
        return "rate_limited"
    if error.status_code is not None and error.status_code >= 500:
        return "server_error"
    return error.error_code


def _metadata(adapter: RealTMSAdapter) -> dict[str, Any]:
    response = adapter.last_response
    return {
        "http_status": response.status_code if response else None,
        "request_or_trace_id": response.trace_id if response and response.trace_id else "unavailable",
        "retry_after_seconds": response.retry_after_seconds if response else None,
    }


def _run_one(name: str, adapter: RealTMSAdapter, operation) -> bool:
    try:
        body = operation()
    except TmsReadError as error:
        print({
            "operation": name,
            "classification": _classification(error),
            "http_status": error.status_code,
            "request_or_trace_id": error.trace_id or "unavailable",
            "retry_after_seconds": error.retry_after_seconds,
            "success": False,
        })
        return False
    except Exception as error:  # pragma: no cover - defensive CLI boundary
        print({"operation": name, "classification": "client_error", "error_type": type(error).__name__, "success": False})
        return False

    print({
        "operation": name,
        "classification": "success",
        "success": True,
        **_metadata(adapter),
        "response": _shape(adapter.last_response_body),
    })
    return True


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify Dellivery TMS GET response shapes without printing data values.")
    parser.add_argument("--awb", help="Shipment AWB to query; the value is never printed.")
    parser.add_argument("--pincode", help="Pincode to query; the value is never printed.")
    parser.add_argument("--ndr", action="store_true", help="Explicitly request one limited NDR page.")
    parser.add_argument("--ndr-limit", type=int, default=1, help="Requested NDR page size, capped at 50.")
    return parser


def main() -> int:
    args = _parser().parse_args()
    if not args.awb and not args.pincode and not args.ndr:
        print("No operation selected. Use --awb, --pincode, or explicitly use --ndr.", file=sys.stderr)
        return 2
    if args.ndr_limit < 1:
        print("--ndr-limit must be at least 1.", file=sys.stderr)
        return 2

    try:
        adapter = create_tms_adapter()
    except RuntimeError as error:
        print({"classification": "configuration_error", "error_type": type(error).__name__, "success": False}, file=sys.stderr)
        return 2
    if not isinstance(adapter, RealTMSAdapter):
        print({"classification": "configuration_error", "message": "Set TMS_ADAPTER=real for live verification.", "success": False}, file=sys.stderr)
        return 2

    results = []
    try:
        if args.awb:
            results.append(_run_one("shipment", adapter, lambda: adapter.get_shipment(awb=args.awb)))
        if args.pincode:
            results.append(_run_one("pincode", adapter, lambda: adapter.check_pincode(pincode=args.pincode)))
        if args.ndr:
            results.append(_run_one("ndr", adapter, lambda: adapter.get_ndr(params={"per_page": min(args.ndr_limit, 50)})))
    finally:
        adapter.close()
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

