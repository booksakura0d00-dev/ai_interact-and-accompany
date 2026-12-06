# 模块与 HTTP 接口 v0.1

本文件是 Person 1 提供的第一版联调契约，尚未声称已由其他成员确认。默认 API 根地址 `http://127.0.0.1:8000`。请求为 UTF-8 JSON。类型和完整默认值同时可在 `/docs` 与 `/openapi.json` 查看。

## Person 4：HTTP 接口

`GET /health` 返回 200：

```json
{"status":"ok","version":"0.1.0","llm_mode":"mock","session_storage":"memory_single_worker"}
```

这是进程存活检查，不代表真实模型或知乎服务已连通。

`POST /api/v1/chat` 请求：

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| text | string | 是 | 去除首尾空白后 1–2000 字符，不接受纯空白 |
| session_id | UUID string 或 null | 否 | 省略或 null 新建会话；已有 ID 不存在时返回 404 |

```json
{"text":"查询社区活动通知"}
```

`POST /api/v1/confirm` 请求：

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| session_id | UUID string | 是 | 对话响应中返回的 ID |
| confirmation_id | UUID string | 是 | 最新待确认问题的 ID |
| confirmed | boolean | 是 | 必须是真正 JSON true/false，不能是字符串 |
| corrected_text | string 或 null | 否 | 1–2000 字符；修改时 confirmed 必须为 false |

`confirmed=false` 且没有更正文本：否认当前候选，继续补充需求。`confirmed=true` 且 `can_confirm=false`：不会凭空生成候选，仍请求补充。两个请求模型均拒绝未声明的额外字段。

确认候选不代表条件齐全。确认后若仍缺信息，返回 `needs_clarification` 和 `can_confirm=false`，前端应引导输入补充内容，不能继续用“是的”代替缺项。可用 `/chat` 提交补充，或 `/confirm` 提交 `confirmed=false` 和 `corrected_text`。局部修正保留任务背景，明确新请求才切换任务；每轮追问仍返回新的 confirmation_id。请求及响应字段未改变。

两条 POST 共用 200 响应格式：

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| status | answered / needs_clarification | answered 表示本轮处理完毕，也包含无资料、服务能力边界或风险提示 |
| session_id | UUID string | 后续请求必须保存 |
| turn | integer | 本会话成功处理的轮次数；失败不增加 |
| message | string | 主要展示文字，可包含换行 |
| intent | object | 意图分析，字段见下表 |
| confirmation_id | UUID string 或 null | 追问编号；已回答时为 null |
| can_confirm | boolean | 是否有可供用户确认的明确候选 |
| sources | array | 来源列表；无来源时为空 |
| warnings | string array | Mock、无资料、风险或功能限制说明，前端应展示 |
| is_mock | boolean | 本轮使用 Mock 模型或 Mock 证据时为 true |

意图结构：`category` 为 knowledge（知识）、information（查询）、service（操作）、unclear（需澄清）、high_risk（高风险）；`summary` 为简述；`confidence` 为 0–1 数值（不是经校准的准确概率）；`needs_confirmation` 为 boolean；`clarification_question` 和 `query` 为字符串或 null。不要用 confidence 一项决定界面行为，以 status/can_confirm 为准。

带历史候选的追问示例（UUID 仅为格式示例，运行时使用真实返回值）：

```json
{
  "status":"needs_clarification",
  "session_id":"81c86e86-60c1-40c5-a80b-d1fd127f904d",
  "turn":2,
  "message":"您想继续了解“查询社区活动通知”吗？如果不是，请告诉我想问的事情。",
  "intent":{
    "category":"unclear","summary":"需要确认您想了解的内容","confidence":0.35,
    "needs_confirmation":true,
    "clarification_question":"您想继续了解“查询社区活动通知”吗？如果不是，请告诉我想问的事情。",
    "query":"查询社区活动通知"
  },
  "confirmation_id":"ce73836a-48d9-46f9-b866-4efc8981d6ea",
  "can_confirm":true,"sources":[],
  "warnings":["包含 Mock 模式或人工演示数据，不能视为真实模型能力或实时检索结果。"],
  "is_mock":true
}
```

