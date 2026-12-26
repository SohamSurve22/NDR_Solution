import json
from pathlib import Path

import httpx
import pytest

from scripts.provision_tms_tenant import _store_token, inspect_response_schema, provision_tenant


class FakeClient:
    calls = []
    response = httpx.Response(201, json={"api_key": "generated-secret"})

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def post(self, url, *, headers, json):
        self.calls.append((url, headers, json))
        return self.response


def test_missing_bootstrap_token_is_allowed_and_omits_authorization(tmp_path: Path):
    FakeClient.calls = []
    assert provision_tenant(
        base_url="https://tms.test", bootstrap_token="", response_key_field="api_key",
        env_path=tmp_path / ".env", confirm_overwrite=False, client_factory=FakeClient,
    ) == 0
    assert "authorization" not in {key.lower() for key in FakeClient.calls[0][1]}


def test_authorization_is_optional_but_used_when_provided(tmp_path: Path):
    FakeClient.calls = []
    provision_tenant(
        base_url="https://tms.test", bootstrap_token="bootstrap-secret", response_key_field="api_key",
        env_path=tmp_path / ".env", confirm_overwrite=False, client_factory=FakeClient,
    )
    assert FakeClient.calls[0][1]["Authorization"] == "Bearer bootstrap-secret"


def test_valid_and_nested_response_key_extraction(tmp_path: Path):
    FakeClient.response = httpx.Response(201, json={"tenant": {"credentials": {"key": "nested-secret"}}})
    assert provision_tenant(
        base_url="https://tms.test", bootstrap_token="", response_key_field="tenant.credentials.key",
        env_path=tmp_path / ".env", confirm_overwrite=False, client_factory=FakeClient,
    ) == 0
    assert "TMS_BEARER_TOKEN=nested-secret" in (tmp_path / ".env").read_text(encoding="utf-8")
    FakeClient.response = httpx.Response(201, json={"api_key": "generated-secret"})


def test_schema_inspection_prints_only_names_and_types(tmp_path: Path, capsys):
    path = tmp_path / "response.json"
    path.write_text(json.dumps({"tenant": {"api_key": "secret", "active": True}, "items": [1]}), encoding="utf-8")
    assert inspect_response_schema(path) == 0
    output = capsys.readouterr().out
    assert "api_key" in output and "string" in output and "boolean" in output
    assert "secret" not in output


def test_missing_schema_file_is_safe(tmp_path: Path, capsys):
    assert inspect_response_schema(tmp_path / "missing-response.json") == 1
    assert "not found" in capsys.readouterr().err


def test_missing_response_key_path_does_not_write(tmp_path: Path):
    FakeClient.response = httpx.Response(201, json={"tenant_id": "id"})
    env_path = tmp_path / ".env"
    assert provision_tenant(
        base_url="https://tms.test", bootstrap_token="", response_key_field="api_key",
        env_path=env_path, confirm_overwrite=False, client_factory=FakeClient,
    ) == 1
    assert not env_path.exists()
    FakeClient.response = httpx.Response(201, json={"api_key": "generated-secret"})


def test_overwrite_requires_confirmation(tmp_path: Path):
    env_path = tmp_path / ".env"
    env_path.write_text("TMS_BEARER_TOKEN=existing\n", encoding="utf-8")
    with pytest.raises(RuntimeError):
        _store_token(env_path, "replacement", confirm_overwrite=False)


def test_ambiguous_network_failure_is_not_retried(tmp_path: Path):
    calls = []

    class FailingClient(FakeClient):
        def post(self, url, *, headers, json):
            calls.append(1)
            raise httpx.ConnectError("connection lost")

    assert provision_tenant(
        base_url="https://tms.test", bootstrap_token="", response_key_field="api_key",
        env_path=tmp_path / ".env", confirm_overwrite=False, client_factory=FailingClient,
    ) == 1
    assert len(calls) == 1

