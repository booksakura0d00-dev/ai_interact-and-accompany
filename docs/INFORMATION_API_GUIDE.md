# 信息理解 API 使用说明

资料模型支持独立配置。外部模式向模型发送内置模拟资料，粘贴的用户资料沿用本地处理。文档请求和响应字段见 backend/app/schemas/document.py。

## 1. 启动与调用顺序

在项目根目录运行 PowerShell：

```powershell
$env:LLM_MODE = 'mock'
$env:DOCUMENT_LLM_MODE = 'mock'
.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000 --workers 1
```

打开 `http://127.0.0.1:8000/docs`。以上只设置当前进程环境，不修改 `.env`。单进程、单事件循环、单 worker 是当前内存 Store 的约束。不得用多个 worker 共同承载这些会话。

资料流程默认独立装配本地 MockLLM 和 MockDocumentKnowledgeService；不跟随旧聊天的真实模型设置。`DOCUMENT_LLM_MODE=openai_compatible` 时装配真实 Provider，复用现有 LLM_API_KEY、LLM_BASE_URL、LLM_MODEL 等参数。旧 `/api/v1/chat`、`/api/v1/confirm` 继续只按 LLM_MODE 配置工作。任何调用失败都不会自动回退 Mock。

### 1.1 DeepSeek 模拟资料联调

已配置现有 DeepSeek 密钥、官方地址和 deepseek-flash 后，可在新启动终端中设置：

```powershell
$env:DOCUMENT_LLM_MODE = 'openai_compatible'
$env:LLM_JSON_MODE = 'true'
$env:LLM_THINKING = 'disabled'
.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000 --workers 1
```

这些变量只影响该终端启动的进程；已有服务需重新启动。不要在代码或报告中填写密钥。本次实现没有修改本地 `.env`；也可自行添加不含密钥的 `DOCUMENT_LLM_MODE=openai_compatible` 配置。

外部模式仅允许下文 `mode=search` 得到的**内置星灯社区模拟阅读通知**：后端同时校验来源元数据、标题、原文和完整性，不因 is_mock=true 就放行任意文档。summarize/extract 的 question 必须为 null；ask/explain 只接受以下精确测试问题：

- 几点开始？
- 在什么地方？
- 需要带什么？
- 怎么报名？
- 报名截止时间是什么？
- 活动收费吗？

任意粘贴内容（包括粘贴相同模拟通知）、自由提问、未审查的历史用户消息仍返回 DOCUMENT_REAL_DATA_DISABLED。当前选择范围内的旧历史用户消息逐条检查；发给外部模型的助手历史使用固定说明替代，保留问题顺序，不导出任意旧回复。存储的完整历史不改写。此机制是封闭模拟实验，不是通用 PII 脱敏或用户知情授权，也不代表开放了完整自由多轮真实模型产品。

真实模型加模拟资料的正确 provenance 为 `llm_mode=openai_compatible`、`contains_mock_documents=true`、`is_mock=true`。可以用 `scripts/smoke_document_deepseek.py --live` 做最多两次真实调用；脚本会明确区分调用链通过与预期事实回答通过，且只保存模拟数据和脱敏调用元数据。

下面的请求示例中，需使用当前服务返回的 session_id 和 snapshot_id。

## 2. 资料载入

`POST /api/v1/documents`，`Content-Type: application/json`。

本地模拟搜索：

```json
{"mode":"search","query":"模拟社区阅读会","limit":1}
```

默认适配器仅用于演示，命中“模拟”“社区”“阅读”时返回虚构阅读通知，其余返回 `no_results`；不是互联网搜索。`limit` 为 1～3，默认 3。

粘贴示例（全部为虚构资料）：

```json
{
  "mode":"provided_text",
  "documents":[{
    "title":"模拟通知",
    "text":"【模拟资料】阅读活动定于2026年12月10日09:00在星灯社区二楼举行。",
    "completeness":"full"
  }]
}
```

两种模式均可提供 `session_id` 复用既有会话；省略或 null 建立新会话。`provided_text.documents` 为 1～3 项；`title`、`url` 可省略/null；`completeness` 为 full/excerpt/unknown，默认 unknown，不能填 null。原文不去空白、不改换行；单份不超过 12000 个 Unicode 码点、100 段。

粘贴来源始终由后端设为 `user_provided`、`unverified`，即使文字写着“模拟”，也不能据此让客户端自报 `is_mock` 或 `verified`。full 只表示用户声明全文，不代表来源真实或字段齐全。`contains_mock_documents` 与 `provenance.llm_mode` 是两个独立维度。