前端建议：追问时大字显示 message；`can_confirm=true` 时显示“是的”与“改一下”；否则提供补充输入。请求处理中禁用重复提交。收到 404 时提供“重新开始”；收到 409 时保留已有文本并使用最新问题。显示 Mock 标签和 warnings；仅为不为 null 的来源 URL 创建链接。默认允许 `localhost:5173` 与 `127.0.0.1:5173`，其他前端地址在 `.env` 的 `CORS_ORIGINS` JSON 数组中配置并重启。

## 错误契约

```json
{"status":"error","error":{"code":"KNOWLEDGE_TIMEOUT","message":"资料查询超时，请稍后重试。","retryable":true}}
```

错误中的 `code`、`message`、`retryable` 均必有。错误响应没有可提交的新会话状态；前端保留原状态。HTTP 状态不是 200 时按错误对象处理。

| HTTP | code | 处理 |
| --- | --- | --- |
| 422 | VALIDATION_ERROR | 校正字段、空白、长度或 UUID |
| 404 | SESSION_NOT_FOUND | 会话不存在或过期；重新开始 |
| 409 | STALE_CONFIRMATION / NO_PENDING_CONFIRMATION | 不重放旧确认 |
| 409 | SESSION_BUSY | 等上一条处理完成 |
| 503 | SESSION_CAPACITY | 稍后重试 |
| 504 | LLM_TIMEOUT / KNOWLEDGE_TIMEOUT | 保留输入，提示重试 |
| 503 | LLM_UNAVAILABLE / KNOWLEDGE_UNAVAILABLE | 检查服务配置；按 retryable 决定是否允许重试 |
| 502 | LLM_INVALID_RESPONSE | 模型输出未满足契约 |
| 502 | LLM_OUTPUT_TRUNCATED | 输出被截断；调整 token 上限或思考配置后再人工重试 |
| 500 | INTERNAL_ERROR | 通用脱敏错误，联系维护者 |
| 404/405 等 | HTTP_ERROR | 路径或方法错误 |

上游 POST 不自动重试，避免重复计费；前端也不应无限重试。

## Person 3：知识模块

位置 `backend/app/integrations/knowledge/`。实现如下异步协议，然后在 `create_app(knowledge=YourKnowledgeService())` 注入；生产入口可在 `main.py` 中将默认 Mock 构造器替换为团队选定实现。接口变更需同步此文档和测试。

```python
from app.core.errors import AppError
from app.schemas.knowledge import KnowledgeQuery, KnowledgeResult

class YourKnowledgeService:
    async def search(self, request: KnowledgeQuery) -> KnowledgeResult:
        # request.query: 1–2000 字符；request.limit: 1–10，默认 3。
        # 接入真实检索后返回经过核查的 Source；本示例不虚构检索结果。
        return KnowledgeResult(results=[], is_mock=False, message="没有找到相关资料。")
        # 服务不可用时应抛出：
        # raise AppError("KNOWLEDGE_UNAVAILABLE", "资料服务暂时不可用。", 503, True)
```

Mock 输出实例：

```json
{
  "results":[{
    "title":"手机字体设置（人工 Mock）",
    "snippet":"演示步骤：打开手机设置，找到显示或字体选项，再调大字号。具体名称因手机而异。",
    "source_name":"本地人工联调样例（非知乎检索）",
    "url":null,"is_mock":true
  }],
  "is_mock":true,"message":null
}
```

每个 Source 必含非空 `title/snippet/source_name`；每项最多 2000 字符。真实来源 `is_mock=false` 时必须提供 `url`，类型为 HTTP(S) URL；Mock 可为 null。`results` 最多 10 项。`KnowledgeResult.is_mock` 表示检索模式，任何 Mock 来源也会令最终响应带 Mock 标签。无结果返回空列表。严格知乎模式下的异常走统一错误结构；auto 模式使用演示资料降级时，检索状态随聊天 warnings 返回。外层默认 25 秒超时，适配器内部也应设连接与读取超时。

