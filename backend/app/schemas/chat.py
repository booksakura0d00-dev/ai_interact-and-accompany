from typing import Literal
from uuid import UUID
from pydantic import Field, StrictBool, model_validator
from app.schemas.common import Contract, Text
from app.schemas.intent import IntentResult
from app.schemas.knowledge import Source


class Message(Contract):
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(Contract):
    text: Text
    session_id: UUID | None = None


class ConfirmRequest(Contract):
    session_id: UUID
    confirmation_id: UUID
    confirmed: StrictBool
    corrected_text: Text | None = None

    @model_validator(mode="after")
    def consistent_action(self):
        if self.confirmed and self.corrected_text is not None:
            raise ValueError("修改意图时请设置 confirmed=false")
        return self


class ChatResponse(Contract):
    status: Literal["answered", "needs_clarification"]
    session_id: UUID
    turn: int
    message: str
    intent: IntentResult
    confirmation_id: UUID | None = None
    can_confirm: bool = False
    sources: list[Source] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    is_mock: bool = False
