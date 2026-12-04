"""统一错误类型与错误码。

约定（对应分工方案第 5 节「统一约定」）：成功返回结果，失败返回错误码 + 可读错误信息，
并说明是否可重试、如何降级。对知乎开放平台的业务错误码做显式映射，
避免把 ``Code: 20001`` 当成"没有结果"（官方 CLI 文档明确要求区分）。
"""

from __future__ import annotations

from typing import Any

# ---- 本地错误码 ----
INVALID_ARGUMENT = "INVALID_ARGUMENT"
NOT_CONFIGURED = "NOT_CONFIGURED"
NO_PROVIDER = "NO_PROVIDER"

# ---- 上游错误码 ----
AUTH_FAILED = "AUTH_FAILED"
RATE_LIMITED = "RATE_LIMITED"
QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
UPSTREAM_REJECTED = "UPSTREAM_REJECTED"
UPSTREAM_ERROR = "UPSTREAM_ERROR"
UPSTREAM_TIMEOUT = "UPSTREAM_TIMEOUT"
NETWORK_ERROR = "NETWORK_ERROR"

# 这些错误允许降级到演示资料，保证演示不中断；INVALID_ARGUMENT / UPSTREAM_REJECTED 不降级
FALLBACK_CODES = frozenset(
    {
        NOT_CONFIGURED,
        AUTH_FAILED,
        RATE_LIMITED,
        QUOTA_EXHAUSTED,
        UPSTREAM_ERROR,
        UPSTREAM_TIMEOUT,
        NETWORK_ERROR,
    }
)

# 知乎开放平台业务码 -> 本地错误码
UPSTREAM_CODE_MAP: dict[int, str] = {
    10001: UPSTREAM_REJECTED,
    20001: AUTH_FAILED,
    30001: RATE_LIMITED,
    30002: QUOTA_EXHAUSTED,
    30003: UPSTREAM_REJECTED,
    90001: UPSTREAM_ERROR,
}

_DEFAULT_HTTP_STATUS = {
    INVALID_ARGUMENT: 400,
    NOT_CONFIGURED: 503,
    NO_PROVIDER: 503,
    AUTH_FAILED: 502,
    RATE_LIMITED: 429,
    QUOTA_EXHAUSTED: 503,
    UPSTREAM_REJECTED: 502,
    UPSTREAM_ERROR: 502,
    UPSTREAM_TIMEOUT: 504,
    NETWORK_ERROR: 502,
}

_DEFAULT_HINTS = {
    INVALID_ARGUMENT: "请检查 query 是否为空、limit 是否在 1-10 之间。",
    NOT_CONFIGURED: "在环境变量或 .env 中配置 ZHIHU_ACCESS_SECRET 后重试；"
    "未配置时会自动使用标注来源的演示资料。",
    AUTH_FAILED: "Access Secret 无效或已删除。请到 https://developer.zhihu.com/profile "
    "重新申请，并用环境变量注入，不要写进代码或提交到仓库。",
    RATE_LIMITED: "触发调用频率限制，停止主动重试；稍后再试或改用演示资料。",
    QUOTA_EXHAUSTED: "当日额度已用完。可用 `zhihu-cli quota` 或开放平台个人中心核对，"
    "演示时改用标注来源的演示资料。",
    UPSTREAM_REJECTED: "上游判定参数不合法，多半是 query 为空或含非法字符。",
    UPSTREAM_ERROR: "上游内部错误，保留 request_id 后稍后重试。",
    UPSTREAM_TIMEOUT: "上游超时，可重试一次；持续超时请检查网络。",
    NETWORK_ERROR: "网络不可达，请检查网络或代理设置。",
    NO_PROVIDER: "所有检索通道都不可用，请检查配置。",
}


class KnowledgeError(Exception):
    """知识服务内部错误，携带对调用方有用的全部信息。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        hint: str | None = None,
        retryable: bool = False,
        http_status: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint if hint is not None else _DEFAULT_HINTS.get(code, "")
        self.retryable = retryable
        self.http_status = http_status or _DEFAULT_HTTP_STATUS.get(code, 502)
        self.detail = detail or {}

    @property
    def fallback_allowed(self) -> bool:
        return self.code in FALLBACK_CODES

    def to_public(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "retryable": self.retryable,
            "http_status": self.http_status,
        }
        if self.detail:
            data["detail"] = self.detail
        return data

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"KnowledgeError(code={self.code!r}, message={self.message!r})"


def from_upstream_code(code: int, message: str = "") -> KnowledgeError:
    """把上游业务错误码转成本地错误；未知码按内部错误处理。

    频率限制/额度耗尽一律标记为不可重试：官方 CLI 文档要求"停止主动重试"。
    """
    mapped = UPSTREAM_CODE_MAP.get(int(code), UPSTREAM_ERROR)
    text = message.strip() or f"上游返回错误码 {code}"
    return KnowledgeError(
        mapped,
        text,
        retryable=mapped == UPSTREAM_ERROR,
        detail={"upstream_code": int(code)},
    )
