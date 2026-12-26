import pytest

from app.core.tms import create_tms_adapter
from app.services.resolution_engine import MockTMSAdapter
from app.services.tms_http import RealTMSAdapter


def test_mock_is_the_default(monkeypatch):
    monkeypatch.delenv("TMS_ADAPTER", raising=False)
    monkeypatch.delenv("TMS_BEARER_TOKEN", raising=False)
    assert isinstance(create_tms_adapter(), MockTMSAdapter)


def test_real_adapter_requires_bearer_token(monkeypatch):
    monkeypatch.setenv("TMS_ADAPTER", "real")
    monkeypatch.delenv("TMS_BEARER_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="TMS_BEARER_TOKEN"):
        create_tms_adapter()


def test_real_adapter_uses_environment_configuration(monkeypatch):
    monkeypatch.setenv("TMS_ADAPTER", "real")
    monkeypatch.setenv("TMS_BASE_URL", "https://configured.test/")
    monkeypatch.setenv("TMS_BEARER_TOKEN", "configured-token")
    adapter = create_tms_adapter()
    try:
        assert isinstance(adapter, RealTMSAdapter)
        assert adapter.base_url == "https://configured.test"
    finally:
        adapter.close()

