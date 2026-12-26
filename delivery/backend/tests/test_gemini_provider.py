import json

import pytest

from app.agent.gemini import GeminiIntentProvider, redact_for_gemini
from app.agent.orchestrator import DeterministicMockIntentProvider
from app.agent.schemas import Intent, Language


class FakeResponse:
    def __init__(self, text):
        self.text = text


class FakeModels:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return FakeResponse(self.response)


class FakeClient:
    def __init__(self, models):
        self.models = models


def intent_json(**overrides):
    value = {
        "intent": "reschedule_delivery",
        "language": "hinglish",
        "extracted_entities": {
            "requested_delivery_date": "2026-12-26",
            "requested_time_slot": "evening",
        },
        "confidence": 0.91,
        "requires_clarification": False,
        "clarification_reason": None,
    }
    value.update(overrides)
    return json.dumps(value)


def provider(client):
    return GeminiIntentProvider(
        api_key="test-only",
        client=client,
        fallback=DeterministicMockIntentProvider(),
    )


def test_valid_structured_output_is_validated():
    models = FakeModels(intent_json())
    result = provider(FakeClient(models)).classify("reschedule tomorrow evening")
    assert result.intent is Intent.RESCHEDULE_DELIVERY
    assert result.language is Language.HINGLISH
    assert result.confidence == 0.91
    assert models.calls


def test_malformed_output_falls_back_deterministically():
    result = provider(FakeClient(FakeModels("not json"))).classify("reschedule tomorrow evening")
    assert result.intent is Intent.RESCHEDULE_DELIVERY


def test_provider_failure_and_timeout_fall_back():
    for error in (RuntimeError("provider failed"), TimeoutError("timeout")):
        result = provider(FakeClient(FakeModels(error=error))).classify("reschedule tomorrow evening")
        assert result.intent is Intent.RESCHEDULE_DELIVERY


def test_sensitive_address_message_never_reaches_gemini():
    models = FakeModels(intent_json(intent="ambiguous"))
    message = "Address is Flat 302, Shanti Apartments, pincode 560038"
    result = provider(FakeClient(models)).classify(message)
    assert result.intent is Intent.UPDATE_ADDRESS
    assert not models.calls
    assert redact_for_gemini(message) is None


def test_unrecognized_identifier_is_redacted_before_prompt():
    models = FakeModels(intent_json(intent="ambiguous"))
    result = provider(FakeClient(models)).classify("Please reschedule Kavya tomorrow evening")
    assert result.intent is Intent.AMBIGUOUS
    assert "Kavya" not in models.calls[0]["contents"]
    assert "[redacted-token]" in models.calls[0]["contents"]


def test_deterministic_language_detection_supports_four_languages():
    fallback = DeterministicMockIntentProvider()
    assert fallback.classify("I need help").language is Language.EN
    assert fallback.classify("मुझे मदद चाहिए").language is Language.HI
    assert fallback.classify("mujhe kal delivery chahiye").language is Language.HINGLISH
    assert fallback.classify("எனக்கு உதவி வேண்டும்").language is Language.TA


def test_safety_intents_do_not_call_gemini():
    models = FakeModels(intent_json(intent="reschedule_delivery"))
    safe = provider(FakeClient(models))
    assert safe.classify("STOP").intent is Intent.OPT_OUT
    assert safe.classify("talk to a human").intent is Intent.REQUEST_HUMAN
    assert safe.classify("I never ordered this").intent is Intent.ORDER_NOT_RECOGNIZED
    assert not models.calls


@pytest.mark.parametrize("message", [
    "Please stop messaging me",
    "Don't contact me again",
    "Unsubscribe me",
])
def test_natural_language_opt_out_never_reaches_gemini(message):
    models = FakeModels(intent_json(intent="ambiguous"))
    safe = provider(FakeClient(models))

    result = safe.classify(message)

    assert result.intent is Intent.OPT_OUT
    assert safe.stats["request_attempts"] == 0
    assert not models.calls


@pytest.mark.parametrize("value", [".", "  ", "...", "N/A"])
def test_placeholder_address_component_is_rejected(value):
    from app.agent.schemas import AddressComponents

    with pytest.raises(ValueError):
        AddressComponents(line1=value, city="Pune")


def test_address_request_without_address_text_has_no_address_entity():
    result = DeterministicMockIntentProvider().classify("I want to change my delivery address.")

    assert result.intent is Intent.UPDATE_ADDRESS
    assert result.extracted_entities.address is None
