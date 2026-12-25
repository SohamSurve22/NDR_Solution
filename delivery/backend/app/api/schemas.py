from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CustomerPayload(ApiModel):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    phone: Annotated[str, Field(min_length=10, max_length=20)]
    preferred_language: Annotated[str | None, Field(max_length=20)] = None


class AddressPayload(ApiModel):
    line1: Annotated[str, Field(min_length=1, max_length=500)]
    city: Annotated[str, Field(min_length=1, max_length=100)]
    pincode: Annotated[str, Field(pattern=r"^\d{6}$")]


class ShipmentItemPayload(ApiModel):
    sku: Annotated[str, Field(min_length=1, max_length=100)]
    name: Annotated[str, Field(min_length=1, max_length=200)]
    quantity: Annotated[int, Field(alias="qty", ge=1, le=10000)]

    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, populate_by_name=True
    )


class NdrEventCreate(ApiModel):
    ndr_id: Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")]
    awb: Annotated[str, Field(min_length=1, max_length=100)]
    brand: Annotated[str, Field(min_length=1, max_length=150)]
    reason_code: Annotated[str, Field(min_length=1, max_length=100)]
    courier_remark: Annotated[str | None, Field(max_length=2000)] = None
    attempt_no: Annotated[int, Field(ge=1, le=100)]
    attempted_at: datetime
    payment_mode: Literal["COD", "PREPAID"]
    cod_amount: Annotated[Decimal | None, Field(ge=0, max_digits=10, decimal_places=2)] = None
    customer: CustomerPayload
    address: AddressPayload
    items: Annotated[list[ShipmentItemPayload], Field(min_length=1, max_length=100)]

    @field_validator("awb", "brand", "reason_code", mode="before")
    @classmethod
    def non_empty_text(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("must be a non-empty string")
        return value.strip()

    @field_validator("awb", mode="after")
    @classmethod
    def normalize_awb(cls, value: str) -> str:
        return value.upper()

    @field_validator("reason_code", mode="after")
    @classmethod
    def normalize_reason_code(cls, value: str) -> str:
        return value.upper()

    @field_validator("payment_mode", mode="before")
    @classmethod
    def normalize_payment_mode(cls, value: str) -> str:
        return value.upper() if isinstance(value, str) else value

    @field_validator("attempted_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("attempted_at must include a timezone")
        return value

    @model_validator(mode="after")
    def validate_payment_amount(self) -> "NdrEventCreate":
        if self.payment_mode == "COD" and self.cod_amount is None:
            raise ValueError("cod_amount is required for COD shipments")
        if self.payment_mode == "PREPAID" and self.cod_amount is not None and self.cod_amount != 0:
            raise ValueError("cod_amount must be zero or omitted for prepaid shipments")
        return self


class NdrEventResponse(ApiModel):
    ndr_event_id: int
    shipment_id: int
    conversation_id: int
    created: bool
    processing_status: Literal["created", "already_exists"]


class InboundMessageCreate(ApiModel):
    channel_message_id: Annotated[
        str, Field(min_length=1, max_length=150, pattern=r"^[A-Za-z0-9_.:-]+$")
    ]
    text: Annotated[str, Field(min_length=1, max_length=4000)]
    channel: Literal["webchat", "whatsapp", "sms"] = "webchat"
    channel_metadata: dict[str, str] = Field(default_factory=dict)

    @field_validator("channel_metadata")
    @classmethod
    def validate_channel_metadata(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 20:
            raise ValueError("channel_metadata may contain at most 20 fields")
        for key, item in value.items():
            if not key.strip() or len(key) > 50:
                raise ValueError("channel metadata keys must be 1-50 characters")
            if len(item) > 500:
                raise ValueError("channel metadata values must be at most 500 characters")
        return value


class InboundMessageResponse(ApiModel):
    message_id: int
    conversation_id: int
    created: bool
    processing_status: Literal["processed", "already_processed", "blocked"]
    intent: str | None = None
    decision_type: str | None = None
    reason_code: str | None = None
    outbound_message_id: int | None = None
