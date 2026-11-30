from enum import Enum
from pydantic import Field
from app.schemas.common import Contract, Text


class IntentCategory(str, Enum):
    knowledge = "knowledge"
    information = "information"
    service = "service"
    unclear = "unclear"
    high_risk = "high_risk"


class IntentResult(Contract):
    category: IntentCategory
    summary: Text
    confidence: float = Field(ge=0, le=1)
    needs_confirmation: bool = False
    clarification_question: Text | None = None
    query: Text | None = None
