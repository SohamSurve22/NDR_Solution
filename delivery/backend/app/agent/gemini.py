"""Privacy-aware Gemini intent classification."""

from __future__ import annotations

import os
import re
from datetime import date, datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from app.agent.schemas import AgentIntent, Intent

IST = ZoneInfo("Asia/Kolkata")


SAFE_WORDS = {
    "a", "about", "again", "afternoon", "an", "and", "any", "are", "as", "at", "can", "change",
    "complete", "confirm", "could", "deliver", "delivery", "did", "do", "evening", "for", "from",
    "get", "help", "i", "in", "is", "it", "just", "me", "morning", "my", "need", "never", "no",
    "not", "of", "online", "order", "ordered", "pay", "payment", "please", "prepaid", "reschedule",
    "return", "schedule", "send", "slot", "stop", "support", "talk", "the", "this", "to", "tomorrow",
    "today", "unsubscribe", "want", "was", "what", "when", "with", "yes", "yesterday",
}


class GeminiClientProtocol(Protocol):
    models: Any


def redact_for_gemini(message: str) -> str | None:
    """Return safe classification text, or None for protected extraction paths."""
    normalized = message.strip()
    lowered = normalized.lower()
    sensitive_markers = (
        "address", "flat", "house", "street", "road", "landmark",
        "pincode", "pin code", "awb", "my name", "phone", "mobile",
    )
    if re.search(r"\b\d{6}\b|\+?\d[\d\s-]{9,}\d", lowered) or any(marker in lowered for marker in sensitive_markers):
        return None
    safe = re.sub(r"\b\d{6,}\b", "[redacted-number]", normalized)
    safe = re.sub(r"https?://\S+|\S+@\S+", "[redacted-contact]", safe)
    safe = re.sub(
        r"\b[A-Za-z][A-Za-z'-]*\b",
        lambda match: match.group(0) if match.group(0).lower() in SAFE_WORDS else "[redacted-token]",
        safe,
    )
    return safe if safe else None


