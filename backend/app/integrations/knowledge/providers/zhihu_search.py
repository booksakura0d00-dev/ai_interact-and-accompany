"""知乎站内搜索通道（开放平台 HTTP API）。

对接依据（2026-12-04 核对官方 Skill 包 ``references/http-api.md``）：

- ``GET https://developer.zhihu.com/api/v1/content/zhihu_search``
- 请求头：``Authorization: Bearer <Access Secret>``、``X-Request-Timestamp``（秒级）
- 参数：``Query``（必填）、``Count``（默认 10，最大 10）
- 响应外层固定 ``{Code, Message, Data}``；``Code != 0`` 是失败，**不能当作空结果**
- ``Data.Items[].Url`` 带 ``utm_medium=openapi_platform`` 溯源参数，原样透传

未配置 Access Secret 时直接抛 ``NOT_CONFIGURED``，由 service 降级到演示资料。
"""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from ..config import Settings
from ..errors import (
    AUTH_FAILED,
    NETWORK_ERROR,
    NOT_CONFIGURED,
    RATE_LIMITED,
    UPSTREAM_ERROR,
    UPSTREAM_REJECTED,
    UPSTREAM_TIMEOUT,
    KnowledgeError,
    from_upstream_code,
)
from ..models import SOURCE_TYPE_ZHIHU, SearchOutcome, Source
from ..text import clean_text, one_line, truncate
from .base import BaseProvider

_CN_TZ = timezone(timedelta(hours=8))
_HTTP_MAX_COUNT = 10
_SNIPPET_LIMIT = 160

Opener = Callable[[str, dict[str, str], float], bytes]


def format_epoch(value: Any) -> str | None:
    """上游 EditTime 是秒级时间戳；转成北京时间日期，异常值返回 None。"""
    try:
        stamp = int(value)
    except (TypeError, ValueError):
        return None
    if stamp <= 0:
        return None
    try:
        return datetime.fromtimestamp(stamp, _CN_TZ).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return None


