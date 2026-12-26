from datetime import date, datetime, timedelta, timezone

from app.agent.policy import PolicyEngine
from app.agent.orchestrator import DeterministicMockIntentProvider
from app.agent.schemas import ActionPayload, AgentIntent, ExtractedEntities, Intent, Language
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
    state = ConversationState()
    valid = make_intent(Intent.RESCHEDULE_DELIVERY, requested_delivery_date=date(2026, 12, 26), requested_time_slot="evening")
    confirm_prompt = policy.decide(valid, state)
    assert confirm_prompt.decision_type.value == "ask_clarification"
    assert confirm_prompt.reason_code == "reschedule_confirmation"
    confirmed = policy.decide(make_intent(Intent.ORDER_NOT_RECOGNIZED, order_confirmation="yes"), state)
    assert confirmed.decision_type.value == "execute_action"
    assert confirmed.action_payload.requested_delivery_date == date(2026, 12, 26)
    assert confirmed.action_payload.requested_time_slot.value == "evening"
    sunday = make_intent(Intent.RESCHEDULE_DELIVERY, requested_delivery_date=date(2026, 12, 27), requested_time_slot="morning")
    assert policy.decide(sunday, ConversationState()).reason_code == "sunday_not_allowed"
    late = make_intent(Intent.RESCHEDULE_DELIVERY, requested_delivery_date=date(2026, 12, 28), requested_time_slot="morning")
    assert policy.decide(late, ConversationState()).reason_code == "invalid_date"


def test_reschedule_clarification_loop_and_frozen_clock_scenarios():
    # Use a frozen non-Sunday application date (Thursday 2026-12-24):
    # tomorrow=2026-12-25 (Fri), day after tomorrow=2026-12-26 (Sat), Sunday=2026-12-27.
    frozen_today = date(2026, 12, 24)
    provider = DeterministicMockIntentProvider(today=frozen_today)
    policy = PolicyEngine(today=frozen_today)

    # 1. "Reschedule to tomorrow evening." -> asks confirmation directly (no date loop!)
    state = ConversationState()
    d1 = policy.decide(provider.classify("Reschedule to tomorrow evening."), state)
    assert d1.reason_code == "reschedule_confirmation"
    assert "2026-12-25" in d1.customer_response and "evening" in d1.customer_response

    # 2. "Reschedule to tomorrow evening." followed by "yes" -> execute_action once
    d2 = policy.decide(provider.classify("yes"), state)
    assert d2.decision_type.value == "execute_action"
    assert d2.action_payload.requested_delivery_date == date(2026, 12, 25)
    assert d2.action_payload.requested_time_slot.value == "evening"

    # 3. Duplicate "yes" after confirmation does NOT produce a second execute_action
    d3 = policy.decide(provider.classify("yes"), state)
    assert d3.decision_type.value != "execute_action"

    # 4. "Reschedule tomorrow." followed by "evening" -> merges date + slot
    s_split = ConversationState()
    r1 = policy.decide(provider.classify("Reschedule tomorrow."), s_split)
    assert r1.reason_code == "missing_time_slot"
    assert s_split.pending_action["requested_delivery_date"] == "2026-12-25"
    r2 = policy.decide(provider.classify("evening"), s_split)
    assert r2.reason_code == "reschedule_confirmation"
    assert "2026-12-25" in r2.customer_response and "evening" in r2.customer_response

    # 5. Slot already known, date missing -> "tomorrow" fills date and keeps slot
    s_slot_first = ConversationState()
    t1 = policy.decide(provider.classify("Reschedule evening."), s_slot_first)
    assert t1.reason_code == "missing_date"
    assert s_slot_first.pending_action["requested_time_slot"] == "evening"
    t2 = policy.decide(provider.classify("tomorrow"), s_slot_first)
    assert t2.reason_code == "reschedule_confirmation"
    assert "2026-12-25" in t2.customer_response and "evening" in t2.customer_response

    # 6. Invalid date (> 3 days ahead) rejected, preserves slot
    s_bad = ConversationState()
    b1 = policy.decide(provider.classify("Reschedule to 2027-01-10 evening"), s_bad)
    assert b1.reason_code == "invalid_date"
    assert s_bad.pending_action["requested_delivery_date"] is None
    assert s_bad.pending_action["requested_time_slot"] == "evening"

    # 7. Sunday exclusion (2026-12-27 is Sunday) rejected, preserves slot
    s_sun = ConversationState()
    u1 = policy.decide(provider.classify("Reschedule to 2026-12-27 morning"), s_sun)
    assert u1.reason_code == "sunday_not_allowed"
    assert s_sun.pending_action["requested_delivery_date"] is None
    assert s_sun.pending_action["requested_time_slot"] == "morning"

    # 8. Exact reproduction on 2026-12-26: "tomorrow" resolves to 2026-12-27 (Sunday) and explains it clearly!
    p26 = DeterministicMockIntentProvider(today=date(2026, 12, 26))
    pol26 = PolicyEngine(today=date(2026, 12, 26))
    s26 = ConversationState()
    assert p26.classify("Please reschedule my delivery to tomorrow evening").extracted_entities.requested_delivery_date == date(2026, 12, 27)
    r26 = pol26.decide(p26.classify("Please reschedule my delivery to tomorrow evening"), s26)
    assert r26.reason_code == "sunday_not_allowed"
    assert "Sunday" in r26.customer_response
    r26b = pol26.decide(p26.classify("tomorrow"), s26)
    assert r26b.reason_code == "sunday_not_allowed"
    assert "Sunday" in r26b.customer_response
    r26c = pol26.decide(p26.classify("day after tomorrow"), s26)
    assert r26c.reason_code == "reschedule_confirmation"
    assert "2026-12-28" in r26c.customer_response and "evening" in r26c.customer_response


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


def test_placeholder_or_missing_address_only_requests_clarification():
    intent = DeterministicMockIntentProvider().classify("I want to change my delivery address.")

    decision = PolicyEngine(today=date(2026, 12, 24)).decide(intent, ConversationState())

    assert decision.reason_code == "address_or_pincode_missing"
    assert decision.action_payload is None


def test_placeholder_address_cannot_create_tms_action_payload():
    import pytest

    with pytest.raises(ValueError):
        ActionPayload(action="validate_address", address={"line1": ".", "city": "Pune"}, pincode="411001")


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
