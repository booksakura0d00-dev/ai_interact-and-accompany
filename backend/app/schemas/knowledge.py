from pydantic import Field, HttpUrl, model_validator
from app.schemas.common import Contract, Text


class KnowledgeQuery(Contract):
    query: Text
    limit: int = Field(default=3, ge=1, le=10)


class Source(Contract):
    title: Text
    snippet: Text
    source_name: Text
    url: HttpUrl | None = None
    is_mock: bool = False

    @model_validator(mode="after")
    def require_real_url(self):
        if not self.is_mock and self.url is None:
            raise ValueError("真实来源必须提供原始链接")
        return self


class KnowledgeResult(Contract):
    results: list[Source] = Field(default_factory=list, max_length=10)
    is_mock: bool = False
    message: Text | None = None
