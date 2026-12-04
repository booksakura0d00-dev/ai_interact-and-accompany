# Person 3：知识检索与知识服务

> 位置：`backend/app/integrations/knowledge/`
> 契约：`docs/interfaces.md` 的「Person 3：知识模块」+ `app/integrations/knowledge/base.py`
> 状态：实现完成，引擎部分 49 个用例已通过；适配层 pytest 用例待在团队 venv 里跑一次

## 1. 它做什么

把"老人问一句话"换成"一组可核查的来源"：

```
query → 知乎站内检索（官方 API）→ 去重/同域限流/截断 → KnowledgeResult(results=[...])
                    ↓ 凭据缺失 / 超时 / 限流 / 额度耗尽 / 5xx
                 团队整理的 13 条已核验演示资料（明确标注"非实时知乎结果"）
```

- **真实来源一定有链接**：`Source.url` 是带 `utm_medium=openapi_platform` 溯源参数的原始地址，不剥离、不伪造。
- **无结果不是错误**：返回 `results=[]` + `message`，让上层能区分"查不到"和"服务坏了"。
- **不可用必须报错**：抛 `AppError`（`KNOWLEDGE_UNAVAILABLE` 503 / `KNOWLEDGE_TIMEOUT` 504），绝不返回空成功。
- 大模型通俗回答仍由 `LLM.answer` 负责；本模块只保证来源真实、可核查、字段完整。

## 2. 文件

```
backend/app/integrations/knowledge/
├── __init__.py          对外入口：ZhihuKnowledgeService / build_knowledge_service / RetrievalEngine
├── zhihu.py             适配层：实现异步 Protocol，把引擎结果映射成 KnowledgeResult
├── service.py           引擎：provider 链 + 缓存 + 降级 + 摘要 + 风险 + 证据
├── providers/
│   ├── zhihu_search.py  知乎站内检索（官方 HTTP API，Bearer + 秒级时间戳）
│   └── curated.py       演示资料通道（本地 JSON，带回查核验记录）
├── config.py            KNOWLEDGE_* / ZHIHU_* 配置，读 backend/.env
├── ranking.py           去重、同域限流、相关性打分（防答非所问）
├── summarize.py         摘录式通俗摘要（逐句可溯源，暂未接入协议，见第 6 节）
├── safety.py            高风险识别（用药/诈骗/理财/政策）
├── text.py              中文清洗、切句、二元组相关性
├── errors.py            错误码与上游 Code 映射
└── data/curated_sources.json   13 条已核验演示资料
```

## 3. 接线（Person 1 只需改 `main.py` 一行）

```python
# main.py 顶部
from app.integrations.knowledge import build_knowledge_service

# create_app 的 lifespan 里
app.state.dialogue = DialogueService(config, provider, knowledge if knowledge is not None else build_knowledge_service())
```

没有 `ZHIHU_ACCESS_SECRET` 时会自动使用演示资料，接口照常可用，不会启动失败。

## 4. 配置（追加到 `backend/.env.example`）

```dotenv
# ---- Person 3 知识模块：默认无凭据，自动使用团队整理的演示资料 ----
# auto=有凭据走知乎站内检索、失败自动降级；zhihu=只走官方；curated=只用演示资料
KNOWLEDGE_MODE=auto
# 知乎开放平台 Access Secret（个人中心申请；不要提交真实值）
ZHIHU_ACCESS_SECRET=
ZHIHU_API_BASE=https://developer.zhihu.com
KNOWLEDGE_TIMEOUT_SECONDS=8
KNOWLEDGE_CACHE_TTL_SECONDS=300
# 演示资料是否对外标 Mock。默认 false：资料真实可核查，只是非实时知乎结果
KNOWLEDGE_CURATED_AS_MOCK=false
```

说明：
- `KNOWLEDGE_TIMEOUT_SECONDS` 要小于 `INTEGRATION_TIMEOUT_SECONDS`（默认 25s），否则外层先超时。
- 同一个问题 5 分钟内命中缓存，不重复消耗额度。
- 未实名账号**每个能力每天只有 10 次**额度（2026-12-04 实测），联调请用 `KNOWLEDGE_MODE=curated`。

## 5. 契约对齐表

| 契约要求 | 实现 |
| --- | --- |
| 异步 `search(KnowledgeQuery) -> KnowledgeResult` | `zhihu.py`，内部 `asyncio.to_thread` 调同步引擎，不阻塞事件循环 |
| 真实来源必须带 http(s) 链接 | 缺链接的来源直接丢弃（`test_source_without_url_is_dropped`） |
| 每个 Source 必含非空 title/snippet/source_name | `source_name`：`知乎站内 · 作者` / `演示资料（非实时知乎）· 机构` |
| `results` 最多 10 项 | 取 `min(request.limit, 10)` |
| 无结果返回空列表 | `results=[]` + `message`，不抛异常 |
| 不可用不能伪装成空结果 | 抛 `AppError(..., 503/504)`；上游正文与密钥都不进错误文案 |
| 适配器内部也要有超时 | `KNOWLEDGE_TIMEOUT_SECONDS`，urllib 连接/读取超时；仅对超时/5xx 重试 1 次 |

## 6. 待与 Person 1 确认的两件事

1. **摘要要不要进协议**：`KnowledgeResult` 目前只有 `results / is_mock / message`，摘要在引擎里算好了但没地方返回。
   如果要，建议加可选字段 `summary: Text | None = None`（向后兼容，前端可忽略），我把 `summarize.py` 接上。
   不加也 OK：现在就靠 `LLM.answer` 组织语言。
2. **演示资料要不要标 Mock**：这些是政府/央媒公开页面，链接可核查，只是"非实时知乎检索结果"。
   默认 `is_mock=False` + `message` 说明；如果团队希望前端显示 Mock 标签，把 `KNOWLEDGE_CURATED_AS_MOCK` 设为 true 即可，一行配置。

## 7. 验证

```bash
# 单元/契约测试（不联网，用官方响应样例 + 假引擎）
pytest backend/tests/test_knowledge.py -q

# 演示资料核验（会真的打开 13 个页面，逐条比对原文摘录）
python scripts/verify_knowledge_sources.py

# 有凭据时，看真实链路
python -c "import asyncio;from app.integrations.knowledge import build_knowledge_service;from app.schemas.knowledge import KnowledgeQuery;s=build_knowledge_service();r=asyncio.run(s.search(KnowledgeQuery(query='异地就医备案怎么办理',limit=3)));print(r.model_dump_json(indent=2))"
```

## 8. 已知限制

- 未实名账号每天 10 次额度，一次检索消耗 1 次；演示前请核对剩余次数。
- `limit` 上限 10（官方 `Count` 上限），不做分页。
- 摘要为摘录式（句子取自原文），读起来偏"文件话"，且当前未进协议。
- P2「多来源交叉核对」只做了"是否来自 ≥2 个站点"的提示，**没有做事实一致性比对**，不要在答辩里说已实现。
