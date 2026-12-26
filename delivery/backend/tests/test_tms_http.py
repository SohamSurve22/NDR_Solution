import httpx
import pytest

from app.services.tms_http import RealTMSAdapter, TmsReadError


BASE_URL = "https://tms.test"


def adapter(handler):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return RealTMSAdapter(base_url=BASE_URL, bearer_token="test-token", client=client)


def test_read_only_endpoints_and_authentication_header():
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == "/v1/shipments/AWB-1":
            return httpx.Response(200, json={"opaque": "shipment"}, headers={"X-Request-ID": "req-1"})
        if request.url.path == "/v1/pincodes/411001":
            return httpx.Response(200, json={"serviceable": True})
        return httpx.Response(200, json={"data": [], "page": 1, "per_page": 50, "total": 0, "next_page": None})

    tms = adapter(handler)
    assert tms.get_shipment(awb="AWB-1")["opaque"] == "shipment"
    assert tms.last_response.status_code == 200
    assert tms.last_response.trace_id == "req-1"
    assert tms.check_pincode(pincode="411001").serviceable is True
    assert tms.get_ndr()["data"] == []
    assert [request.method for request in seen] == ["GET", "GET", "GET"]
    assert all(request.headers["authorization"] == "Bearer test-token" for request in seen)


def test_ndr_limit_is_capped_at_fifty():
    def handler(request):
        assert request.url.params["per_page"] == "50"
        return httpx.Response(200, json={"data": [], "page": 1, "per_page": 50, "total": 0, "next_page": None})

    assert adapter(handler).get_ndr(params={"limit": 500})["per_page"] == 50


def test_ndr_uses_documented_per_page_parameter():
    def handler(request):
        assert request.url.params["per_page"] == "1"
        assert "limit" not in request.url.params
        return httpx.Response(200, json={"data": [], "page": 1, "per_page": 1, "total": 0, "next_page": None})

    assert adapter(handler).get_ndr(params={"per_page": 1})["per_page"] == 1


def ndr_fixture():
    return {
        "data": [{
            "ndr_id": "NDR-TEST",
            "awb": "AWB-TEST",
            "brand": "Brand",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "courier_remark": None,
            "attempt_no": 1,
            "attempted_at": "2026-12-13T10:57:03.180Z",
            "payment_mode": "COD",
            "cod_amount": 399,
            "customer": {"name": "<redacted>", "phone": "<redacted>", "preferred_language": None},
            "address": {"line1": "<redacted>", "city": "Mumbai", "pincode": "400013"},
            "items": [{"sku": "SKU-TEST", "name": "Item", "qty": 1}],
        }],
        "page": 1,
        "per_page": 1,
        "total": 1,
        "next_page": None,
    }


def test_ndr_response_parses_observed_envelope_and_record_shape():
    def handler(request):
        return httpx.Response(200, json=ndr_fixture())

    body = adapter(handler).get_ndr(params={"per_page": 1})
    assert body["page"] == 1
    assert body["per_page"] == 1
    assert len(body["data"]) == 1


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"data": [{}], "page": 1, "per_page": 1, "total": 1, "next_page": None},
        {"data": [], "page": "1", "per_page": 1, "total": 0, "next_page": None},
    ],
)
def test_ndr_missing_or_unexpected_shape_fails_without_body_leak(body):
    def handler(request):
        return httpx.Response(200, json=body)

    with pytest.raises(TmsReadError, match="TMS NDR"):
        adapter(handler).get_ndr()


def test_shipment_success_is_preserved_as_an_opaque_object():
    def handler(request):
        return httpx.Response(200, json={"status": "opaque", "timeline": []})

    assert adapter(handler).get_shipment(awb="AWB-TEST") == {"status": "opaque", "timeline": []}


def test_pincode_observed_schema_is_parsed():
    def handler(request):
        return httpx.Response(200, json={"pincode": "400013", "valid": True, "serviceable": False})

    assert adapter(handler).check_pincode(pincode="400013").serviceable is False


def test_pincode_missing_serviceability_fails_safely():
    def handler(request):
        return httpx.Response(200, json={"pincode": "400013", "valid": True})

    with pytest.raises(TmsReadError, match="serviceability"):
        adapter(handler).check_pincode(pincode="400013")


@pytest.mark.parametrize("exception", [httpx.ReadTimeout("slow"), httpx.ConnectError("down")])
def test_timeout_and_connection_failures_are_not_success(exception):
    def handler(request):
        raise exception

    with pytest.raises(TmsReadError) as error:
        adapter(handler).get_ndr()
    assert error.value.error_code in {"timeout", "connection_error"}


@pytest.mark.parametrize("status", [429, 500, 503])
def test_rate_limit_and_server_errors_capture_status_retry_after_and_trace(status):
    def handler(request):
        return httpx.Response(
            status,
            headers={"Retry-After": "12", "X-Trace-ID": "trace-1"},
            json={"error": "redacted"},
        )

    with pytest.raises(TmsReadError) as error:
        adapter(handler).get_shipment(awb="A")
    assert error.value.status_code == status
    assert error.value.retry_after_seconds == 12
    assert error.value.trace_id == "trace-1"


def test_invalid_json_is_rejected():
    def handler(request):
        return httpx.Response(200, content=b"not-json")

    with pytest.raises(TmsReadError, match="invalid JSON"):
        adapter(handler).get_ndr()