响应 `DocumentLoadResponse`：

| 字段 | 联调处理 |
| --- | --- |
| schema_version | 1.0 |
| status | loaded / partial / no_results / source_unavailable |
| session_id | 后续问答和原文查询使用 |
| snapshot_id | loaded/partial 为固定快照 ID；无资料时为 null |
| documents | DocumentDisplay 数组；保留每项 document_ref 的完整三元组 |
| failures | 固定的失败来源及可公开错误；partial 时必须展示 |
| message | 可公开说明，不代替事实答案 |
| contains_mock_documents | 标记资料是否含模拟来源 |

`no_results` 表示检索无匹配，`source_unavailable` 表示存在失败来源但没有可用正文；两者是 HTTP 200 领域结果，不生成空快照，也不覆盖已有资料。超时等技术错误使用 ErrorResponse。载入成功只负责保存原文，理解在独立请求完成。

## 3. 摘要、提取、解释与后续问答

`POST /api/v1/document-chat`：

```json
{
  "session_id":"<本次返回的 session_id>",
  "snapshot_id":"<本次返回的 snapshot_id>",
  "selected_documents":[{
    "document_id":"<documents[0].document_ref.document_id>",
    "version":"<documents[0].document_ref.version>",
    "content_sha256":"<documents[0].document_ref.content_sha256>"
  }],
  "operation":"summarize",
  "question":null
}
```

上述尖括号是待替换占位符，使用完整实际值才能通过验证。`operation` 为 summarize/extract/explain/ask；`question` 键必须存在，summarize/extract 可以 null，ask/explain 必须是 1～2000 字符文字。后续提问复用相同 ID 和 DocumentRef，改为 `"operation":"ask","question":"需要带什么？"`。

返回 `DocumentChatResponse`：`schema_version`、`session_id`、资料专用 `turn`、完整 `result: UnderstandingResult`。`result` 含摘要、答案、事实、行动、issues、证据、来源和生成说明。不要将 `partial_answer` 当技术失败：演示通知未提供所有摘要字段时，首次摘要实际返回 partial_answer；三个具体问题（时间、地点、材料）实际返回 answered。

继续追问只读固定原文和有界资料历史，不再次搜索。显式换 `snapshot_id` 或 `selected_documents` 即切换资料范围，清理旧资料历史/待补充项/最近结果；失败会回滚到切换前状态。旧快照仍可在同会话有效期内显式重新选择，不能隐式切到最新版本。

口头“改成周日”不会修改原文或把周日变成证据。补充新原文需要再次载入、生成新版本；只回答“是”不能消除 missing/conflicting。

## 4. 原文查询与 Person 4 展示

```text
GET /api/v1/document-snapshots/{snapshot_id}?session_id={session_id}
```

返回既有 `SnapshotView`：`snapshot`、`documents`（全文、段落、来源、版本）、`failures`。查询只读，不续期、不搜索；所属会话中的旧快照仍可查询。归属不符返回不存在，不返回其他会话原文。

**按本次人工确认，不增加 fact_id/evidence_id 查询参数。** GET 仅接受一次 session_id，其他参数返回 422。引用定位在现有响应内完成：

1. `GroundedText.fact_ids` 或行动项的 fact_ids 找到 `important_facts`。
2. 事实的 evidence_ids（冲突候选也有证据）找到 `result.evidence`。
3. 用 evidence.document_ref 的 ID、version、SHA-256 对应 SnapshotView.documents。
4. 展示 evidence.quote；需要高亮时用 paragraph_id、start_char/end_char 定位原文。

偏移为从 0 开始、左闭右开的 Unicode 码点。JavaScript 应使用 `Array.from(raw_text).slice(start_char,end_char).join('')`，不能直接按 UTF-16 索引切片。原文一律纯文本展示，不能执行 HTML 或资料内指令。

展示分区：plain_summary、answer、important_facts、action_items、issues、sources。supported 表示“原文写明”，不是现实事实已核实；missing 仅表示选定且声明完整的资料未写明；unknown 表示尚不能确定；conflicting 并列列出候选。部分来源失败必须保留 source_warning，不能说“所有来源均未提供”。模型解释与 source_statement 分开展示，不能把解释当原文引句。资料缺项时引导补充原文或核实，不复用旧确认接口的“是/否”按钮。

前端保存本轮完整 UnderstandingResult 即可解析其证据；服务端只保存最近结果，不提供无限历史结果查询。展示 Mock 模型和模拟资料各自标签，完整性声明与核验记录分别展示。

## 5. Person 3 服务端适配约定

