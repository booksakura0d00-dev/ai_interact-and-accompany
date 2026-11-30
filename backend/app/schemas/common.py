from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, StringConstraints

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ErrorDetail(Contract):
    code: str
    message: str
    retryable: bool = False


class ErrorResponse(Contract):
    status: Literal["error"] = "error"
    error: ErrorDetail
