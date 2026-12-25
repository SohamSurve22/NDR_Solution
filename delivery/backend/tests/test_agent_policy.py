from datetime import date, datetime, timedelta, timezone

from app.agent.policy import PolicyEngine
from app.agent.schemas import AgentIntent, ExtractedEntities, Intent, Language
from app.agent.state import ConversationState, ConversationStatus, ResolutionStatus


def make_intent(kind, **entities):
    return AgentIntent(intent=kind, language=Language.EN, confidence=1.0, extracted_entities=ExtractedEntities(**entities))


def test_stop_has_priority():
    state = ConversationState()
    decision = PolicyEngine(today=date(2026, 12, 24)).decide(make_intent(Intent.OPT_OUT), state)
    assert decision.decision_type.value == "opt_out"
    assert state.resolution_status is ResolutionStatus.OPTED_OUT
    assert not state.automated_reply_allowed


def test_human_request_triggers_takeover():
    state = ConversationState()
    decision = PolicyEngine(today=date(2026, 12, 24)).decide(make_intent(Intent.REQUEST_HUMAN), state)
    assert decision.reason_code == "customer_requested"
    assert state.conversation_status is ConversationStatus.HUMAN_TAKEOVER


def test_valid_reschedule_and_date_rules():
    policy = PolicyEngine(today=date(2026, 12, 24))
    valid = make_intent(Intent.RESCHEDULE_DELIVERY, requested_delivery_date=date(2026, 12, 26), requested_time_slot="evening")
    assert policy.decide(valid, ConversationState()).decision_type.value == "execute_action"
    sunday = make_intent(Intent.RESCHEDULE_DELIVERY, requested_delivery_date=date(2026, 12, 27), requested_time_slot="morning")
    assert policy.decide(sunday, ConversationState()).reason_code == "sunday_not_allowed"
    late = make_intent(Intent.RESCHEDULE_DELIVERY, requested_delivery_date=date(2026, 12, 28), requested_time_slot="morning")
    assert policy.decide(late, ConversationState()).reason_code == "invalid_date"


def test_missing_reschedule_fields_clarify():
    policy = PolicyEngine(today=date(2026, 12, 24))
    assert policy.decide(make_intent(Intent.RESCHEDULE_DELIVERY), ConversationState()).reason_code == "missing_date"
    assert policy.decide(make_intent(Intent.RESCHEDULE_DELIVERY, requested_delivery_date=date(2026, 12, 25)), ConversationState()).reason_code == "missing_time_slot"


def test_address_requires_pincode():
    policy = PolicyEngine(today=date(2026, 12, 24))
    assert policy.decide(make_intent(Intent.UPDATE_ADDRESS, address={"line1": "1 Main", "city": "Pune"}), ConversationState()).reason_code == "address_or_pincode_missing"
    state = ConversationState()
    decision = policy.decide(make_intent(Intent.UPDATE_ADDRESS, address={"line1": "1 Main", "city": "Pune"}, pincode="411001"), state)
    assert decision.action_payload.action == "validate_address"
    assert state.resolution_status is ResolutionStatus.ADDRESS_VALIDATION_PENDING


def test_prepaid_never_fakes_payment_link():
    decision = PolicyEngine(today=date(2026, 12, 24)).decide(make_intent(Intent.SWITCH_TO_PREPAID), ConversationState())
    assert "http" not in decision.customer_response
    assert decision.reason_code == "payment_link_required"


def test_order_not_recognized_requires_explicit_confirmation():
    policy = PolicyEngine(today=date(2026, 12, 24))
    state = ConversationState()
    first = policy.decide(make_intent(Intent.ORDER_NOT_RECOGNIZED), state)
    assert first.decision_type.value == "ask_clarification"
    ambiguous = policy.decide(make_intent(Intent.ORDER_NOT_RECOGNIZED, order_confirmation="ambiguous"), state)
    assert ambiguous.action_payload is None
    affirmative = policy.decide(make_intent(Intent.ORDER_NOT_RECOGNIZED, order_confirmation="yes"), state)
    assert affirmative.reason_code == "order_confirmed"
    assert state.pending_action is None


def test_order_not_recognized_explicit_negative_leads_to_rto():
    policy = PolicyEngine(today=date(2026, 12, 24))
    state = ConversationState()
    policy.decide(make_intent(Intent.ORDER_NOT_RECOGNIZED), state)
    decision = policy.decide(make_intent(Intent.ORDER_NOT_RECOGNIZED, order_confirmation="no"), state)
    assert decision.action_payload.action == "rto"


def test_abuse_closes_without_escalation():
    state = ConversationState()
    decision = PolicyEngine(today=date(2026, 12, 24)).decide(make_intent(Intent.ABUSIVE_MESSAGE), state)
    assert decision.decision_type.value == "close_conversation"
    assert state.conversation_status is ConversationStatus.CLOSED


def test_one_reminder_then_escalation():
    policy = PolicyEngine(today=date(2026, 12, 24))
    state = ConversationState()
    first = policy.reminder(state, now=datetime(2026, 12, 24, tzinfo=timezone.utc), response_window=timedelta(hours=1))
    assert first.reason_code == "single_reminder"
    assert not state.reminder_sent
    from app.agent.state import accept_reminder
    accept_reminder(state, first.response_deadline, datetime(2026, 12, 24, tzinfo=timezone.utc))
    expired = policy.reminder(state, now=datetime(2026, 12, 24, 2, tzinfo=timezone.utc))
    assert expired.reason_code == "response_window_expired"


def test_two_clarifications_escalate():
    policy = PolicyEngine(today=date(2026, 12, 24))
    state = ConversationState(clarification_attempts=2)
    decision = policy.decide(make_intent(Intent.AMBIGUOUS), state)
    assert decision.reason_code == "repeated_ambiguity"
    assert state.conversation_status is ConversationStatus.HUMAN_TAKEOVER