class ZhihuSearchProvider(BaseProvider):
    name = "zhihu_search"
    kind = "zhihu"

    def __init__(self, settings: Settings, opener: Opener | None = None) -> None:
        self.settings = settings
        self._opener: Opener = opener or self._http_get

    # ---- 对外 ----
    def search(self, query: str, limit: int) -> SearchOutcome:
        if not self.settings.zhihu_configured:
            raise KnowledgeError(
                NOT_CONFIGURED,
                "未配置 ZHIHU_ACCESS_SECRET，无法调用知乎搜索接口",
            )
        count = max(1, min(int(limit), _HTTP_MAX_COUNT))
        params = urllib.parse.urlencode({"Query": query, "Count": count})
        url = f"{self.settings.search_url()}?{params}"
        raw = self._request(url, self._headers())
        return self._parse(raw)

    def quota(self) -> list[dict[str, Any]]:
        """查询当日额度（不消耗业务额度）。"""
        if not self.settings.zhihu_configured:
            raise KnowledgeError(NOT_CONFIGURED, "未配置 ZHIHU_ACCESS_SECRET，无法查询额度")
        url = f"{self.settings.quota_url()}?{urllib.parse.urlencode({'APIIDs': 'zhihu_search,global_search'})}"
        payload = self._load_json(self._request(url, self._headers()))
        self._raise_for_business_code(payload)
        data = payload.get("Data")
        rows = data if isinstance(data, list) else []
        result: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            result.append(
                {
                    "api_id": row.get("APIID") or "",
                    "name": row.get("APIName") or "",
                    "total": int(row.get("TotalQuota") or 0),
                    "used": int(row.get("TotalUsed") or 0),
                    "remaining": int(row.get("RemainingQuota") or 0),
                }
            )
        return result

    # ---- HTTP ----
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.settings.access_secret}",
            "X-Request-Timestamp": str(int(time.time())),
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.settings.user_agent,
        }

    @staticmethod
    def _http_get(url: str, headers: dict[str, str], timeout: float) -> bytes:
        request = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 固定官方域名
            return response.read()

    def _request(self, url: str, headers: dict[str, str]) -> bytes:
        attempts = max(0, int(self.settings.max_retries)) + 1
        last: KnowledgeError | None = None
        for attempt in range(attempts):
            try:
                body = self._opener(url, headers, float(self.settings.timeout_s))
                if len(body) > self.settings.http_max_bytes:
                    body = body[: self.settings.http_max_bytes]
                return body
            except urllib.error.HTTPError as exc:  # 先于 URLError 捕获
                status = int(getattr(exc, "code", 0) or 0)
                raw_body = b""
                try:
                    raw_body = exc.read()[:2000]
                except Exception:  # noqa: BLE001 - 读不到响应体也不能吞掉状态码
                    pass
                mapped = self._error_for_status(status, raw_body)
                if not mapped.retryable:
                    raise mapped
                last = mapped
            except (socket.timeout, TimeoutError) as exc:
                last = KnowledgeError(
                    UPSTREAM_TIMEOUT,
                    f"调用知乎搜索接口超时（{float(self.settings.timeout_s):g} 秒）",
                    retryable=True,
                    detail={"reason": str(exc)},
                )
            except urllib.error.URLError as exc:
                reason = getattr(exc, "reason", exc)
                text = str(reason)
                if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in text.lower():
                    last = KnowledgeError(
                        UPSTREAM_TIMEOUT,
                        f"调用知乎搜索接口超时（{float(self.settings.timeout_s):g} 秒）",
                        retryable=True,
                        detail={"reason": text},
                    )
                else:
                    last = KnowledgeError(NETWORK_ERROR, f"网络不可达：{text}", detail={"reason": text})
            except OSError as exc:
                last = KnowledgeError(NETWORK_ERROR, f"网络不可达：{exc}", detail={"reason": str(exc)})
            if attempt + 1 < attempts:
                time.sleep(0.2 * (attempt + 1))
        if last is None:  # pragma: no cover - 循环内必然赋值
            raise KnowledgeError(UPSTREAM_ERROR, "调用知乎搜索接口失败")
        raise last

    @staticmethod
    def _error_for_status(status: int, body: bytes) -> KnowledgeError:
        detail: dict[str, Any] = {"http_status": status}
        try:
            payload = json.loads(body.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and payload.get("Code") not in (None, 0, "0"):
            try:
                return from_upstream_code(int(payload.get("Code")), str(payload.get("Message") or ""))
            except (TypeError, ValueError):
                pass
        if status in (401, 403):
            return KnowledgeError(AUTH_FAILED, f"鉴权失败（HTTP {status}）", detail=detail)
        if status == 429:
            return KnowledgeError(RATE_LIMITED, "触发调用频率限制（HTTP 429）", retryable=False, detail=detail)
        if status == 400:
            return KnowledgeError(UPSTREAM_REJECTED, "上游判定请求参数不合法（HTTP 400）", detail=detail)
        return KnowledgeError(
            UPSTREAM_ERROR,
            f"知乎搜索接口返回 HTTP {status}",
            retryable=status >= 500,
            detail=detail,
        )

    # ---- 解析 ----
    @staticmethod
    def _load_json(raw: bytes) -> dict[str, Any]:
        text_body = raw.decode("utf-8", errors="replace")
        try:
            payload = json.loads(text_body)
        except json.JSONDecodeError:
            raise KnowledgeError(
                UPSTREAM_ERROR,
                "知乎搜索接口返回的不是 JSON",
                detail={"body_head": text_body[:200]},
            ) from None
        if not isinstance(payload, dict):
            raise KnowledgeError(UPSTREAM_ERROR, "知乎搜索接口返回结构异常")
        return payload

    @staticmethod
    def _raise_for_business_code(payload: dict[str, Any]) -> None:
        code_raw = payload.get("Code", payload.get("code"))
        if code_raw is None:
            return
        try:
            code = int(code_raw)
        except (TypeError, ValueError):
            return
        if code != 0:
            message = str(payload.get("Message") or payload.get("message") or "")
            raise from_upstream_code(code, message)

    def _parse(self, raw: bytes) -> SearchOutcome:
        payload = self._load_json(raw)
        self._raise_for_business_code(payload)

        data = payload.get("Data")
        if not isinstance(data, dict):
            data = {}
        items = data.get("Items")
        if not isinstance(items, list):
            items = []

        sources: list[Source] = []
        for item in items:
            source = self._to_source(item)
            if source is not None:
                sources.append(source)

        empty_reason = clean_text(data.get("EmptyReason")) or None
        if not sources and not empty_reason:
            empty_reason = "知乎检索返回 0 条结果"
        return SearchOutcome(
            sources=sources,
            empty_reason=empty_reason,
            provider=self.name,
            trace={
                "search_hash_id": str(data.get("SearchHashId") or ""),
                "upstream_items": len(items),
                "has_more": bool(data.get("HasMore")),
            },
        )

    @staticmethod
    def _to_source(item: Any) -> Source | None:
        if not isinstance(item, dict):
            return None
        title = clean_text(item.get("Title"))
        url = str(item.get("Url") or "").strip()
        snippet = truncate(one_line(clean_text(item.get("ContentText"))), _SNIPPET_LIMIT)
        if not title or not url.startswith("http"):
            return None

        authority = 0
        try:
            authority = int(str(item.get("AuthorityLevel") or "0"))
        except (TypeError, ValueError):
            authority = 0

        content_id = str(item.get("ContentID") or "").strip()
        source_id = f"zh-{content_id}" if content_id else f"zh-{abs(hash(url)) % (10**10)}"
        badge = clean_text(item.get("AuthorBadgeText"))
        return Source(
            id=source_id,
            title=title,
            url=url,
            snippet=snippet,
            publisher=clean_text(item.get("AuthorName")),
            published_at=format_epoch(item.get("EditTime")),
            source_type=SOURCE_TYPE_ZHIHU,
            authority=authority,
            extra={
                "content_type": str(item.get("ContentType") or ""),
                "vote_up_count": item.get("VoteUpCount"),
                "comment_count": item.get("CommentCount"),
                "author_badge": badge,
            },
        )