class GeminiIntentProvider:
    """Gemini provider with strict validation and deterministic fallback."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        timeout_seconds: float = 15.0,
        max_attempts: int = 2,
        client: GeminiClientProtocol | None = None,
        fallback: Any,
        today: date | None = None,
    ) -> None:
        self.api_key = api_key or os.getenv("GEMINI_API_KEY")
        self.model = model or os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
        self.timeout_seconds = timeout_seconds
        self.max_attempts = max(1, max_attempts)
        self.client = client
        self.fallback = fallback
        self.today = today
        self.stats = {
            # ``provider_calls`` is retained for compatibility, but it now
            # means requests whose invocation was actually reached. The more
            # specific fields below are the source of truth for diagnostics.
            "provider_calls": 0,
            "client_initialization_attempts": 0,
            "client_initialization_successes": 0,
            "request_attempts": 0,
            "responses_received": 0,
            "structured_classifications": 0,
            "fallbacks": 0,
            "validation_failures": 0,
            "provider_failures": 0,
            "safety_fallbacks": 0,
            "last_failure": None,
        }

    @staticmethod
    def _safe_exception_message(exc: Exception) -> str:
        """Keep diagnostics useful without exposing credentials or customer data."""
        message = str(exc)
        message = re.sub(r"(?i)(api[_ -]?key|authorization|bearer)[=: ]+\S+", r"\1=[redacted]", message)
        message = re.sub(r"\b\d{6}\b", "[redacted-number]", message)
        return message[:500]

    def _record_failure(self, *, stage: str, exc: Exception, request_invocation_reached: bool) -> None:
        self.stats["last_failure"] = {
            "stage": stage,
            "exception_type": type(exc).__name__,
            "message": self._safe_exception_message(exc),
            "request_invocation_reached": request_invocation_reached,
        }

    def _fallback(self, deterministic: AgentIntent, reason: str) -> AgentIntent:
        self.stats["fallbacks"] += 1
        if reason == "validation":
            self.stats["validation_failures"] += 1
        elif reason == "provider":
            self.stats["provider_failures"] += 1
        elif reason == "safety":
            self.stats["safety_fallbacks"] += 1
        return deterministic

    def _client(self) -> GeminiClientProtocol:
        if self.client is not None:
            return self.client
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured")
        from google import genai
        from google.genai import types

        return genai.Client(
            api_key=self.api_key,
            http_options=types.HttpOptions(
                timeout=int(self.timeout_seconds * 1000),
                retry_options=types.HttpRetryOptions(
                    attempts=self.max_attempts,
                    http_status_codes=[408, 429, 500, 502, 503, 504],
                ),
            ),
        )

    def _prompt(self, message: str) -> str:
        ref_date = self.today or datetime.now(IST).date()
        return (
            "Classify this delivery-support message and return only JSON matching the schema. "
            f"Today's date in Asia/Kolkata is {ref_date.isoformat()}. "
            "Resolve relative dates such as 'today', 'tomorrow', and 'day after tomorrow' using that date. "
            "Use existing intents and languages only. Never invent actions, payment success, or delivery confirmation. "
            "Address and pincode fields must be null; protected backend extraction handles them.\n"
            f"Customer message: {message}"
        )

    @staticmethod
    def _response_schema() -> dict[str, Any]:
        """Build Gemini's transport schema without weakening AgentIntent validation."""
        schema = AgentIntent.model_json_schema()

        def remove_unsupported_fields(value: Any) -> Any:
            if isinstance(value, dict):
                return {
                    key: remove_unsupported_fields(child)
                    for key, child in value.items()
                    if key != "additionalProperties"
                }
            if isinstance(value, list):
                return [remove_unsupported_fields(child) for child in value]
            return value

        return remove_unsupported_fields(schema)

    def classify(self, message: str) -> AgentIntent:
        deterministic = self.fallback.classify(message)
        if deterministic.intent in {Intent.OPT_OUT, Intent.REQUEST_HUMAN, Intent.ORDER_NOT_RECOGNIZED, Intent.UPDATE_ADDRESS}:
            return self._fallback(deterministic, "safety")
        safe_message = redact_for_gemini(message)
        if safe_message is None:
            return self._fallback(deterministic, "safety")
        self.stats["client_initialization_attempts"] += 1
        try:
            client = self._client()
            self.stats["client_initialization_successes"] += 1
        except Exception as exc:
            self._record_failure(stage="client_initialization", exc=exc, request_invocation_reached=False)
            return self._fallback(deterministic, "provider")

        try:
            from google.genai import types
            config = types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=self._response_schema(),
                temperature=0,
            )
        except ImportError:
            # Allows a dependency-free fake client in unit tests. The real
            # client path always uses the official SDK config type.
            config = {
                "response_mime_type": "application/json",
                "response_schema": self._response_schema(),
                "temperature": 0,
            }
        except Exception as exc:
            self._record_failure(stage="config_construction", exc=exc, request_invocation_reached=False)
            return self._fallback(deterministic, "provider")

        self.stats["request_attempts"] += 1
        self.stats["provider_calls"] += 1
        try:
            response = client.models.generate_content(
                model=self.model,
                contents=self._prompt(safe_message),
                config=config,
            )
            self.stats["responses_received"] += 1
        except Exception as exc:
            self._record_failure(stage="request_invocation", exc=exc, request_invocation_reached=True)
            return self._fallback(deterministic, "provider")

        try:
            raw_text = getattr(response, "text", None)
            if not isinstance(raw_text, str) or not raw_text.strip():
                raise ValueError("Gemini returned no structured text")
            parsed = AgentIntent.model_validate_json(raw_text)
            if parsed.extracted_entities.address is not None or parsed.extracted_entities.pincode is not None:
                raise ValueError("Gemini returned protected address fields")
            if parsed.intent == Intent.RESCHEDULE_DELIVERY and deterministic.intent == Intent.RESCHEDULE_DELIVERY:
                det_entities = deterministic.extracted_entities
                if parsed.extracted_entities.requested_delivery_date is None and det_entities.requested_delivery_date is not None:
                    parsed.extracted_entities.requested_delivery_date = det_entities.requested_delivery_date
                if parsed.extracted_entities.requested_time_slot is None and det_entities.requested_time_slot is not None:
                    parsed.extracted_entities.requested_time_slot = det_entities.requested_time_slot
            self.stats["structured_classifications"] += 1
            return parsed
        except ValueError as exc:
            self._record_failure(stage="response_validation", exc=exc, request_invocation_reached=True)
            return self._fallback(deterministic, "validation")
        except Exception as exc:
            self._record_failure(stage="response_validation", exc=exc, request_invocation_reached=True)
            return self._fallback(deterministic, "validation")
