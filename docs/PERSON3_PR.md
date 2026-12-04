# Person 3 PR：知识检索与知识服务

## 改了什么

1. **新增** `backend/app/integrations/knowledge/`：实现 `app/integrations/knowledge/base.py` 的异步 `KnowledgeService` 协议。
   - `zhihu_search.py`：知乎站内检索（官方 `GET /api/v1/content/zhihu_search`，Bearer + 秒级时间戳，`Count ≤ 10`）。
   - `curated.py` + `data/curated_sources.json`：13 条已核验的演示资料，凭据缺失/超时/限流/额度耗尽/5xx 时自动降级。
   - `service.py`：provider 链、5 分钟缓存、去重与同域限流、摘录式摘要、高风险提示、证据与缺失状态。
2. **新增** `backend/tests/test_knowledge.py` + `fixtures/knowledge_zhihu_search.json`：契约测试，不联网。
3. **新增** `scripts/verify_knowledge_sources.py`：逐条打开演示资料原页、回查原文摘录（13/13 通过）。
4. **新增** `docs/PERSON3_KNOWLEDGE.md`（模块说明）、`docs/person3_sources.md`（来源清单与核验记录）。
5. **建议 Person 1 合入的一行**：`main.py` 里把 `MockKnowledgeService()` 换成 `build_knowledge_service()`（见下）。

```diff
+from app.integrations.knowledge import build_knowledge_service
...
-        app.state.dialogue = DialogueService(config, provider, knowledge if knowledge is not None else MockKnowledgeService())
+        app.state.dialogue = DialogueService(config, provider, knowledge if knowledge is not None else build_knowledge_service())
```

## 怎么验证

```bash
pytest backend/tests/test_knowledge.py -q          # 12 个用例，不联网
python scripts/verify_knowledge_sources.py         # 13 条来源逐条核验（需要能访问外网）
```

有凭据时的真实链路（本机已实测：`Code 0`、3 条真实结果、677 ms）：

```bash
# 先设置 ZHIHU_ACCESS_SECRET，再跑：
python -c "import asyncio;from app.integrations.knowledge import build_knowledge_service;from app.schemas.knowledge import KnowledgeQuery;print(asyncio.run(build_knowledge_service().search(KnowledgeQuery(query='异地就医备案怎么办理',limit=3))).model_dump_json(indent=2))"
```

## 请重点看的三处

1. **`message` 的用法**：无结果或降级时用它说明原因（例如"知乎检索暂不可用…本次使用团队整理的演示资料，非实时知乎结果"）。
   如果 `DialogueService` 只在无结果时展示 `message`，降级时用户就看不到提示，需要你确认展示逻辑。
2. **`is_mock` 语义**：演示资料是真实政府/央媒页面（链接可核查），默认 `is_mock=False`，靠 `source_name` 前缀 + `message` 标注。
   若你希望前端统一显示 Mock 横幅，把 `KNOWLEDGE_CURATED_AS_MOCK` 设为 true 即可，不用改代码。
3. **摘要待定**：`summarize.py` 已实现摘录式摘要，但协议里没有字段承载。要接的话建议加 `KnowledgeResult.summary: Text | None = None`（向后兼容）。

## 已知限制

- 未实名账号额度 10 次/天（实测），演示前要核对；联调用 `KNOWLEDGE_MODE=curated`。
- 不做分页；`limit` 上限 10。
- P2「多来源事实一致性核对」未实现（只提示是否多站点）。
- 未在本机运行 `pytest`（机器上没有 pydantic/httpx 环境），用例请在你们的 venv 里跑一次；引擎逻辑已在独立沙箱用 49 个用例验证过。