def test_documented_write_endpoints_send_idempotency_key_and_payloads():
    from datetime import date
    from app.services.resolution_engine import TmsAddressRequest, TmsOutcome, TmsReattemptRequest

    seen = []

    def handler(request):
        import json as _json
        seen.append((request.method, request.url.path, request.headers.get("idempotency-key"), _json.loads(request.content)))
        if request.url.path.endswith("/payment-mode"):
            return httpx.Response(200, json={"payment_link": "https://pay.test/abc", "reference": "PAY-1"}, headers={"X-Request-ID": "trace-pay"})
        return httpx.Response(200, json={"status": "confirmed", "reference": "REF-1"}, headers={"X-Request-ID": "trace-1"})

    tms = adapter(handler)
    r1 = tms.reattempt(awb="AWB-1", request=TmsReattemptRequest(date=date(2026, 12, 28), slot="morning", note="call first"), idempotency_key="k-1")
    r2 = tms.update_address(awb="AWB-1", request=TmsAddressRequest(line1="12 MG Road", landmark="Metro", city="Pune", pincode="411001"), idempotency_key="k-2")
    r3 = tms.request_payment_link(awb="AWB-1", idempotency_key="k-3")
    r4 = tms.rto(awb="AWB-1", reason="not ordered", idempotency_key="k-4")
    r5 = tms.opt_out(awb="AWB-1", idempotency_key="k-5")

    assert r1.outcome == TmsOutcome.CONFIRMED and r1.tms_reference == "REF-1" and r1.trace_id == "trace-1"
    assert r2.outcome == TmsOutcome.CONFIRMED
    assert r3.outcome == TmsOutcome.PAYMENT_LINK_GENERATED and r3.payment_link == "https://pay.test/abc"
    assert r4.outcome == TmsOutcome.CONFIRMED
    assert r5.outcome == TmsOutcome.CONFIRMED

    assert seen == [
        ("POST", "/v1/shipments/AWB-1/reattempt", "k-1", {"date": "2026-12-28", "slot": "morning", "note": "call first"}),
        ("POST", "/v1/shipments/AWB-1/address", "k-2", {"line1": "12 MG Road", "landmark": "Metro", "city": "Pune", "pincode": "411001"}),
        ("POST", "/v1/shipments/AWB-1/payment-mode", "k-3", {"mode": "prepaid"}),
        ("POST", "/v1/shipments/AWB-1/rto", "k-4", {"reason": "not ordered"}),
        ("POST", "/v1/shipments/AWB-1/opt-out", "k-5", {}),
    ]


@pytest.mark.parametrize(
    "status,expected",
    [
        (400, "definitive_failure"),
        (422, "definitive_failure"),
        (429, "rate_limited"),
        (500, "transient_failure"),
        (503, "transient_failure"),
    ],
)
def test_write_error_status_classification(status, expected):
    def handler(request):
        return httpx.Response(status, headers={"Retry-After": "7", "X-Trace-ID": "tr-err"}, json={"error": {"code": "bad"}})

    result = adapter(handler).rto(awb="AWB-1", reason="test", idempotency_key="key-err")
    assert result.outcome.value == expected
    assert result.http_status == status
    assert result.retry_after_seconds == 7
    assert result.trace_id == "tr-err"


def test_write_timeout_and_connection_error_are_uncertain_not_confirmed():
    def timeout_handler(request):
        raise httpx.ReadTimeout("timed out after commit")

    def conn_handler(request):
        raise httpx.ConnectError("connection dropped")

    r_timeout = adapter(timeout_handler).rto(awb="A", reason="test", idempotency_key="k-t")
    r_conn = adapter(conn_handler).rto(awb="A", reason="test", idempotency_key="k-c")
    assert r_timeout.outcome.value == "timeout"
    assert r_conn.outcome.value == "unknown"


def test_write_unverified_2xx_and_invalid_json_become_unknown():
    def empty_handler(request):
        return httpx.Response(200, json={})

    def bad_json_handler(request):
        return httpx.Response(200, content=b"not-json")

    def ref_only_handler(request):
        return httpx.Response(200, json={"reference": "REQ-123"})

    def accepted_handler(request):
        return httpx.Response(202, json={"status": "accepted", "id": "JOB-9"})

    r_empty = adapter(empty_handler).rto(awb="A", reason="test", idempotency_key="k-e")
    r_bad = adapter(bad_json_handler).rto(awb="A", reason="test", idempotency_key="k-b")
    r_ref = adapter(ref_only_handler).rto(awb="A", reason="test", idempotency_key="k-r")
    r_acc = adapter(accepted_handler).rto(awb="A", reason="test", idempotency_key="k-a")
    assert r_empty.outcome.value == "unknown" and r_empty.error_code == "unverified_http_success"
    assert r_bad.outcome.value == "unknown" and r_bad.error_code == "invalid_json"
    assert r_ref.outcome.value == "request_accepted" and r_ref.tms_reference == "REQ-123"
    assert r_acc.outcome.value == "request_accepted" and r_acc.tms_reference == "JOB-9"


def test_write_requires_non_empty_idempotency_key():
    def handler(request):
        raise AssertionError("should not send request")

    with pytest.raises(ValueError, match="idempotency_key"):
        adapter(handler).opt_out(awb="A", idempotency_key="")