Person 3 继续负责知乎权限、配额、展示规则、来源与摘要一致性，以及真实通俗化质量。目前 Person 1 的 LLM.answer 只完成最小证据组织；如需迁移到专门知识解释服务，先共同更新协议。

## Person 2：语音模块

位置 `backend/app/integrations/speech/`。以下路由由 FastAPI 装配，能力、上传和播放细节见 [语音交付说明](PERSON2_SPEECH.md)。

| HTTP 接口 | 请求和响应 |
| --- | --- |
| GET /api/v1/speech/capabilities | JSON，提供可用状态、允许的录音格式和大小 |

能力响应保留既有字段，并增加 `max_recording_seconds`、`request_timeout_ms` 和 `provider_status`。`asr_enabled` 与 `tts_enabled` 反映本地配置可用性。`provider_status.asr` 与 `provider_status.tts` 为 `not_checked`、`ok` 或 `error`，反映当前进程的最近一次语音服务处理状态。启动和能力查询本身不发起上游请求。
| POST /api/v1/speech/transcribe | multipart/form-data 的 `audio` 文件和可选 `media_type`、`language_hint`，返回 ASRResult；有结构化错误时降级文字，转写成功后由用户核对并发送 |
| POST /api/v1/speech/synthesize | JSON `text`、可选 `speed`，成功返回 WAV 或 MP3 字节和 `X-Speech-Is-Mock`，失败返回统一错误结构 |

```python
from app.integrations.speech.base import ASRRequest, TTSRequest
from app.integrations.speech.mock import MockSpeechService

async def demo():
    speech = MockSpeechService(transcript="人工样例：手机字体怎么调大")
    recognized = await speech.transcribe(
        ASRRequest(audio=b"synthetic-test", media_type="audio/wav", language_hint="zh")
    )
    # recognized.is_mock=True，text 是注入样例，confidence=None，不是真的识别。
    # 经用户核对后将 recognized.text 传给 /api/v1/chat。
    spoken = await speech.synthesize(TTSRequest(text="请阅读文字回答", speed=0.8))
    # Mock TTS 返回 TTS_NOT_CONFIGURED，不生成虚构音频地址。
```

| 模型 | 字段约定 |
| --- | --- |
| ASRRequest | audio 必填 bytes，1 字节至 5 MiB；media_type 必填 audio/wav、audio/mpeg 或 audio/webm；language_hint 可选，最长 50 字符 |
| ASRResult | text 与 error 必须二选一；confidence 可选 0–1，不能强行编造；is_mock 必有默认 false |
| TTSRequest | text 必填 1–2000 字符；speed 默认 1，范围 0.5–2 |
| TTSResult | audio 与 error 必须二选一；有音频时需要非空 bytes 与 media_type；is_mock 标记模式 |

`error` 与 HTTP ErrorDetail 同形。默认 Mock ASR 返回 `ASR_NOT_CONFIGURED`；显式注入 transcript 时才返回人工文本；Mock TTS 返回 `TTS_NOT_CONFIGURED`。真实服务必须检查实际编码和内容，而非仅相信 MIME 声明。Qwen 请求使用后端凭据。语音总期限覆盖模型响应和 TTS 音频下载。浏览器按能力返回的时长结束录音，后台校验 PCM WAV 时长，上传 WebM/MP3 仍受大小和上游音频规格限制。

## Person 5：人工样例与验证入口

`backend/tests/fixtures/scenarios.json` 提供普通、断续、模糊、不完整、无结果与高风险人工文本，`test_scenarios.py` 会实际执行它们。仅为 Mock 的可复现测试，不是老人样本，也不是准确率评估。可先复制样例做更多场景，记录输入、步骤、预期、实际、责任人与复测结果。真实音频与访谈需另行取得许可并保存在被忽略的私有位置。
