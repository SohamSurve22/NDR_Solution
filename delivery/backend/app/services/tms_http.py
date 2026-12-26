"""HTTP client for the Dellivery TMS API (reads and documented idempotent writes)."""

from __future__ import annotations

from datetime import datetime, timezone
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Mapping
from urllib.parse import quote

import httpx

from app.services.resolution_engine import (
    TmsAdapter,
    TmsAddressRequest,
    TmsOutcome,
    TmsPincodeResult,
    TmsReattemptRequest,
    TmsResult,
)


_CONFIRMED_STATUSES = frozenset({
    "ok",
    "success",
    "succeeded",
    "confirmed",
    "scheduled",
    "rescheduled",
    "updated",
    "rto",
    "rto_initiated",
    "rto_requested",
    "opted_out",
    "prepaid",
})

_ACCEPTED_STATUSES = frozenset({
    "accepted",
    "pending",
    "queued",
    "processing",
    "submitted",
})

_REFERENCE_KEYS = ("tms_reference", "reference", "reattempt_id", "request_id", "id", "ndr_id")
_PAYMENT_LINK_KEYS = ("payment_link", "payment_url", "link", "url")


class TmsReadError(RuntimeError):
    """A read-only TMS request did not produce a usable successful response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str,
        retry_after_seconds: int | None = None,
        trace_id: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.retry_after_seconds = retry_after_seconds
        self.trace_id = trace_id


@dataclass(frozen=True)
class TmsResponseMetadata:
    status_code: int
    trace_id: str = ""
    retry_after_seconds: int | None = None


def _retry_after(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return max(0, int(value.strip()))
    except ValueError:
        try:
            target = parsedate_to_datetime(value)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            return max(0, int((target - datetime.now(timezone.utc)).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            return None


def _trace_id(response: httpx.Response) -> str:
    for name in ("x-request-id", "x-trace-id", "trace-id", "request-id"):
        value = response.headers.get(name)
        if value:
            return value[:200]
    return ""


def _schema_error(message: str) -> TmsReadError:
    """Return a generic schema error without embedding response data."""
    return TmsReadError(message, error_code="invalid_schema")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _extract_reference(body: Mapping[str, Any]) -> str | None:
    for key in _REFERENCE_KEYS:
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:150]
        if _is_int(value):
            return str(value)
    return None


def _extract_payment_link(body: Mapping[str, Any]) -> str | None:
    for key in _PAYMENT_LINK_KEYS:
        value = body.get(key)
        if isinstance(value, str) and value.strip().startswith(("http://", "https://")):
            return value.strip()
    return None


def _validate_ndr_response(body: Any) -> Mapping[str, Any]:
    if not isinstance(body, dict):
        raise _schema_error("TMS NDR response is not an object")
    required = ("data", "page", "per_page", "total", "next_page")
    if any(field not in body for field in required):
        raise _schema_error("TMS NDR response is missing required metadata")
    if not isinstance(body["data"], list):
        raise _schema_error("TMS NDR data is not a list")
    if not all(_is_int(body[field]) for field in ("page", "per_page", "total")):
        raise _schema_error("TMS NDR pagination metadata has an invalid type")
    if body["next_page"] is not None and not _is_int(body["next_page"]):
        raise _schema_error("TMS NDR next_page has an invalid type")

    record_fields = (
        "ndr_id",
        "awb",
        "brand",
        "reason_code",
        "courier_remark",
        "attempt_no",
        "attempted_at",
        "payment_mode",
        "cod_amount",
        "customer",
        "address",
        "items",
    )
    for record in body["data"]:
        if not isinstance(record, dict) or any(field not in record for field in record_fields):
            raise _schema_error("TMS NDR record has an invalid shape")
        if not all(
            isinstance(record[field], str)
            for field in ("ndr_id", "awb", "brand", "reason_code", "attempted_at", "payment_mode")
        ):
            raise _schema_error("TMS NDR record has an invalid text field")
        if record["courier_remark"] is not None and not isinstance(record["courier_remark"], str):
            raise _schema_error("TMS NDR courier_remark has an invalid type")
        if not _is_int(record["attempt_no"]):
            raise _schema_error("TMS NDR attempt_no has an invalid type")
        if record["cod_amount"] is not None and not isinstance(record["cod_amount"], (int, float)):
            raise _schema_error("TMS NDR cod_amount has an invalid type")
        if (
            not isinstance(record["customer"], dict)
            or not isinstance(record["address"], dict)
            or not isinstance(record["items"], list)
        ):
            raise _schema_error("TMS NDR nested fields have an invalid shape")
    return body


def _parse_write_response(
    status_code: int,
    body: Any,
    trace_id: str,
    *,
    is_payment_mode: bool = False,
) -> TmsResult:
    """Interpret a 2xx TMS write response conservatively.

    Never marks an action CONFIRMED solely because HTTP 2xx was returned:
    requires explicit confirmation fields (or a payment link for payment-mode).
    Ambiguous or malformed 2xx bodies become UNKNOWN (REQUIRES_RECONCILIATION).
    """
    if not isinstance(body, dict):
        return TmsResult(
            outcome=TmsOutcome.UNKNOWN,
            http_status=status_code,
            error_code="invalid_schema",
            trace_id=trace_id,
        )

    if body.get("error"):
        error_code = "tms_error"
        if isinstance(body["error"], dict) and isinstance(body["error"].get("code"), str):
            error_code = body["error"]["code"][:100]
        return TmsResult(
            outcome=TmsOutcome.DEFINITIVE_FAILURE,
            http_status=status_code,
            error_code=error_code,
            trace_id=trace_id,
            raw_body=body,
        )

    reference = _extract_reference(body)
    if is_payment_mode:
        payment_link = _extract_payment_link(body)
        if payment_link:
            return TmsResult(
                outcome=TmsOutcome.PAYMENT_LINK_GENERATED,
                http_status=status_code,
                tms_reference=reference,
                trace_id=trace_id,
                raw_body=body,
                payment_link=payment_link,
            )

    ok_flag = body.get("ok") is True or body.get("success") is True
    opted_out_flag = body.get("opted_out") is True
    status_val = body.get("status")
    status_norm = status_val.strip().lower() if isinstance(status_val, str) else ""
    if ok_flag or opted_out_flag or status_norm in _CONFIRMED_STATUSES:
        return TmsResult(
            outcome=TmsOutcome.CONFIRMED,
            http_status=status_code,
            tms_reference=reference,
            trace_id=trace_id,
            raw_body=body,
        )

    if status_norm in _ACCEPTED_STATUSES or reference is not None:
        return TmsResult(
            outcome=TmsOutcome.REQUEST_ACCEPTED,
            http_status=status_code,
            tms_reference=reference,
            error_code="request_accepted_pending_confirmation",
            trace_id=trace_id,
            raw_body=body,
        )

    return TmsResult(
        outcome=TmsOutcome.UNKNOWN,
        http_status=status_code,
        error_code="unverified_http_success",
        trace_id=trace_id,
        raw_body=body,
    )


class RealTMSAdapter(TmsAdapter):
    """Bearer-authenticated Dellivery TMS HTTP adapter.

    Implements the documented read endpoints and the five documented write
    endpoints (all with ``Idempotency-Key`` support):
      - POST /v1/shipments/{awb}/reattempt
      - POST /v1/shipments/{awb}/address
      - POST /v1/shipments/{awb}/payment-mode
      - POST /v1/shipments/{awb}/rto
      - POST /v1/shipments/{awb}/opt-out
    """

    def __init__(
        self,
        *,
        base_url: str,
        bearer_token: str,
        client: httpx.Client | None = None,
        connect_timeout: float = 5.0,
        read_timeout: float = 10.0,
    ) -> None:
        if not base_url.strip():
            raise ValueError("TMS base URL is required")
        if not bearer_token.strip():
            raise ValueError("TMS bearer token is required")
        self.base_url = base_url.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {bearer_token}",
            "Accept": "application/json",
        }
        self.last_response: TmsResponseMetadata | None = None
        self.last_response_body: Any = None
        self._owns_client = client is None
        self.client = client or httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(
                connect=connect_timeout,
                read=read_timeout,
                write=read_timeout,
                pool=connect_timeout,
            ),
            headers=self._headers,
        )

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def __enter__(self) -> "RealTMSAdapter":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _get(self, path: str, *, params: Mapping[str, Any] | None = None) -> Any:
        try:
            response = self.client.get(f"{self.base_url}{path}", params=params, headers=self._headers)
        except httpx.TimeoutException as exc:
            raise TmsReadError("TMS request timed out", error_code="timeout") from exc
        except httpx.TransportError as exc:
            raise TmsReadError("TMS connection failed", error_code="connection_error") from exc

        trace_id = _trace_id(response)
        retry_after = _retry_after(response.headers.get("retry-after"))
        self.last_response = TmsResponseMetadata(
            status_code=response.status_code,
            trace_id=trace_id,
            retry_after_seconds=retry_after,
        )
        if response.status_code == 429:
            raise TmsReadError(
                "TMS rate limit exceeded", status_code=429, error_code="http_429",
                retry_after_seconds=retry_after, trace_id=trace_id,
            )
        if response.status_code >= 500:
            raise TmsReadError(
                "TMS server error", status_code=response.status_code,
                error_code=f"http_{response.status_code}",
                retry_after_seconds=retry_after, trace_id=trace_id,
            )
        if response.status_code < 200 or response.status_code >= 300:
            raise TmsReadError(
                "TMS read request failed", status_code=response.status_code,
                error_code=f"http_{response.status_code}",
                retry_after_seconds=retry_after, trace_id=trace_id,
            )
        try:
            body = response.json()
            self.last_response_body = body
            return body
        except ValueError as exc:
            raise TmsReadError(
                "TMS returned invalid JSON", status_code=response.status_code,
                error_code="invalid_json", trace_id=trace_id,
            ) from exc

    def _post(
        self,
        path: str,
        *,
        payload: Mapping[str, Any],
        idempotency_key: str,
        is_payment_mode: bool = False,
    ) -> TmsResult:
        if not idempotency_key or not idempotency_key.strip():
            raise ValueError("idempotency_key is required for TMS write requests")
        headers = {
            **self._headers,
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key.strip(),
        }
        try:
            response = self.client.post(f"{self.base_url}{path}", json=dict(payload), headers=headers)
        except httpx.TimeoutException:
            return TmsResult(outcome=TmsOutcome.TIMEOUT, error_code="timeout")
        except httpx.TransportError:
            return TmsResult(outcome=TmsOutcome.UNKNOWN, error_code="connection_error")

        trace_id = _trace_id(response)
        retry_after = _retry_after(response.headers.get("retry-after"))
        self.last_response = TmsResponseMetadata(
            status_code=response.status_code,
            trace_id=trace_id,
            retry_after_seconds=retry_after,
        )

        if response.status_code == 429:
            return TmsResult(
                outcome=TmsOutcome.RATE_LIMITED,
                http_status=429,
                error_code="http_429",
                retry_after_seconds=retry_after,
                trace_id=trace_id,
            )
        if response.status_code >= 500:
            return TmsResult(
                outcome=TmsOutcome.TRANSIENT_FAILURE,
                http_status=response.status_code,
                error_code=f"http_{response.status_code}",
                retry_after_seconds=retry_after,
                trace_id=trace_id,
            )
        if response.status_code < 200 or response.status_code >= 300:
            error_body: Mapping[str, Any] | None = None
            error_code = f"http_{response.status_code}"
            try:
                parsed = response.json()
                if isinstance(parsed, dict):
                    error_body = parsed
                    err = parsed.get("error")
                    if isinstance(err, dict) and isinstance(err.get("code"), str):
                        error_code = err["code"][:100]
            except ValueError:
                pass
            return TmsResult(
                outcome=TmsOutcome.DEFINITIVE_FAILURE,
                http_status=response.status_code,
                error_code=error_code,
                retry_after_seconds=retry_after,
                trace_id=trace_id,
                raw_body=error_body,
            )

        try:
            body = response.json()
            self.last_response_body = body
        except ValueError:
            return TmsResult(
                outcome=TmsOutcome.UNKNOWN,
                http_status=response.status_code,
                error_code="invalid_json",
                trace_id=trace_id,
            )
        return _parse_write_response(
            response.status_code,
            body,
            trace_id,
            is_payment_mode=is_payment_mode,
        )

    def get_shipment(self, *, awb: str) -> Mapping[str, Any]:
        body = self._get(f"/v1/shipments/{quote(awb, safe='')}")
        if not isinstance(body, dict):
            raise TmsReadError("TMS shipment response is not an object", error_code="invalid_schema")
        return body

    def check_pincode(self, *, pincode: str) -> TmsPincodeResult:
        body = self._get(f"/v1/pincodes/{quote(pincode, safe='')}")
        if not isinstance(body, dict):
            raise TmsReadError("TMS pincode response is not an object", error_code="invalid_schema")
        serviceable = body.get("serviceable")
        if not isinstance(serviceable, bool):
            raise TmsReadError(
                "TMS pincode response has no documented serviceability value",
                status_code=200,
                error_code="invalid_schema",
                trace_id=self.last_response.trace_id if self.last_response else "",
            )
        return TmsPincodeResult(serviceable=serviceable)

    def get_ndr(self, *, params: Mapping[str, Any] | None = None) -> Any:
        safe_params = dict(params or {})
        # Keep the pre-contract ``limit`` spelling as a compatibility input,
        # but send the documented sandbox parameter on the wire.
        if "limit" in safe_params and "per_page" not in safe_params:
            safe_params["per_page"] = safe_params.pop("limit")
        if "per_page" in safe_params:
            safe_params["per_page"] = min(int(safe_params["per_page"]), 50)
        return _validate_ndr_response(self._get("/v1/ndr", params=safe_params or None))

    def reattempt(self, *, awb: str, request: TmsReattemptRequest, idempotency_key: str) -> TmsResult:
        return self._post(
            f"/v1/shipments/{quote(awb, safe='')}/reattempt",
            payload={
                "date": request.date.isoformat(),
                "slot": request.slot,
                "note": request.note,
            },
            idempotency_key=idempotency_key,
        )

    def update_address(self, *, awb: str, request: TmsAddressRequest, idempotency_key: str) -> TmsResult:
        return self._post(
            f"/v1/shipments/{quote(awb, safe='')}/address",
            payload={
                "line1": request.line1,
                "landmark": request.landmark or "",
                "city": request.city,
                "pincode": request.pincode,
            },
            idempotency_key=idempotency_key,
        )

    def request_payment_link(self, *, awb: str, idempotency_key: str) -> TmsResult:
        return self._post(
            f"/v1/shipments/{quote(awb, safe='')}/payment-mode",
            payload={"mode": "prepaid"},
            idempotency_key=idempotency_key,
            is_payment_mode=True,
        )

    def rto(self, *, awb: str, reason: str, idempotency_key: str) -> TmsResult:
        return self._post(
            f"/v1/shipments/{quote(awb, safe='')}/rto",
            payload={"reason": reason},
            idempotency_key=idempotency_key,
        )

    def opt_out(self, *, awb: str, idempotency_key: str) -> TmsResult:
        return self._post(
            f"/v1/shipments/{quote(awb, safe='')}/opt-out",
            payload={},
            idempotency_key=idempotency_key,
        )
