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

import asyncio
import json
from inspect import iscoroutinefunction
import time
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

import httpx
from pydantic import ValidationError

from app.schemas.knowledge import Source as ChatSource

from ..config import DEFAULT_BASE_URL, DEFAULT_QUOTA_PATH, DEFAULT_SEARCH_PATH, Settings
from ..telemetry import active_provider_trace, trace_provider
from ..errors import (
    AUTH_FAILED,
    NETWORK_ERROR,
    NOT_CONFIGURED,
    QUOTA_EXHAUSTED,
    RATE_LIMITED,
    UPSTREAM_ERROR,
    UPSTREAM_REJECTED,
    UPSTREAM_TIMEOUT,
    KnowledgeError,
    from_upstream_code,
)
from ..models import SOURCE_TYPE_ZHIHU, SearchOutcome, Source, source_display_name
from ..text import clean_text, one_line, truncate
from .base import BaseProvider

_CN_TZ = timezone(timedelta(hours=8))
_HTTP_MAX_COUNT = 10
_SNIPPET_LIMIT = 160

Opener = Callable[[str, dict[str, str], float], bytes | Awaitable[bytes]]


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

    def __init__(
        self, settings: Settings, opener: Opener | None = None, *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self._opener: Opener = opener or self._http_get
        self._transport = transport
        self._transport_mode = (
            "injected" if transport is not None or opener is not None or not iscoroutinefunction(self._opener) else "http"
        )

    # ---- 对外 ----
    def search(self, query: str, limit: int) -> SearchOutcome:
        return asyncio.run(self.search_async(query, limit))

    async def search_async(self, query: str, limit: int) -> SearchOutcome:
        with trace_provider(self.name, self.settings.mode, self._transport_mode) as trace:
            if not self.settings.zhihu_configured:
                raise KnowledgeError(
                    NOT_CONFIGURED,
                    "未配置 ZHIHU_ACCESS_SECRET，无法调用知乎搜索接口",
                )
            count = max(1, min(int(limit), _HTTP_MAX_COUNT))
            params = urllib.parse.urlencode({"Query": query, "Count": count})
            url = f"{self.settings.search_url()}?{params}"
            raw = await self._request(url, self._headers())
            result = self._parse(raw)
            trace.outcome = "ok" if result.sources else "empty"
            return result

    def quota(self) -> list[dict[str, Any]]:
        """查询当日额度（不消耗业务额度）。"""
        return asyncio.run(self._quota_async())

    async def _quota_async(self) -> list[dict[str, Any]]:
        if not self.settings.zhihu_configured:
            raise KnowledgeError(NOT_CONFIGURED, "未配置 ZHIHU_ACCESS_SECRET，无法查询额度")
        url = f"{self.settings.quota_url()}?{urllib.parse.urlencode({'APIIDs': 'zhihu_search,global_search'})}"
        payload = self._load_json(await self._request(url, self._headers()))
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

    async def _http_get(self, url: str, headers: dict[str, str], timeout: float) -> bytes:
        try:
            base = urllib.parse.urlsplit(self.settings.base_url)
            target = urllib.parse.urlsplit(url)
            official_host = urllib.parse.urlsplit(DEFAULT_BASE_URL).hostname
            if (base.scheme != "https" or base.hostname != official_host or base.port not in (None, 443)
                    or base.username is not None or base.password is not None or base.query or base.fragment
                    or target.scheme != base.scheme or target.netloc != base.netloc or target.fragment):
                raise ValueError
        except ValueError:
            raise KnowledgeError(UPSTREAM_REJECTED, "知乎检索服务地址配置无效。") from None
        trace = active_provider_trace.get()
        try:
            async with httpx.AsyncClient(
                timeout=timeout, transport=self._transport, follow_redirects=False,
            ) as client:
                request = client.build_request("GET", url, headers=headers)
                if trace:
                    trace.target_host = target.hostname
                    trace.target_path = target.path if target.path in {DEFAULT_SEARCH_PATH, DEFAULT_QUOTA_PATH} else None
                    trace.request_bytes = len(request.url.raw_path)
                response = await client.send(request, stream=True)
                try:
                    if trace:
                        trace.upstream_http_status = response.status_code
                    size_limit = self.settings.http_max_bytes if response.is_success else 2000
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        raw.extend(chunk[: size_limit + 1 - len(raw)])
                        if trace:
                            trace.response_bytes = len(raw)
                        if len(raw) > size_limit:
                            break
                    if not response.is_success:
                        raise self._error_for_status(response.status_code, bytes(raw[:size_limit]))
                    return bytes(raw)
                finally:
                    await response.aclose()
        except (httpx.InvalidURL, ValueError, ImportError):
            raise KnowledgeError(UPSTREAM_REJECTED, "知乎检索服务或代理地址配置无效。") from None

    async def _request(self, url: str, headers: dict[str, str]) -> bytes:
        attempts = max(0, int(self.settings.max_retries)) + 1
        opener = self._opener
        trace = active_provider_trace.get()
        for attempt in range(attempts):
            if trace:
                trace.begin_attempt(attempt)
            try:
                if iscoroutinefunction(opener):
                    body = await opener(url, headers, self.settings.timeout_s)
                else:
                    body = await asyncio.to_thread(opener, url, headers, self.settings.timeout_s)
                if len(body) > self.settings.http_max_bytes:
                    raise KnowledgeError(UPSTREAM_ERROR, "知乎搜索接口返回的数据超过大小限制")
                return body
            except KnowledgeError as exc:
                if not exc.retryable or attempt + 1 == attempts:
                    raise
                error = exc
            except urllib.error.HTTPError as exc:  # Compatibility with an injected urllib opener.
                with exc:
                    try:
                        body = exc.read(2000)
                    except OSError:
                        body = b""
                error = self._error_for_status(exc.code, body)
            except (httpx.TimeoutException, TimeoutError):
                error = KnowledgeError(UPSTREAM_TIMEOUT, "调用知乎搜索接口超时", retryable=True)
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, TimeoutError):
                    error = KnowledgeError(UPSTREAM_TIMEOUT, "调用知乎搜索接口超时", retryable=True)
                else:
                    error = KnowledgeError(NETWORK_ERROR, "无法连接知乎搜索服务", retryable=True)
            except (httpx.RequestError, OSError):
                error = KnowledgeError(NETWORK_ERROR, "无法连接知乎搜索服务", retryable=True)
            if not error.retryable or attempt + 1 == attempts:
                raise error from None
            await asyncio.sleep(0.2 * (attempt + 1))

        raise AssertionError("at least one search attempt is required")

    @staticmethod
    def _error_for_status(status: int, body: bytes) -> KnowledgeError:
        detail: dict[str, Any] = {"http_status": status}
        if status in (401, 403):
            return KnowledgeError(AUTH_FAILED, f"鉴权失败（HTTP {status}）", detail=detail)
        try:
            payload = json.loads(body.decode("utf-8", errors="replace"))
            code = int(payload["Code"])
            business = from_upstream_code(code) if code else None
        except (json.JSONDecodeError, KeyError, ValueError, TypeError):
            business = None
        if status == 429:
            if business and business.code == QUOTA_EXHAUSTED:
                return business
            return KnowledgeError(RATE_LIMITED, "触发调用频率限制（HTTP 429）", detail=detail)
        if business:
            return business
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
            raise KnowledgeError(UPSTREAM_ERROR, "知乎搜索接口返回的不是 JSON") from None
        if not isinstance(payload, dict):
            raise KnowledgeError(UPSTREAM_ERROR, "知乎搜索接口返回结构异常")
        return payload

    @staticmethod
    def _raise_for_business_code(payload: dict[str, Any]) -> None:
        code_raw = payload.get("Code", payload.get("code"))
        if not isinstance(code_raw, (int, str)) or isinstance(code_raw, bool):
            raise KnowledgeError(UPSTREAM_ERROR, "知乎搜索接口缺少有效的业务状态码")
        try:
            code = int(code_raw)
        except ValueError:
            raise KnowledgeError(UPSTREAM_ERROR, "知乎搜索接口返回无效的业务状态码") from None
        if code != 0:
            raise from_upstream_code(code)

    def _parse(self, raw: bytes) -> SearchOutcome:
        payload = self._load_json(raw)
        self._raise_for_business_code(payload)

        data = payload.get("Data")
        if not isinstance(data, dict):
            raise KnowledgeError(UPSTREAM_ERROR, "知乎搜索接口缺少结果对象")
        items = data.get("Items")
        if not isinstance(items, list):
            raise KnowledgeError(UPSTREAM_ERROR, "知乎搜索接口的结果列表格式异常")

        sources: list[Source] = []
        for item in items[:_HTTP_MAX_COUNT]:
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
        publisher = clean_text(item.get("AuthorName"))
        # Apply the chat contract before ranking and assigning source numbers.
        try:
            ChatSource(title=title, snippet=snippet, source_name=source_display_name(SOURCE_TYPE_ZHIHU, publisher), url=url)
        except ValidationError:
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
            publisher=publisher,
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
