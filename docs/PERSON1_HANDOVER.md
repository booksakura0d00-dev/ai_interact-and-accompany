# Person 1 交接说明

交付日期：2026-11-30（Asia/Taipei）。范围依据用户提供的 Person 1 任务说明和原有 `TEAM_PLAN.md`。

## 已完成

- FastAPI 服务，健康检查、聊天、确认三条可运行接口，自动 OpenAPI 文档，统一 Pydantic 校验和脱敏错误。
- 可配置的 LLM 协议、确定性 Mock、OpenAI-compatible HTTP 适配器，真实模式缺少关键配置时立即报错。
- 五类基础意图、低置信度追问、多轮上下文、明确确认、否认、纠正、过期确认检测。
- 独立风险规则、模型分类复核、输出风险检查；不会执行外部操作。
- 有 TTL、容量和历史上限的会话存储，同会话并发保护，异常事务回滚。
- 语音和知识的输入输出协议、Mock；无资料与服务异常分开处理。
- 自动测试、人工文字样例、真实 Uvicorn/TCP 闭环脚本、中文启动和接入资料。

原目录只有 `TEAM_PLAN.md`，没有 README、前后端代码或 Git 元数据，因此本次新增工程文件，未更改原分工文档、覆盖其他成员代码、初始化 Git、提交或推送。虚拟环境仅位于项目内 `.venv`。

## 文件导航

| 位置 | 内容 |
| --- | --- |
| README.md、.gitignore、pytest.ini | 启动入口、排除私密文件、测试配置 |
| backend/requirements.txt、requirements-lock.txt、.env.example | 依赖范围、实测锁定版本、无密钥配置模板 |
| backend/app/config.py、main.py | 配置与应用装配 |
| backend/app/api/routes/health.py、chat.py | HTTP 接口 |
| backend/app/schemas/ | Chat、Intent、Knowledge、错误公共契约 |
| backend/app/core/dialogue.py、intent.py、sessions.py、safety.py、errors.py | 核心业务、状态与安全 |
| backend/app/core/llm/ | 模型协议、Mock、兼容适配器 |
| backend/app/integrations/speech/、knowledge/ | 其他成员接入接口和 Mock |
| backend/tests/ | API、模型适配器、会话、模块契约、人工场景测试 |
| scripts/smoke_test.py | 独立 Uvicorn 子进程真实 HTTP 验证 |
| docs/ARCHITECTURE.md、interfaces.md、PERSON1_HANDOVER.md、VERIFICATION.md | 架构、契约、交接、验收证据 |
| frontend/README.md、presentation/README.md | 成员工作入口，仅说明文件 |

## 各成员现在可以开始

| 成员 | 立即可做 | 集成时应提供 |
| --- | --- | --- |
| Person 2 | 在 speech/ 实现 ASR/TTS 协议；用人工转写 Mock 验证下游；与 Person 4 约定录音上传 | 编码、大小/时长、错误和超时、环境配置、测试样例及语音使用许可 |
| Person 3 | 在 knowledge/ 实现真实检索与来源筛选，用 KnowledgeResult 返回；独立验证无结果和不可用 | 可核查来源、摘要一致性、权限/配额/展示规则、异常和通俗化测试 |
| Person 4 | 按 `/docs` 和接口文档开发输入、回答、来源、追问与修改界面 | 大字/对比度/键盘可用性、Mock 标签与 warnings、错误状态、CORS 地址、运行说明 |
| Person 5 | 使用人工 scenarios.json 与 smoke_test.py 记录正常、模糊、错误、风险场景；准备真实验证计划 | 预期与实际、问题复现步骤、素材许可、路演中准确区分 Mock 和真实能力 |

其他成员的真实业务模块及完整前端均没有被代做。共享契约变更请同步调用方、OpenAPI 示例与测试。当前目录不是 Git 仓库，团队可自行决定初始化本地仓库或迁入共同仓库，再按 `TEAM_PLAN.md` 的短分支和 PR 约定协作。

## 决策与未完成事项

1. 首个演示主题选择社区通知、手机字体和图书馆；均为人工 Mock，不存在伪造的知乎来源 URL。
2. 默认使用内存会话和单 worker，便于本地演示。正式多人或公网服务需认证、用户绑定、持久化/共享会话、限流、删除与隐私策略。
3. 真实 LLM 没有配置密钥或发起计费请求；只用 HTTP MockTransport 验证协议和错误路径。待选定模型后验证 JSON 输出、延迟、成本、上下文和中文表现。
4. 知识服务、ASR/TTS、适老界面、真实来源打开验证、真实用户评估和整队最终 MVP 验收未完成。本次通过的是 Person 1 底座验收。
5. Mock 的关键词规则和风险规则覆盖有限，既可能误判也可能漏判。确认后的模型改写仍需结合真实模型评估，不宣称医学安全、事实完全正确或方言普遍准确。
6. 当前依赖版本已锁定并测试。Starlette 对 TestClient 使用 httpx 发出弃用提醒，后续升级测试栈时评估迁移；本次没有引入第二套 HTTP 客户端。

## 赛事规则核对记录

已阅读本地知乎技能的 `references/hackathon.md`、项目分工及工作区技术指南。技能资料列有赛程、原创要求和交付流程，但本次没有找到明确允许或禁止提前编写这类工程代码的条款。尝试访问 [S3 官方开发者手册](https://pcnsiq9mmnww.feishu.cn/wiki/W1DVwHiJSigXq1k6ys7cHTuOnBe) 未能成功读取，不能声称已核实当前全部规则。

本次根据用户明确要求完成本地工程搭建；未报名、发布或提交作品，也未将代码伪称为比赛开始后完成。Person 1 在用于参赛前须向主办方确认提前开发、第三方组件和 AI 辅助代码的允许范围，保留本次对话与开发记录，并按规则决定哪些内容可提交。未替用户联系主办方。

技术指南中有一处示例建议把鉴权信息写入源码，本工程遵循用户明确要求，采用环境变量和 `.env`，没有照搬该做法。

## 推荐学习顺序

先在 `/docs` 发一条消息，观察 JSON；再看 `schemas/chat.py` 理解数据；接着看 `api/routes/chat.py` 和 `core/dialogue.py`；最后看 `sessions.py`、`llm/provider.py` 与测试。对照一条“社区→那个→确认→修改手机”的完整流程，比逐行阅读全部代码更容易理解。
