# Person 1 工程架构

## 分层与职责

`main.create_app()` 是装配入口：创建配置、LLM、知识服务和对话服务。FastAPI 路由只负责接收 Pydantic 请求并调用对话服务。`schemas` 不依赖路由或业务；`integrations` 只依赖契约；`core` 依赖契约和接口；路由通过 `app.state` 获得服务。没有反向导入主应用的业务模块。

```mermaid
flowchart TD
  A[前端文字或已确认的 ASR 文本] --> B[ChatRequest 校验]
  B --> C[SessionStore 事务与会话隔离]
  C --> D[独立 SafetyPolicy]
  D -->|高风险| E[固定谨慎提示]
  D -->|继续| F[IntentAnalyzer + LLMClient]
  F -->|信息不足或低置信度| G[保存 pending 和 confirmation_id]
  G --> H[前端确认或修改]
  H --> C
  F -->|明确| I[KnowledgeService.search]
  I -->|无资料| J[明确告知无结果]
  I -->|有资料| K[LLMClient.answer]
  K --> L[输出风险检查与 Mock 标记]
  E --> M[ChatResponse]
  J --> M
  L --> M
```

## 对话状态

每个随机 UUID 会话包含：最近消息 `history`、当前工作查询 `last_query`（可能尚缺条件）、待确认意图 `pending`、当前确认编号 `confirmation_id`、成功响应次数 `turn`、访问时间和处理中标记。另有 `awaiting_details` 表示已接受话题但还缺信息，`replacements` 保存有界的当前任务条件替换。`pending is None` 表示等待新问题，否则表示等待澄清。

1. 新消息先检查健康、资金等风险。模型分类和模型给出的 query 也会再次检查；用户确认不豁免风险检查。
2. 没有明确对象：追问，并设置 `can_confirm=false`。有候选且不处于等待补充状态：显示候选确认问题，设置 `can_confirm=true`。Mock 候选来自本会话当前工作查询，不代表该任务的必要条件已经齐全。
3. 每个新追问生成新的确认 UUID。前端必须提交最新编号；旧编号或重复确认返回 409。
4. 用户确认：带有限历史重新分析所有类别的候选。模型仍要求确认、置信度低于阈值、类别不明确或缺 query 时继续追问，进入 `awaiting_details` 并返回 `can_confirm=false`。重复“是的”不会再次调用模型或启动检索；用户必须补充内容。条件齐全后才进入正常处理，风险检查始终保留。
5. 用户否认且未给替代内容：清空当前候选并追问。局部纠正：保留任务及有界历史，将原话追加到历史；“不是 X，是 Y”“把 X 改成 Y”和单个星期条件等明确替换先更新工作查询，再分析。模型若重新引入已否认条件则阻止检索。无法定位替换时明确追问。其他短片段交给模型结合当前任务理解。明确新话题或无共同主题的完整新问题才清理旧任务，保留本轮原话，会话 ID 和 turn 延续。
6. 普通 chat 也接受当前追问后的“是的”“不是”；明确新问题会替换待确认问题。确认按钮推荐走 `/confirm`，它能防止过期确认。

会话使用副本事务：请求失败时不提交历史、候选或 turn；新建会话若失败就移除。对同一会话的并发请求返回 409，其他会话可并行。成功时保留最近 N 条消息。过期会话惰性清理，容量满返回 503，不驱逐正在处理的会话。

模型输入历史和条件替换记录也限制为 N 项，TTL 沿用原配置。任务切换识别为轻量规则（明确话题标记、完整提问及共同主题二字片段），不是通用语义分类器；复杂复合纠正、同义条件和必要信息的业务判断仍需真实模型评估。Mock 仅演示确定替换和简单补充，不宣称理解任意表达。

## LLM 与知识接口

`LLMClient` 是 Python Protocol，提供 `analyze(text, history, last_query)` 和 `answer(query, evidence)`。默认 `MockLLM` 完全离线。`OpenAICompatibleLLM` 实现 Chat Completions 协议子集，解析并校验意图 JSON，不开启工具调用，不自动重试计费请求。网络、超时、鉴权及非法响应映射为可公开错误，丢弃供应商错误正文。

`KnowledgeService.search(KnowledgeQuery)` 返回类型化的资料和来源。Person 3 负责真实检索、来源校验及摘要质量；目前基础回答由 LLM 将提供的摘要组织为短句。无结果不调用回答模型；错误不能伪装为空结果。Mock 来源无原始网页，所以 `url=null`，并标记 `is_mock=true`。接入真实来源时必须给出 HTTP(S) 原始链接。

## 配置、隐私与运行边界

配置用 Pydantic 校验，`python-dotenv` 只读取文件，不修改全局环境；进程环境变量优先。API 密钥使用 `SecretStr`，错误中不回显请求正文、配置输入或上游错误。应用日志只记录未知异常类型。生产环境还需检查部署平台及供应商 SDK 的日志策略。

服务仅为单进程内存版本，默认绑定回环地址。接通真实 LLM 后，当前文字及有限历史会传给所配置供应商；取得用户同意、明确第三方处理与保留期限后再使用真实用户数据。上线前需要增加认证、会话归属校验、删除接口、限流、请求体限制、持久化或共享会话存储及审计。

安全层不提供诊断，也不执行高风险操作。关键词规则与模型均不保证覆盖全部风险，测试覆盖已列举的样例，不等于已验证全部真实表达。来源真实性仍由 Person 3 复核，系统无法仅凭链接保证事实正确。

## 技术依据

测试客户端与 lifespan 使用方式参考 [FastAPI 官方测试说明](https://fastapi.tiangolo.com/tutorial/testing/) 和 [生命周期测试说明](https://fastapi.tiangolo.com/advanced/testing-events/)。兼容适配器的消息格式参考 [OpenAI Chat Completions 文档](https://developers.openai.com/api/reference/resources/chat)；该文档不证明其他供应商完全兼容。
