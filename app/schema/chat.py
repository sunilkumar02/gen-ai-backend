from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    threadId: UUID | None = None
    content: str = Field(min_length=1)
    model: str | None = Field(default=None, min_length=1, max_length=255)
    metadata: JsonValue = None

    @model_validator(mode="before")
    @classmethod
    def accept_model_alias(cls, values):
        if isinstance(values, dict) and "madel" in values:
            values = dict(values)
            alias = values.pop("madel")
            if "model" in values and values["model"] != alias:
                raise ValueError("model and madel must match when both are supplied")
            values["model"] = alias
        return values

    @field_validator("content", "model")
    @classmethod
    def reject_blank(cls, value):
        if value is not None and not value.strip():
            raise ValueError("Value cannot be blank")
        return value


class ChatResponse(BaseModel):
    """The done SSE event; POST /chat streams events rather than this JSON alone."""
    threadId: UUID
    messageId: UUID
    metadata: JsonValue = None


class MessageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    thread_id: UUID
    position: int
    role: Literal["user", "assistant"]
    content: str
    model: str
    metadata: JsonValue = Field(validation_alias="message_metadata")
    status: Literal["complete", "streaming", "interrupted", "failed"]
    created_at: datetime
    updated_at: datetime