接入点在 Person 1 的 `core/document_sources.py`，旧 KnowledgeService.search 不变；本批没有修改 Person 3 模块。

```python
async def fetch_documents(request: KnowledgeQuery) -> DocumentFetchResult:
    ...

# 服务端组装时注入已有适配器实例：
app = create_app(document_source=adapter)
```

HTTP 仍只允许 provided_text/search，不新增客户端直接上传 DocumentInput 的模式。DocumentInput 是可信服务端适配边界，防止客户端伪造核验状态。

交付 `DocumentFetchResult(status, documents, failures, message)`：ok/partial/no_results/unavailable 与实际数组一致，documents/failures 各最多 3 项；返回文档数不能超过请求 limit。每项 DocumentInput 提供：

- `source: SourceMetadata`（稳定 source_id、origin、上游 source_version、发布者/链接/核验说明等；未知为契约允许的 null）。
- `title`、`title_is_generated`、`raw_text`、`paragraphs`（无精确段落时 null）。
- `retrieved_at`（带时区）、`completeness`、`revision_inputs`（无替代关系为空数组）。

后端按 `(origin, source_id)` 识别同会话既有逻辑资料，生成新内部 version/哈希；不按标题或日期猜同一事件。每次接受新的获取结果都建新快照及固定 failures，旧记录不得替换。明确修订通过既有 RevisionInput 映射，找不到唯一旧版本返回 DOCUMENT_REVISION_UNRESOLVED，不能编内部 ID。

失败来源只进 SourceFailure，不造空 Document。完整服务失败可抛经脱敏 AppError，保留其状态码与 retryable；单来源失败返回 partial/unavailable。适配器负责保证 message、error.message、URL 可公开、不含密钥或敏感正文。旧 Source.snippet 不能直接当完整原文。不得为了接入真实来源而绕过资料外发门禁。

## 6. 生命周期、限制与错误

代码默认：TTL 1800 秒、总会话 500、每类历史最多 20 条消息（不是 20 轮）。可由现有 Settings 调整；资料模型历史还受既有请求最多 20 条限制。每会话最多 3 个文档版本、2 个快照、正文总计 36000 码点；超限拒绝，不淘汰/截断旧资料。

成功事务续期，共享 Store 中旧聊天成功也会续期；原文读取不续期。no_results/source_unavailable 是成功返回的领域事务，可建立空会话或续期，但不改变旧资料选择。模型/校验/提交异常不续期、不增加轮次、不提交半状态。同会话繁忙返回 409，其他会话可继续。过期在后续访问时清理；重启丢失内存资料，需重新载入。

| HTTP / code | 处理建议 |
| --- | --- |
| 404 SESSION_NOT_FOUND | 会话无效或到期，重新开始 |
| 404 DOCUMENT_SNAPSHOT_NOT_FOUND | 快照缺失或归属不符，重新选择/载入 |
| 409 SESSION_BUSY | 等当前请求完成后重试 |
| 409 DOCUMENT_CAPACITY | 新建会话或减少资料，不悄悄删除旧快照 |
| 422 VALIDATION_ERROR | 修正请求字段/长度/UUID；禁止额外字段 |
| 422 DOCUMENT_INPUT_INVALID | 原文机械分段等入库校验失败，修正后重新提供 |
| 422 DOCUMENT_REAL_DATA_DISABLED | 未显式启用外部模式，或输入不在服务端批准的模拟范围内 |
| 422 DOCUMENT_EVIDENCE_INVALID | 所选 DocumentRef 不属于请求快照 |
| 422 DOCUMENT_SUBJECT_UNCERTAIN / DOCUMENT_REVISION_UNRESOLVED | 分别选择资料或修正服务端修订关系 |
| 502 DOCUMENT_SOURCE_INVALID | 来源输出违反契约，未提交 |
| 502 LLM_INVALID_RESPONSE / DOCUMENT_EVIDENCE_INVALID | 模型对象/原文引用未通过验证，旧状态保留 |
| 504 LLM_TIMEOUT / KNOWLEDGE_TIMEOUT | 有界超时，旧状态保留，可重试 |
| 503 SESSION_CAPACITY | 总会话已满，稍后重试 |
| 500 INTERNAL_ERROR / DOCUMENT_STATE_INVALID | 内部异常或状态不一致，不能当作已回答 |

技术错误沿用 `{"status":"error","error":{"code":"…","message":"…","retryable":false}}`，retryable 按实际错误返回。异常日志只记录异常类型，不记录原文或密钥。

会话 UUID 用于当前原型的会话归属校验。服务退出后，内存会话随之清空。
