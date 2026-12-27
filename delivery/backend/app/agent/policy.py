from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.agent.schemas import ActionPayload, AgentDecision, AgentIntent, DecisionType, DeliverySlot, Intent
from app.agent.state import ConversationState, ResolutionStatus, TakeoverReason

IST = ZoneInfo("Asia/Kolkata")


class PolicyEngine:
    def __init__(self, today: date | None = None):
        self.today = today

    def _today(self) -> date:
        return self.today or datetime.now(IST).date()

    def decide(self, intent: AgentIntent, state: ConversationState, shipment_context: dict[str, Any] | None = None) -> AgentDecision:
        if intent.intent == Intent.OPT_OUT:
            state.resolution_status = ResolutionStatus.OPTED_OUT
            state.conversation_status = state.conversation_status.CLOSED
            return AgentDecision(decision_type=DecisionType.OPT_OUT, customer_response="You have been opted out of delivery updates.", reason_code="opt_out", automated_message_permitted=False)
        if state.resolution_status == ResolutionStatus.OPTED_OUT or state.conversation_status.value in {"closed", "human_takeover"}:
            return AgentDecision(decision_type=DecisionType.NO_ACTION, reason_code="automated_processing_blocked", automated_message_permitted=False)
        if intent.intent == Intent.REQUEST_HUMAN:
            state.conversation_status = state.conversation_status.HUMAN_TAKEOVER
            state.takeover_reason = TakeoverReason.CUSTOMER_REQUESTED
            state.takeover_at = datetime.now(timezone.utc)
            return AgentDecision(decision_type=DecisionType.ESCALATE_TO_HUMAN, customer_response="I will connect this conversation to our support team.", reason_code="customer_requested", automated_message_permitted=False)
        if state.pending_action and state.pending_action.get("action") == "reschedule_confirmation":
            confirmation = intent.extracted_entities.order_confirmation
            if confirmation == "yes":
                saved_date = state.pending_action.get("requested_delivery_date")
                saved_slot = state.pending_action.get("requested_time_slot")
                if saved_date and saved_slot:
                    try:
                        parsed_date = date.fromisoformat(saved_date)
                        parsed_slot = DeliverySlot(saved_slot)
                    except ValueError:
                        state.pending_action = None
                        return self._clarify(state, "Could you share your preferred delivery date and slot again?", "missing_date")
                    payload = ActionPayload(
                        action="reschedule_delivery",
                        requested_delivery_date=parsed_date,
                        requested_time_slot=parsed_slot,
                    )
                    state.resolution_status = ResolutionStatus.ACTION_PENDING
                    state.pending_action = {**payload.model_dump(mode="json"), "status": "executing"}
                    return AgentDecision(
                        decision_type=DecisionType.EXECUTE_ACTION,
                        action_payload=payload,
                        customer_response="Thank you for confirming. I am submitting your reschedule request now.",
                        reason_code="reschedule_pending_tms",
                        automated_message_permitted=True,
                    )
            elif confirmation == "no":
                state.pending_action = None
                return self._clarify(
                    state,
                    "No problem. Please share a different delivery date (today to 3 days ahead, excluding Sunday) and slot (morning, afternoon, or evening).",
                    "reschedule_cancelled",
                )
        if intent.intent in {Intent.AMBIGUOUS, Intent.UNKNOWN} or intent.requires_clarification:
            if state.clarification_attempts >= 2:
                state.conversation_status = state.conversation_status.HUMAN_TAKEOVER
                state.takeover_reason = TakeoverReason.REPEATED_AMBIGUITY
                state.takeover_at = datetime.now(timezone.utc)
                return AgentDecision(decision_type=DecisionType.ESCALATE_TO_HUMAN, customer_response="I am connecting you to our support team for help.", reason_code="repeated_ambiguity", automated_message_permitted=False)
            return self._clarify(state, intent.clarification_reason or "Could you tell me what you would like help with?", "clarification_required")
        if intent.intent == Intent.RESCHEDULE_DELIVERY:
            e = intent.extracted_entities
            draft = state.pending_action if (
                state.pending_action
                and state.pending_action.get("action") in {"reschedule_delivery_draft", "reschedule_confirmation"}
            ) else {}
            merged_date = e.requested_delivery_date
            if merged_date is None and draft.get("requested_delivery_date"):
                try:
                    merged_date = date.fromisoformat(str(draft["requested_delivery_date"]))
                except ValueError:
                    merged_date = None
            merged_slot = e.requested_time_slot
            if merged_slot is None and draft.get("requested_time_slot"):
                try:
                    merged_slot = DeliverySlot(str(draft["requested_time_slot"]))
                except ValueError:
                    merged_slot = None

            if merged_date is not None:
                if merged_date < self._today() or merged_date > self._today() + timedelta(days=3):
                    state.pending_action = {
                        "action": "reschedule_delivery_draft",
                        "status": "pending",
                        "requested_delivery_date": None,
                        "requested_time_slot": merged_slot.value if merged_slot else None,
                    }
                    return self._clarify(
                        state,
                        "Please choose a date from today through the next three days (excluding Sunday).",
                        "invalid_date",
                    )
                if merged_date.weekday() == 6:
                    state.pending_action = {
                        "action": "reschedule_delivery_draft",
                        "status": "pending",
                        "requested_delivery_date": None,
                        "requested_time_slot": merged_slot.value if merged_slot else None,
                    }
                    return self._clarify(
                        state,
                        "Sunday delivery is unavailable. Please choose another date from today through the next three days.",
                        "sunday_not_allowed",
                    )

            if merged_date is None:
                state.pending_action = {
                    "action": "reschedule_delivery_draft",
                    "status": "pending",
                    "requested_delivery_date": None,
                    "requested_time_slot": merged_slot.value if merged_slot else None,
                }
                return self._clarify(state, "What delivery date would you prefer (within the next three days)?", "missing_date")
            if merged_slot is None:
                state.pending_action = {
                    "action": "reschedule_delivery_draft",
                    "status": "pending",
                    "requested_delivery_date": merged_date.isoformat(),
                    "requested_time_slot": None,
                }
                return self._clarify(state, "Which slot works for you: morning, afternoon, or evening?", "missing_time_slot")

            state.pending_action = {
                "action": "reschedule_confirmation",
                "status": "pending",
                "requested_delivery_date": merged_date.isoformat(),
                "requested_time_slot": merged_slot.value,
            }
            return self._clarify(
                state,
                f"Please confirm rescheduling your delivery to {merged_date.isoformat()} ({merged_slot.value}). Reply yes to confirm or no to change it.",
                "reschedule_confirmation",
            )
        if intent.intent == Intent.UPDATE_ADDRESS:
            e = intent.extracted_entities
            if e.address is None or e.pincode is None:
                return self._clarify(state, "Please share your complete address and six-digit pincode.", "address_or_pincode_missing")
            payload = ActionPayload(action="validate_address", address=e.address, pincode=e.pincode)
            state.resolution_status = ResolutionStatus.ADDRESS_VALIDATION_PENDING
            state.pending_action = payload.model_dump(mode="json")
            return AgentDecision(decision_type=DecisionType.EXECUTE_ACTION, action_payload=payload, customer_response="I have recorded the address for serviceability validation.", reason_code="address_pending_serviceability", automated_message_permitted=True)
        if intent.intent == Intent.SWITCH_TO_PREPAID:
            payload = ActionPayload(action="switch_to_prepaid", payment_preference="prepaid")
            state.resolution_status = ResolutionStatus.ACTION_PENDING
            state.pending_action = payload.model_dump(mode="json")
            return AgentDecision(
                decision_type=DecisionType.EXECUTE_ACTION,
                action_payload=payload,
                customer_response="I will prepare a secure payment link for this delivery.",
                reason_code="payment_link_required",
                automated_message_permitted=True,
            )
        if intent.intent == Intent.ORDER_NOT_RECOGNIZED:
            confirmation = intent.extracted_entities.order_confirmation
            if state.pending_action and state.pending_action.get("action") == "order_not_recognized_confirmation":
                if confirmation == "no" or confirmation is None:
                    payload = ActionPayload(action="rto", confirmation="yes")
                    state.resolution_status = ResolutionStatus.ACTION_PENDING
                    state.pending_action = payload.model_dump(mode="json")
                    return AgentDecision(decision_type=DecisionType.EXECUTE_ACTION, action_payload=payload, customer_response="I will send this order back for review.", reason_code="order_not_recognized_rto", automated_message_permitted=True)
                if confirmation == "yes":
                    state.pending_action = None
                    return AgentDecision(decision_type=DecisionType.NO_ACTION, customer_response="Thank you for confirming. We will continue helping with this delivery.", reason_code="order_confirmed", automated_message_permitted=True)
                return self._clarify(state, "Please confirm whether you placed this order: yes or no.", "order_confirmation_ambiguous")
            state.pending_action = {"action": "order_not_recognized_confirmation", "status": "pending"}
            return self._clarify(state, "Did you place this order? Please confirm yes or no.", "order_not_recognized_confirmation")
        if intent.intent == Intent.ABUSIVE_MESSAGE:
            state.conversation_status = state.conversation_status.CLOSED
            return AgentDecision(decision_type=DecisionType.CLOSE_CONVERSATION, customer_response="I am sorry this has been frustrating. We will close this conversation now.", reason_code="abusive_message", automated_message_permitted=True)
        if intent.intent == Intent.DELIVERY_STATUS_QUERY:
            return AgentDecision(decision_type=DecisionType.NO_ACTION, customer_response="I will check the latest delivery status for you.", reason_code="status_query_pending_tms", automated_message_permitted=True)
        return AgentDecision(decision_type=DecisionType.ESCALATE_TO_HUMAN, customer_response="I am connecting you to our support team for help.", reason_code="unsupported_request", automated_message_permitted=False)

    @staticmethod
    def _clarify(state: ConversationState, text: str, reason: str) -> AgentDecision:
        state.clarification_request = text
        state.conversation_status = state.conversation_status.AWAITING_CUSTOMER
        return AgentDecision(decision_type=DecisionType.ASK_CLARIFICATION, customer_response=text, reason_code=reason, automated_message_permitted=True)

    @staticmethod
    def external_operation_failed(state: ConversationState, reason: str = "tms_failure") -> AgentDecision:
        state.conversation_status = state.conversation_status.HUMAN_TAKEOVER
        state.takeover_reason = TakeoverReason.TMS_FAILURE
        state.takeover_at = datetime.now(timezone.utc)
        return AgentDecision(decision_type=DecisionType.ESCALATE_TO_HUMAN, customer_response="I am connecting you to our support team to complete this request.", reason_code=reason, automated_message_permitted=False)

    def reminder(self, state: ConversationState, now: datetime | None = None, response_window: timedelta = timedelta(hours=24)) -> AgentDecision:
        now = now or datetime.now(timezone.utc)
        if state.reminder_accepted_at is not None and state.reminder_deadline is not None and now >= state.reminder_deadline:
            state.conversation_status = state.conversation_status.HUMAN_TAKEOVER
            state.takeover_reason = TakeoverReason.REPEATED_AMBIGUITY
            state.takeover_at = now
            return AgentDecision(decision_type=DecisionType.ESCALATE_TO_HUMAN, customer_response="I am connecting you to our support team for help.", reason_code="response_window_expired", automated_message_permitted=False)
        if state.reminder_accepted_at is not None:
            return AgentDecision(decision_type=DecisionType.NO_ACTION, reason_code="reminder_already_accepted", automated_message_permitted=False)
        return AgentDecision(decision_type=DecisionType.ASK_CLARIFICATION, customer_response="Just checking in - could you share the requested details?", reason_code="single_reminder", automated_message_permitted=True, response_deadline=now + response_window)

    @staticmethod
    def apply_address_validation(state: ConversationState, serviceable: bool) -> None:
        if state.resolution_status != ResolutionStatus.ADDRESS_VALIDATION_PENDING:
            raise ValueError("no address validation is pending")
        state.resolution_status = ResolutionStatus.ADDRESS_UPDATED if serviceable else ResolutionStatus.ADDRESS_VALIDATION_FAILED
        if state.pending_action:
            state.pending_action = {**state.pending_action, "status": "validated" if serviceable else "failed"}
