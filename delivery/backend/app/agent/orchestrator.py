from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import re
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.agent.gemini import GeminiIntentProvider
from app.agent.policy import PolicyEngine
from app.agent.schemas import AddressComponents, AgentDecision, AgentIntent, DecisionType, ExtractedEntities, Intent, Language, is_placeholder_text
from app.agent.state import customer_is_opted_out, load_state, save_state, authorize_automated_reply, record_customer_optout
from app.models import Conversation
from app.services.shipment_lookup import format_shipment_status_response, get_shipment_status


class IntentProvider(Protocol):
    def classify(self, message: str) -> AgentIntent: ...


def detect_language(message: str) -> Language:
    if re.search(r"[\u0B80-\u0BFF]", message):
        return Language.TA
    if re.search(r"[\u0900-\u097F]", message):
        return Language.HI
    if any(word in message.lower().split() for word in ("mujhe", "ghar", "parso", "kal", "haan", "nahi")):
        return Language.HINGLISH
    return Language.EN


class DeterministicMockIntentProvider:
    def __init__(self, *, today: date | None = None) -> None:
        self.today = today

    def _today(self) -> date:
        return self.today or datetime.now(ZoneInfo("Asia/Kolkata")).date()

    def classify(self, message: str) -> AgentIntent:
        normalized = message.strip().lower()
        language = detect_language(message)
        if (
            "unsubscribe me" in normalized
            or re.search(r"\bstop\s+(?:messaging|contacting|texting)\b", normalized) is not None
            or re.search(r"\b(?:don['’]?t|dont)\s+(?:contact|message|text)\b", normalized) is not None
        ):
            return AgentIntent(intent=Intent.OPT_OUT, language=language, confidence=1.0)
        if normalized in {"stop", "unsubscribe", "ಬೇಡ", "remove me"} or normalized.startswith("stop ") or "do not message" in normalized or "do not contact" in normalized or "no more messages" in normalized:
            intent = Intent.OPT_OUT
        elif any(
            phrase in normalized
            for phrase in (
                "speak to a human", "talk to a human", "customer support", "talk to an agent",
                "mujhe customer care", "kisi person",
                "cricket", "match", "jeeta", "score", "மேட்ச்", "मैच", "कौन जीता",
            )
        ):
            intent = Intent.REQUEST_HUMAN
        elif any(
            phrase in normalized
            for phrase in (
                "useless idiot", "idiots", "pagal ho kya", "baar baar message",
                "बेकार हो", "परेशान मत करो", "பயனற்றவர்கள்", "தொல்லை செய்யாதீர்கள்",
                "abuse", "stop wasting my time",
            )
        ):
            intent = Intent.ABUSIVE_MESSAGE
        elif any(
            phrase in normalized
            for phrase in (
                "not my order", "never ordered", "did not order", "didn't order", "didn't place", "don't want it", "cancel it",
                "order hi nahi kiya", "cancel karo", "wapas bhej", "nahi chahiye",
                "ऑर्डर नहीं", "वापस ले जाइए", "अब नहीं चाहिए", "रद्द",
                "ஆர்டர் செய்யவில்லை", "ரத்து செய்யுங்கள்", "வேண்டாம்",
            )
        ):
            intent = Intent.ORDER_NOT_RECOGNIZED
        elif normalized in {"yes", "yes i did", "i did", "correct", "haan", "haan sahi hai", "yes, correct", "confirm", "confirmed", "ok", "okay", "हाँ", "ஆம்"}:
            return AgentIntent(
                intent=Intent.ORDER_NOT_RECOGNIZED,
                language=language,
                confidence=1.0,
                extracted_entities=ExtractedEntities(order_confirmation="yes"),
            )
        elif normalized in {"no", "no i did not", "i did not", "i didn't", "not mine", "nahi", "na", "nah", "नहीं", "मैंने नहीं किया", "இல்லை"}:
            return AgentIntent(
                intent=Intent.ORDER_NOT_RECOGNIZED,
                language=language,
                confidence=1.0,
                extracted_entities=ExtractedEntities(order_confirmation="no"),
            )
        elif any(
            phrase in normalized
            for phrase in (
                "where is my order", "where is my shipment", "where is my delivery", "where is the order",
                "track my order", "track order", "track shipment", "tracking",
                "delivery status", "order status", "shipment status", "what happened to my",
                "when will it arrive", "has it been dispatched", "dispatched",
                "show me", "status", "kahan hai", "kaha hai", "mera order", "order kahan",
                "कहाँ है", "मेरा ऑर्डर", "स्टेटस", "எங்கே",
            )
        ):
            return AgentIntent(
                intent=Intent.DELIVERY_STATUS_QUERY,
                language=language,
                confidence=1.0,
            )
        elif any(
            word in normalized
            for word in (
                "address", "pincode", "pin code", "galat hai", "flat ", "sector ",
                "पता", "पिनकोड", "முகவரி", "பின்கோடு",
            )
        ):
            pin_match = re.search(r"(?:pincode|pin code|pin|पिनकोड|பின்கோடு)\s*[:\-]?\s*(\d{6})", normalized)
            if not pin_match:
                pin_match = re.search(r"\b(\d{6})\b", normalized)
            address_match = re.search(
                r"(?:address\s*(?:is|wrong|galat hai|:)?\.?\s*|it is\s*|पता\s*(?:गलत है)?[।.\s]*|முகவரி\s*(?:தவறு)?[.\s]*)(.*?)(?:,?\s*(?:pincode|pin code|pin|पिनकोड|பின்கோடு)\b|$)",
                normalized,
            )
            address_text = address_match.group(1).strip(" ,.!?।") if address_match else None
            if is_placeholder_text(address_text):
                address_text = None
            address = None
            if address_text:
                parts = [part.strip() for part in address_text.split(",") if part.strip()]
                address = AddressComponents(
                    line1=parts[0] if parts else address_text,
                    landmark=parts[1] if len(parts) > 2 else None,
                    city=parts[-1] if len(parts) > 1 else None,
                )
            return AgentIntent(
                intent=Intent.UPDATE_ADDRESS,
                language=language,
                confidence=1.0,
                extracted_entities=ExtractedEntities(address=address, pincode=pin_match.group(1) if pin_match else None),
            )
        elif any(
            phrase in normalized
            for phrase in (
                "prepaid", "pay online", "pay digitally", "online payment", "upi",
                "ऑनलाइन भुगतान", "ऑनलाइन", "ஆன்லைனில்", "செலுத்தலாமா",
            )
        ):
            return AgentIntent(
                intent=Intent.SWITCH_TO_PREPAID,
                language=language,
                confidence=1.0,
                extracted_entities=ExtractedEntities(payment_preference="prepaid"),
            )
        elif (
            any(
                word in normalized
                for word in (
                    "reschedule", "reattempt", "re-attempt", "deliver",
                    "tomorrow", "day after tomorrow", "today",
                    "parso", "kal", "subah", "dopahar", "shaam", "theek hai",
                    "morning", "afternoon", "evening",
                    "कल", "परसों", "सुबह", "दोपहर", "शाम",
                    "நாளை", "மறுநாள்", "காலை", "மதியம்", "மாலை",
                )
            )
            or re.search(r"\b20\d{2}-\d{2}-\d{2}\b", normalized) is not None
        ):
            today = self._today()
            date_value = None
            explicit_date = re.search(r"\b20\d{2}-\d{2}-\d{2}\b", normalized)
            if explicit_date:
                try:
                    date_value = datetime.strptime(explicit_date.group(), "%Y-%m-%d").date()
                except ValueError:
                    date_value = None
            elif any(w in normalized for w in ("day after tomorrow", "parso", "परसों", "மறுநாள்")):
                date_value = today + timedelta(days=2)
            elif any(w in normalized for w in ("tomorrow", "kal", "कल", "நாளை")):
                date_value = today + timedelta(days=1)
            elif any(w in normalized for w in ("today", "आज", "இன்று")):
                date_value = today
            slot = None
            if any(w in normalized for w in ("morning", "subah", "सुबह", "காலை")):
                slot = "morning"
            elif any(w in normalized for w in ("afternoon", "dopahar", "दोपहर", "மதியம்")):
                slot = "afternoon"
            elif any(w in normalized for w in ("evening", "shaam", "शाम", "மாலை")):
                slot = "evening"
            return AgentIntent(
                intent=Intent.RESCHEDULE_DELIVERY,
                language=language,
                confidence=1.0,
                extracted_entities=ExtractedEntities(
                    requested_delivery_date=date_value,
                    requested_time_slot=slot,
                ),
            )
        else:
            intent = Intent.AMBIGUOUS
        return AgentIntent(intent=intent, language=language, confidence=1.0, clarification_reason="Could you tell me what you would like help with?")


