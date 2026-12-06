"""知识服务的数据模型。

对外字段按分工方案第 5 节的「知识检索」接口约定：results 每条至少含
``title``、``url``、``snippet``；其余字段为便于追溯而增加，调用方可忽略。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# 来源类型：站内检索结果 vs 团队整理的演示资料（必须明确区分，不得混称）
SOURCE_TYPE_ZHIHU = "zhihu_search"
SOURCE_TYPE_CURATED = "curated_demo"

CURATED_LABEL = "演示资料（非实时知乎）"
ZHIHU_LABEL = "知乎站内"


def source_display_name(source_type: str, publisher: str) -> str:
    label = CURATED_LABEL if source_type == SOURCE_TYPE_CURATED else ZHIHU_LABEL
    separator = "· " if source_type == SOURCE_TYPE_CURATED else " · "
    return label + separator + publisher if publisher else label


@dataclass
class Source:
    """一条可追溯的来源。"""

    id: str
    title: str
    url: str
    snippet: str
    publisher: str = ""
    published_at: str | None = None
    source_type: str = SOURCE_TYPE_ZHIHU
    # 0=未知；2=中；3=高；4=超高（对应开放平台 AuthorityLevel）
    authority: int = 0
    keywords: tuple[str, ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)

    def to_public(self) -> dict[str, Any]:
        """转成接口字段，保持 title/url/snippet 的原始顺序与拼写。"""
        data: dict[str, Any] = {
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "id": self.id,
            "publisher": self.publisher,
            "published_at": self.published_at,
            "source_type": self.source_type,
        }
        if self.authority:
            data["authority_level"] = self.authority
        return data


@dataclass
class SearchOutcome:
    """一次 provider 调用的结果。

    用返回值而不是 provider 实例属性传递，避免多线程下互相覆盖。
    """

    sources: list[Source]
    empty_reason: str | None = None
    notice: str | None = None
    provider: str = ""
    trace: dict[str, Any] = field(default_factory=dict)


@dataclass
class RiskAssessment:
    level: str = "none"  # none | caution | high
    categories: list[str] = field(default_factory=list)
    notice: str = ""

    def to_public(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "categories": list(self.categories),
            "notice": self.notice,
        }
