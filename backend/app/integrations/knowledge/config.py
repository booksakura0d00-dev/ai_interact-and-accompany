"""知识模块配置：全部来自环境变量，密钥不落盘、不进日志。

命名风格与 `app/config.py` 一致（`*_SECONDS`），但独立成一份，避免和 Person 1 的
LLM/会话配置混在一起。读取 `backend/.env`（团队的约定位置），已存在的环境变量优先。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

KNOWLEDGE_DIR = Path(__file__).resolve().parent
BACKEND_DIR = KNOWLEDGE_DIR.parents[2]
REPO_DIR = KNOWLEDGE_DIR.parents[3] if len(KNOWLEDGE_DIR.parents) > 3 else BACKEND_DIR
ENV_CANDIDATES = (BACKEND_DIR / ".env", REPO_DIR / ".env")

DEFAULT_BASE_URL = "https://developer.zhihu.com"
DEFAULT_SEARCH_PATH = "/api/v1/content/zhihu_search"
DEFAULT_QUOTA_PATH = "/api/v1/quota"
# 官方文档给出的上限：zhihu_search 的 Count 最大 10
HARD_MAX_LIMIT = 10


def load_env_file(path: Path | None = None) -> list[str]:
    """读取 .env，返回已设置的变量名（不回显值）。已在环境中的变量不覆盖。"""
    targets = [path] if path is not None else [item for item in ENV_CANDIDATES if item.is_file()]
    loaded: list[str] = []
    for target in targets:
        if not target or not target.is_file():
            continue
        for raw_line in target.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export ") :].strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
                value = value[1:-1]
            if not key or key in os.environ:
                continue
            os.environ[key] = value
            loaded.append(key)
    return loaded


def _env_str(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    """运行时配置。``access_secret`` 只从环境变量读取，且不出现在 repr/日志里。"""

    access_secret: str = field(default="", repr=False)
    base_url: str = DEFAULT_BASE_URL
    search_path: str = DEFAULT_SEARCH_PATH
    quota_path: str = DEFAULT_QUOTA_PATH
    timeout_s: float = 8.0
    max_retries: int = 1
    # auto: 有凭据走知乎检索、失败降级到演示资料；zhihu: 只走官方；curated: 只用演示资料
    mode: str = "auto"
    default_limit: int = 3
    max_limit: int = HARD_MAX_LIMIT
    cache_ttl_s: int = 300
    curated_path: Path = field(default_factory=lambda: KNOWLEDGE_DIR / "data" / "curated_sources.json")
    # 演示资料是真实可核查的公开页面，只是"非实时知乎结果"，默认不标 Mock；
    # 如果团队希望前端显示 Mock 标签，把 KNOWLEDGE_CURATED_AS_MOCK 设为 true。
    curated_marks_mock: bool = False
    user_agent: str = "zhihu-hackathon-s3-knowledge/0.1"
    http_max_bytes: int = 2 * 1024 * 1024

    def __post_init__(self) -> None:
        self._dotenv_keys: tuple[str, ...] = tuple(getattr(self, "_dotenv_keys", ()))
        if self.mode not in {"auto", "zhihu", "curated"}:
            self.mode = "auto"

    @classmethod
    def from_env(cls, *, load_dotenv: bool = True) -> "Settings":
        loaded = load_env_file() if load_dotenv else []
        settings = cls(
            access_secret=_env_str("ZHIHU_ACCESS_SECRET", ""),
            base_url=_env_str("ZHIHU_API_BASE", DEFAULT_BASE_URL).rstrip("/"),
            search_path=_env_str("ZHIHU_SEARCH_PATH", DEFAULT_SEARCH_PATH),
            quota_path=_env_str("ZHIHU_QUOTA_PATH", DEFAULT_QUOTA_PATH),
            timeout_s=_env_float("KNOWLEDGE_TIMEOUT_SECONDS", 8.0),
            max_retries=_env_int("KNOWLEDGE_MAX_RETRIES", 1),
            mode=_env_str("KNOWLEDGE_MODE", "auto").lower(),
            default_limit=_env_int("KNOWLEDGE_DEFAULT_LIMIT", 3),
            max_limit=HARD_MAX_LIMIT,
            cache_ttl_s=_env_int("KNOWLEDGE_CACHE_TTL_SECONDS", 300),
            curated_path=Path(
                _env_str("KNOWLEDGE_CURATED_PATH", str(KNOWLEDGE_DIR / "data" / "curated_sources.json"))
            ),
            curated_marks_mock=_env_bool("KNOWLEDGE_CURATED_AS_MOCK", False),
        )
        settings._dotenv_keys = tuple(loaded)
        return settings

    # ---- 派生属性 ----
    @property
    def dotenv_keys(self) -> tuple[str, ...]:
        return getattr(self, "_dotenv_keys", ())

    @property
    def zhihu_configured(self) -> bool:
        return bool(self.access_secret)

    def search_url(self) -> str:
        return f"{self.base_url}{self.search_path}"

    def quota_url(self) -> str:
        return f"{self.base_url}{self.quota_path}"

    def clamp_limit(self, limit: int | None) -> int:
        if limit is None:
            return max(1, min(self.default_limit, self.max_limit))
        try:
            value = int(limit)
        except (TypeError, ValueError):
            raise ValueError("limit 必须是整数") from None
        return max(1, min(value, self.max_limit))

    def redacted(self) -> dict[str, object]:
        """可安全打印/写日志的配置快照（不含密钥本身）。"""
        return {
            "base_url": self.base_url,
            "search_path": self.search_path,
            "mode": self.mode,
            "access_secret": "已配置" if self.zhihu_configured else "未配置",
            "timeout_s": self.timeout_s,
            "max_retries": self.max_retries,
            "max_limit": self.max_limit,
            "cache_ttl_s": self.cache_ttl_s,
            "curated_path": str(self.curated_path),
            "curated_marks_mock": self.curated_marks_mock,
        }