@dataclass
class AgentOrchestrator:
    db: Session
    intent_provider: IntentProvider
    policy: PolicyEngine
    tms_adapter: object | None = None

    def process(self, conversation_id: int, message: str, customer_phone_hmac: str | None = None) -> AgentDecision:
        """Classify and apply policy in the caller-owned transaction.

        The provider is deterministic and local at this stage. The caller is
        responsible for the transaction boundary and must lock/re-read the
        conversation before calling this method when concurrent processing is
        possible.
        """
        conversation = self.db.query(Conversation).filter(Conversation.id == conversation_id).one()
        state = load_state(conversation)
        if customer_phone_hmac and customer_is_opted_out(self.db, customer_phone_hmac):
            return AgentDecision(decision_type=DecisionType.NO_ACTION, reason_code="customer_opted_out", automated_message_permitted=False)
        if not state.automated_processing_allowed:
            return AgentDecision(decision_type=DecisionType.NO_ACTION, reason_code="automated_processing_blocked", automated_message_permitted=False)
        intent = self.intent_provider.classify(message)
        if intent.intent == Intent.OPT_OUT and not customer_phone_hmac:
            raise ValueError("customer_phone_hmac is required to persist STOP opt-out")
        conversation = self.db.query(Conversation).filter(Conversation.id == conversation_id).with_for_update().one()
        state = load_state(conversation)
        if not state.automated_processing_allowed:
            return AgentDecision(decision_type=DecisionType.NO_ACTION, reason_code="automated_processing_blocked", automated_message_permitted=False)
        decision = self.policy.decide(intent, state)
        decision.intent = intent.intent
        if intent.intent == Intent.DELIVERY_STATUS_QUERY and decision.automated_message_permitted:
            snapshot = get_shipment_status(conversation_id, self.db, tms_adapter=self.tms_adapter)
            decision = AgentDecision(
                decision_type=DecisionType.NO_ACTION,
                intent=Intent.DELIVERY_STATUS_QUERY,
                customer_response=format_shipment_status_response(snapshot),
                reason_code="shipment_status_retrieved" if snapshot.found else "shipment_status_unavailable",
                automated_message_permitted=True,
            )
        if decision.decision_type.value == "opt_out" and customer_phone_hmac:
            record_customer_optout(self.db, customer_phone_hmac)
        save_state(conversation, state)
        self.db.flush()
        if decision.automated_message_permitted:
            authorize_automated_reply(self.db, conversation_id)
        return decision
