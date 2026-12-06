from typing import Annotated, Literal
from urllib.parse import SplitResult, urlsplit

from pydantic import AfterValidator, Field, HttpUrl, StringConstraints, TypeAdapter, WithJsonSchema, model_validator
from app.schemas.common import Contract, Text


_http_url = TypeAdapter(HttpUrl)


def source_url_parts(value: str) -> SplitResult:
    """Validate the original HTTP(S) URL and return normalized parts for comparisons."""
    try:
        parts = urlsplit(value)
        if (any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
                or "\\" in value or not parts.hostname or parts.scheme not in {"http", "https"}
                or parts.username is not None or parts.password is not None or parts.port == 0):
            raise ValueError
        return urlsplit(str(_http_url.validate_python(value)))
    except ValueError:
        raise ValueError("来源链接必须是不含凭据的有效 HTTP(S) 地址") from None


def keep_source_url(value: str) -> str:
    source_url_parts(value)
    return value


SourceUrl = Annotated[
    str,
    StringConstraints(min_length=1, max_length=2083),
    AfterValidator(keep_source_url),
    WithJsonSchema({"type": "string", "format": "uri", "minLength": 1, "maxLength": 2083}),
]


class KnowledgeQuery(Contract):
    query: Text
    limit: int = Field(default=3, ge=1, le=10)


class Source(Contract):
    title: Text
    snippet: Text
    source_name: Text
    url: SourceUrl | None = None
    is_mock: bool = False

    @model_validator(mode="after")
    def require_real_url(self):
        if not self.is_mock and self.url is None:
            raise ValueError("真实来源必须提供原始链接")
        return self


class SourceExcerpt(Contract):
    source_index: int = Field(ge=1, le=10, strict=True)
    text: Text


class KnowledgeResult(Contract):
    results: list[Source] = Field(default_factory=list, max_length=10)
    is_mock: bool = False
    message: Text | None = None
    provider_kind: Literal["zhihu", "curated", "mock"] | None = Field(default=None, exclude=True)
    cache_hit: bool = Field(default=False, exclude=True)
    missing_topics: list[Text] = Field(default_factory=list, exclude=True)
    partial_excerpts: list[SourceExcerpt] = Field(default_factory=list, exclude=True)
