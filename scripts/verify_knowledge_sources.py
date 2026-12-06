"""核验演示资料：逐条打开原始页面，把原文摘录回查页面正文。

用法（仓库根目录）：
    python scripts/verify_knowledge_sources.py [--json tmp/verify.json]
    python scripts/verify_knowledge_sources.py --chat-response response.json [--reference sources.json]

第二种模式仅对比可信清单中的链接及发布机构展示名称，全程离线。

每条检查三件事：
1. 链接能打开（记录 HTTP 状态）；
2. 声明的标题出现在页面 <title> 或正文里（政府 CMS 的 <title> 常是栏目名）；
3. snippet 按 6 字切片回查正文，命中率 ≥ 60%（容忍换行与空格差异）。

本机若存在 TLS 中间代理导致证书校验失败，会依次尝试"跳过证书校验""改用 http"，
并在输出里标注——这只影响核验脚本，不影响服务本身。
"""

from __future__ import annotations

import argparse
import html
import json
import re
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "backend" / "app" / "integrations" / "knowledge" / "data" / "curated_sources.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36"

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def clean_text(raw: str) -> str:
    return _WS_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", raw))).strip()


def decode(raw: bytes, headers: dict[str, str]) -> str:
    charset = ""
    match = re.search(r"charset=([\w-]+)", headers.get("content-type", ""), re.I)
    if not match:
        match = re.search(r'charset=["\']?([\w-]+)', raw[:4096].decode("ascii", errors="ignore"), re.I)
    if match:
        charset = match.group(1)
    for candidate in (charset, "utf-8", "gb18030"):
        if not candidate:
            continue
        try:
            return raw.decode(candidate)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _ssl_related(exc: urllib.error.URLError) -> bool:
    reason = exc.reason
    if isinstance(reason, ssl.SSLError):
        return True
    text = str(reason).upper()
    return "SSL" in text or "CERTIFICATE" in text


def _open(url: str, context, timeout: float) -> tuple[int, str]:
    request = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*"})
    with urllib.request.urlopen(request, timeout=timeout, context=context) as response:  # noqa: S310
        headers = {key.lower(): value for key, value in response.headers.items()}
        return response.status, decode(response.read(), headers)


def fetch(url: str, timeout: float = 25.0) -> tuple[int, str, list[str]]:
    notes: list[str] = []
    attempts: list[tuple[str, object]] = [("strict", None), ("unverified", ssl._create_unverified_context())]  # noqa: S323
    if url.startswith("https://"):
        attempts.append(("http", None))
    for mode, context in attempts:
        target = url
        if mode == "unverified":
            notes.append("TLS 证书链异常，已跳过证书校验")
        elif mode == "http":
            target = "http://" + url[len("https://") :]
            notes.append("TLS 握手失败，已改用 http")
        try:
            return (*_open(target, context, timeout), notes)
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                body = exc.read()
            except Exception:  # noqa: BLE001
                pass
            return exc.code, decode(body, {}), notes
        except urllib.error.URLError as exc:
            if not _ssl_related(exc):
                raise
    raise RuntimeError("TLS 多次复核均失败")


def match_ratio(snippet: str, page: str) -> float:
    normalized = clean_text(page).replace(" ", "")
    target = clean_text(snippet).replace(" ", "")
    windows = [target[i : i + 6] for i in range(0, max(len(target) - 5, 1), 6)]
    if not windows:
        return 0.0
    return round(sum(1 for window in windows if window in normalized) / len(windows), 3)


def compare_chat_sources(sources: list[dict], references: list[dict]) -> list[dict]:
    from app.integrations.knowledge.ranking import canonical_url
    from app.integrations.knowledge.zhihu import source_publisher_name

    by_url = {}
    for row in references:
        identity = canonical_url(row.get("url") or "")
        if identity:
            by_url[identity] = row
    checks = []
    for index, row in enumerate(sources, 1):
        identity = canonical_url(row.get("url") or "")
        expected = by_url.get(identity) if identity else None
        checks.append({
            "source_index": index,
            "url_valid": identity is not None,
            "url_matches_reference": expected is not None,
            "reference_id": expected.get("id") if expected else None,
            "publisher_matches": (
                source_publisher_name(row.get("source_name") or "") == expected["publisher"].strip()
                if expected and expected.get("publisher") else None
            ),
        })
    return checks


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", default="")
    parser.add_argument("--chat-response", type=Path, help="离线核对已有聊天响应的来源链接")
    parser.add_argument("--reference", type=Path, default=DATA, help="可信来源清单，默认使用本地演示资料")
    args = parser.parse_args()

    payload = json.loads(args.reference.read_text(encoding="utf-8"))
    if args.chat_response:
        sys.path.insert(0, str(ROOT / "backend"))
        sources = json.loads(args.chat_response.read_text(encoding="utf-8"))["sources"]
        checks = compare_chat_sources(sources, payload["items"])
        result = {"offline": True, "sources": checks,
                  "ok": bool(checks) and all(row["url_matches_reference"] for row in checks)}
        formatted = json.dumps(result, ensure_ascii=False, indent=2)
        print(formatted)
        if args.json:
            output = Path(args.json)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(formatted + "\n", encoding="utf-8")
        return 0 if result["ok"] else 1
    rows = []
    for index, item in enumerate(payload["items"], start=1):
        try:
            status, page, notes = fetch(item["url"])
        except Exception as exc:  # noqa: BLE001 - 单条失败不影响整批
            status, page, notes = 0, "", [f"请求失败：{type(exc).__name__}"]
        title = clean_text(re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I).group(1)) if re.search(
            r"<title[^>]*>(.*?)</title>", page, re.S | re.I
        ) else ""
        ratio = match_ratio(item["snippet"], page)
        declared = clean_text(item["title"]).replace(" ", "")
        title_ok = declared in title.replace(" ", "") or declared in clean_text(page).replace(" ", "")
        ok = status == 200 and ratio >= 0.6 and title_ok
        rows.append({"index": index, "id": item["id"], "url": item["url"], "http_status": status,
                     "snippet_match_ratio": ratio, "title_found": title_ok, "notes": notes, "ok": ok})
        flag = f" ({'；'.join(notes)})" if notes else ""
        print(f"[{index:02d}] HTTP {status} | 摘录 {ratio:.0%} | 标题{'命中' if title_ok else '未命中'}{flag}")
        print(f"     {item['url']}")

    passed = sum(1 for row in rows if row["ok"])
    print(f"\n通过 {passed}/{len(rows)}")
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if passed == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
