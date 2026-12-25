from datetime import date

from app.agent.orchestrator import DeterministicMockIntentProvider
from app.agent.policy import PolicyEngine
from app.agent.schemas import Intent
from app.agent.state import ConversationState


def test_mock_provider_recognizes_stop_and_human_phrases():
    provider = DeterministicMockIntentProvider()
    assert provider.classify("STOP").intent is Intent.OPT_OUT
    assert provider.classify("Mujhe customer care se baat karni hai").intent is Intent.REQUEST_HUMAN


def test_policy_never_executes_unsupported_action():
    provider = DeterministicMockIntentProvider()
    intent = provider.classify("please do something unusual")
    decision = PolicyEngine(today=date(2026, 12, 24)).decide(intent, ConversationState())
    assert decision.decision_type.value == "ask_clarification"
    assert decision.action_payload is None
