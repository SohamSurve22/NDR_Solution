from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.orm import Session

from app.agent.policy import PolicyEngine
from app.agent.schemas import AgentDecision, AgentIntent, DecisionType, Intent, Language
from app.agent.state import customer_is_opted_out, load_state, save_state, authorize_automated_reply, record_customer_optout
from app.models import Conversation


class IntentProvider(Protocol):
    def classify(self, message: str) -> AgentIntent: ...


class DeterministicMockIntentProvider:
    def classify(self, message: str) -> AgentIntent:
        normalized = message.strip().lower()
        if normalized in {"stop", "unsubscribe", "ಬೇಡ", "remove me"} or normalized.startswith("stop ") or "do not message" in normalized or "do not contact" in normalized or "no more messages" in normalized:
            intent = Intent.OPT_OUT
        elif any(phrase in normalized for phrase in ("speak to a human", "customer support", "talk to an agent", "mujhe customer care", "kisi person")):
            intent = Intent.REQUEST_HUMAN
        elif "not my order" in normalized or "never ordered" in normalized:
            intent = Intent.ORDER_NOT_RECOGNIZED
        elif "abuse" in normalized:
            intent = Intent.ABUSIVE_MESSAGE
        else:
            intent = Intent.AMBIGUOUS
        return AgentIntent(intent=intent, language=Language.EN, confidence=1.0, clarification_reason="Could you tell me what you would like help with?")


@dataclass
class AgentOrchestrator:
    db: Session
    intent_provider: IntentProvider
    policy: PolicyEngine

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
        if decision.decision_type.value == "opt_out" and customer_phone_hmac:
            record_customer_optout(self.db, customer_phone_hmac)
        save_state(conversation, state)
        self.db.flush()
        if decision.automated_message_permitted:
            authorize_automated_reply(self.db, conversation_id)
        return decision
