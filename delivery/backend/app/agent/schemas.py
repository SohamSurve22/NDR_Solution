from datetime import date
from enum import Enum
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


PLACEHOLDER_TEXT = {".", "..", "...", "?", "-", "_", "na", "n/a", "none", "null", "unknown", "tbd"}


def is_placeholder_text(value: str | None) -> bool:
    return value is None or not value.strip() or value.strip().lower() in PLACEHOLDER_TEXT


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Intent(str, Enum):
    RESCHEDULE_DELIVERY = "reschedule_delivery"
    UPDATE_ADDRESS = "update_address"
    SWITCH_TO_PREPAID = "switch_to_prepaid"
    ORDER_NOT_RECOGNIZED = "order_not_recognized"
    REFUSE_DELIVERY = "refuse_delivery"
    DELIVERY_STATUS_QUERY = "delivery_status_query"
    OPT_OUT = "opt_out"
    REQUEST_HUMAN = "request_human"
    ABUSIVE_MESSAGE = "abusive_message"
    AMBIGUOUS = "ambiguous"
    UNKNOWN = "unknown"


class Language(str, Enum):
    EN = "en"
    HI = "hi"
    HINGLISH = "hinglish"
    TA = "ta"
    UNKNOWN = "unknown"


class DeliverySlot(str, Enum):
    MORNING = "morning"
    AFTERNOON = "afternoon"
    EVENING = "evening"


class DecisionType(str, Enum):
    EXECUTE_ACTION = "execute_action"
    ASK_CLARIFICATION = "ask_clarification"
    ESCALATE_TO_HUMAN = "escalate_to_human"
    CLOSE_CONVERSATION = "close_conversation"
    OPT_OUT = "opt_out"
    NO_ACTION = "no_action"


class AddressComponents(StrictModel):
    line1: str | None = Field(default=None, min_length=1)
    city: str | None = Field(default=None, min_length=1)
    landmark: str | None = Field(default=None, min_length=1)

    @field_validator("line1", "city", "landmark", mode="before")
    @classmethod
    def reject_placeholder_text(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str) and is_placeholder_text(value):
            raise ValueError("address components must contain meaningful text")
        return value.strip() if isinstance(value, str) else value


class ExtractedEntities(StrictModel):
    requested_delivery_date: date | None = None
    requested_time_slot: DeliverySlot | None = None
    address: AddressComponents | None = None
    pincode: str | None = None
    payment_preference: str | None = None
    order_confirmation: Literal["yes", "no", "ambiguous"] | None = None

    @field_validator("requested_time_slot", mode="before")
    @classmethod
    def parse_slot(cls, value: Any) -> Any:
        return DeliverySlot(value) if isinstance(value, str) else value

    @field_validator("pincode")
    @classmethod
    def valid_pincode_shape(cls, value: str | None) -> str | None:
        if value is not None and (len(value) != 6 or not value.isdigit()):
            raise ValueError("pincode must contain exactly six digits")
        return value


class AgentIntent(StrictModel):
    intent: Intent
    language: Language
    extracted_entities: ExtractedEntities = Field(default_factory=ExtractedEntities)
    confidence: float = Field(ge=0, le=1)
    requires_clarification: bool = False
    clarification_reason: str | None = None

    @field_validator("intent", mode="before")
    @classmethod
    def parse_intent(cls, value: Any) -> Any:
        return Intent(value) if isinstance(value, str) else value

    @field_validator("language", mode="before")
    @classmethod
    def parse_language(cls, value: Any) -> Any:
        return Language(value) if isinstance(value, str) else value


class ActionPayload(StrictModel):
    action: str
    requested_delivery_date: date | None = None
    requested_time_slot: DeliverySlot | None = None
    address: AddressComponents | None = None
    pincode: str | None = None
    payment_preference: str | None = None
    confirmation: Literal["yes"] | None = None

    @field_validator("requested_time_slot", mode="before")
    @classmethod
    def parse_slot(cls, value: Any) -> Any:
        return DeliverySlot(value) if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_action_payload(self) -> "ActionPayload":
        allowed = {"reschedule_delivery", "validate_address", "switch_to_prepaid", "rto"}
        if self.action not in allowed:
            raise ValueError("unsupported action payload")
        if self.action == "reschedule_delivery" and (
            self.requested_delivery_date is None or self.requested_time_slot is None
        ):
            raise ValueError("reschedule payload requires date and time slot")
        if self.action == "validate_address" and (self.address is None or self.pincode is None):
            raise ValueError("address payload requires address and pincode")
        if self.action == "rto" and self.confirmation != "yes":
            raise ValueError("rto requires explicit confirmation")
        return self


class AgentDecision(StrictModel):
    decision_type: DecisionType
    intent: Intent | None = None
    action_payload: ActionPayload | None = None
    customer_response: str = ""
    reason_code: str = Field(min_length=1)
    automated_message_permitted: bool
    response_deadline: datetime | None = None

    @model_validator(mode="after")
    def validate_decision(self) -> "AgentDecision":
        if self.decision_type == DecisionType.EXECUTE_ACTION and self.action_payload is None:
            raise ValueError("execute_action requires an action payload")
        if self.decision_type != DecisionType.EXECUTE_ACTION and self.action_payload is not None:
            raise ValueError("only execute_action may contain an action payload")
        if self.automated_message_permitted and not self.customer_response.strip():
            raise ValueError("automated customer-facing decisions require a response")
        if self.decision_type in {DecisionType.ASK_CLARIFICATION, DecisionType.CLOSE_CONVERSATION} and not self.customer_response.strip():
            raise ValueError("customer-facing decisions require a response")
        if self.reason_code == "single_reminder" and self.response_deadline is None:
            raise ValueError("reminder decisions require a response deadline")
        if self.decision_type in {DecisionType.ESCALATE_TO_HUMAN, DecisionType.OPT_OUT} and self.automated_message_permitted:
            raise ValueError("escalation and opt-out cannot permit automated messaging")
        return self


def decision(**values: Any) -> AgentDecision:
    return AgentDecision(**values)
