# AI 适老化信息无障碍助手

本项目是知乎黑客松参赛作品，帮助老年人获取信息、理解资料和进行日常交流。项目集成了 FastAPI 对话与资料阅读、Qwen 语音适配器、知乎检索和适老化网页。以下命令使用离线模式，可体验文字对话、确认与纠正、来源查看和资料阅读。

## 快速启动（Windows PowerShell）

需要 Python 3.10 或更新版本。请在仓库根目录运行。首次启动时创建虚拟环境和安装依赖。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend/requirements-lock.txt
$env:LLM_MODE = 'mock'
$env:DOCUMENT_LLM_MODE = 'mock'
$env:SPEECH_MODE = 'mock'
$env:KNOWLEDGE_MODE = 'curated'
.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

访问 <http://127.0.0.1:8000/docs>，可以直接点开 API、点击 Try it out 并提交 JSON。健康检查：<http://127.0.0.1:8000/health>。用 Ctrl+C 停止服务。不需要激活虚拟环境，也不必修改 PowerShell 执行策略。

直接打开 <http://127.0.0.1:8000/> 会跳转到 `/docs`。聊天界面由另一个 PowerShell 终端启动，见 [前端说明](frontend/README.md)。在浏览器地址栏打开 `/api/v1/chat` 会发送 GET，而聊天接口要求 POST；请在 `/docs` 展开 `POST /api/v1/chat`，点 Try it out，填写 `{"text":"手机字体怎么调大"}` 后点 Execute。修改代码后需要停止并重新启动服务，或在本地开发命令末尾加 `--reload` 自动加载修改。

macOS/Linux 使用 `python3 -m venv .venv`，将上述 Python 路径改为 `.venv/bin/python`。安装文件分为 `requirements.txt`（允许版本范围）与 `requirements-lock.txt`（本次实测完整版本）；团队复现优先使用后者。Python 与平台升级后需重新验证。

## 演示 API

在 Swagger 中调用 `POST /api/v1/chat`：

```json
{"text":"养老金领取资格怎么认证"}
```

保存返回的 `session_id`，随后提交（将占位文本替换成实际 UUID）：

```json
{"text":"昨天说的那个东西","session_id":"替换为返回的 session_id"}
```

收到 `needs_clarification` 后，把返回的两个 ID 原样带到 `POST /api/v1/confirm`：

```json
{"session_id":"实际会话 UUID","confirmation_id":"最新确认 UUID","confirmed":true}
```

如果理解错了：

```json
{"session_id":"实际会话 UUID","confirmation_id":"最新确认 UUID","confirmed":false,"corrected_text":"手机字体怎么调大"}
```

没有上下文时输入“昨天那个东西”，只会请您补充，不会编造“社区活动”。只有 `can_confirm=true` 才适合显示“是的”按钮。完整字段和错误码见 [接口文档](docs/interfaces.md)。

## 运行验证

从项目根目录运行：

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts/smoke_test.py
.\.venv\Scripts\python.exe -m pip check
```

第一条运行自动测试；第二条会在本机临时端口启动真正的 Uvicorn，通过 HTTP 完成问答→追问→确认→纠正，并自动关闭自己启动的进程。上述测试无需真实服务或密钥。

## 配置真实 API

参照 [配置模板](backend/.env.example)，在本机创建自己的 `backend/.env`。模板中的凭据项请填入你自己的值，实际凭据只保存在本机。

- **DeepSeek 对话**使用 `LLM_MODE=openai_compatible`、`LLM_BASE_URL=https://api.deepseek.com` 和已获授权的模型 ID。资料阅读的模型由 `DOCUMENT_LLM_MODE` 独立控制。真实模式下可用「试读示例」体验。
- **Qwen 语音**使用 `SPEECH_MODE=qwen`。需先开通阿里云百炼，并配置与调用地域及业务空间匹配的凭据。见 [语音接口说明](docs/PERSON2_SPEECH.md)。
- **知乎知识检索**使用 `KNOWLEDGE_MODE=auto` 或 zhihu，并配置知乎开放平台授权。见 [知识服务说明](docs/PERSON3_KNOWLEDGE.md)。

用新开的 PowerShell 直接执行上文的 Uvicorn 启动命令，即可使用 .env 中的模式。若沿用离线启动用过的终端，先移除 `LLM_MODE`、`DOCUMENT_LLM_MODE`、`SPEECH_MODE` 和 `KNOWLEDGE_MODE` 的临时环境变量，因为环境变量优先于 .env。刷新前端后在「设置」中选择「联机」。

## 工程导航

```text
backend/app/
  api/routes/             HTTP 路由（Person 1）
  schemas/                统一请求、响应与来源契约
  core/                   意图、对话状态、安全层
    llm/                  协议、Mock、兼容服务适配器
  integrations/
    speech/               Person 2：协议与 Mock
    knowledge/            Person 3：协议与 Mock
backend/tests/            核心、接口、异常测试及人工样例
scripts/smoke_test.py     真实 HTTP 闭环检查
docs/                    架构、接口和配置说明
frontend/                Person 4 工作入口说明
presentation/            Person 5 工作入口说明
```

## 当前边界

这是本地联调版本。会话默认闲置 30 分钟后失效，最多 500 个，每个保存最近 20 条消息；数据仅在内存中，过期会在下一次请求时清理，退出进程后清空。只运行一个 worker；不支持多进程共享会话。未实现登录、用户绑定、持久化或公网限流，不适合直接对公网开放。`session_id` 是不可预测的会话标识，但不等于身份认证。

Mock 意图识别使用少量规则，不能代表真实老人、方言或断续表达的普遍准确率。安全层采用保守关键词和模型分类复核，可能误拦截或漏检；不构成医疗或金融产品认证。系统不执行预约、购买、转账等操作。模块设计与范围见 [架构说明](docs/ARCHITECTURE.md) 和 [资料阅读 API](docs/INFORMATION_API_GUIDE.md)。


## 五人分工与协作

| 成员 | 负责范围 | 现在可以开始的工作 |
| --- | --- | --- |
| Person 1 | 统筹、架构、AI 核心和集成 | 维护核心接口、确认流程和跨模块集成 |
| Person 2 | 语音识别与合成 | 按 `backend/app/integrations/speech/` 的协议实现并测试 ASR/TTS |
| Person 3 | 知识检索与来源 | 按 `backend/app/integrations/knowledge/` 的协议接入真实检索与可核查来源 |
| Person 4 | 前端与适老交互 | 按 `docs/interfaces.md` 实现文字、来源、追问和确认界面 |
| Person 5 | 用户研究、测试与展示 | 维护场景、测试记录与演示材料，核实素材授权 |

从 main 创建功能分支，通过 Pull Request 合并。接口变更需同步调用方、文档及测试。详见 [团队协作方案](TEAM_PLAN.md)。
