import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from app.main import app


@pytest.mark.parametrize("path", [
    "/api/v1/operator/overview",
    "/api/v1/operator/actions?page=1&page_size=20",
    "/api/v1/operator/conversations?page=1&page_size=50",
])
def test_operator_preflight_allows_frontend_origin_and_headers(path):
    with TestClient(app) as client:
        response = client.options(
            path,
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )

    assert response.status_code in (200, 204)
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "GET" in response.headers["access-control-allow-methods"]
    assert "POST" in response.headers["access-control-allow-methods"]
    allowed_headers = response.headers["access-control-allow-headers"].lower()
    assert "authorization" in allowed_headers
    assert "content-type" in allowed_headers
    assert response.headers["access-control-allow-credentials"] == "true"


def test_unconfigured_origin_is_not_allowed():
    with TestClient(app) as client:
        response = client.options(
            "/api/v1/operator/overview",
            headers={
                "Origin": "https://untrusted.example",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )

    assert "access-control-allow-origin" not in response.headers
