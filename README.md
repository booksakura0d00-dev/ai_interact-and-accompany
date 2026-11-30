# AI 适老化信息无障碍助手

本目录交付 Person 1 的后端工程底座。原有 `TEAM_PLAN.md` 保留不变。默认完全离线，以明确标记的 Mock 数据演示文字问答、追问、确认与纠正。真实 LLM 适配器已实现，但尚未使用真实密钥验证；语音、知乎检索和前端由对应成员接入。

## 快速启动（Windows PowerShell）

需要 Python 3.10 或更新版本。本机已在 `.venv` 安装并验证依赖；其他电脑需先创建环境和安装依赖。

```powershell
Set-Location 'E:\知乎\project-interact and accompany for elder'
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend/requirements-lock.txt
# 首次配置可复制；已有 .env 时请编辑它，避免覆盖自己的配置。
Copy-Item backend/.env.example backend/.env
.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

访问 <http://127.0.0.1:8000/docs>，可以直接点开 API、点击 Try it out 并提交 JSON。健康检查：<http://127.0.0.1:8000/health>。用 Ctrl+C 停止服务。不需要激活虚拟环境，也不必修改 PowerShell 执行策略。

直接打开 <http://127.0.0.1:8000/> 会跳转到 `/docs`。当前提供的是后端接口测试页，完整聊天界面由 Person 4 开发。在浏览器地址栏打开 `/api/v1/chat` 会发送 GET，而聊天接口要求 POST；请在 `/docs` 展开 `POST /api/v1/chat`，点 Try it out，填写 `{"text":"手机字体怎么调大"}` 后点 Execute。修改代码后需要停止并重新启动服务，或在本地开发命令末尾加 `--reload` 自动加载修改。

macOS/Linux 使用 `python3 -m venv .venv`，将上述 Python 路径改为 `.venv/bin/python`。安装文件分为 `requirements.txt`（允许版本范围）与 `requirements-lock.txt`（本次实测完整版本）；团队复现优先使用后者。Python 与平台升级后需重新验证。

## 演示 API

在 Swagger 中调用 `POST /api/v1/chat`：

```json
{"text":"查询社区活动通知"}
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

第一条运行自动测试；第二条会在本机临时端口启动真正的 Uvicorn，通过 HTTP 完成问答→追问→确认→纠正，并自动关闭自己启动的进程。所有测试均无需真实服务或密钥。实测记录见 [验证记录](docs/VERIFICATION.md)。

## 配置真实模型

编辑 `backend/.env`：设置 `LLM_MODE=openai_compatible`、`LLM_BASE_URL`（以供应商 API 根路径为准，通常包含 `/v1`）、`LLM_MODEL` 和 `LLM_API_KEY`。重启服务生效。配置文件按代码所在路径读取，环境变量优先于 `.env`；真实模式缺少密钥或模型名会直接启动失败，不会悄悄退回 Mock。

适配器调用 `POST {LLM_BASE_URL}/chat/completions`，默认仅发送 `model` 和 `messages`；供应商明确支持 JSON 模式时才设置 `LLM_JSON_MODE=true`。不同供应商的字段、模型名、限额及结构化输出支持需要各自验证。即使接通真实 LLM，知识源仍为 Mock，回答仍会显示 Mock 标识。

不要把密钥贴入代码、文档或 Git。`.gitignore` 已忽略 `.env`、虚拟环境和 `private_data/`。本次未创建真实密钥文件，未使用知乎账号或消耗知乎额度。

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
docs/                    架构、接口、交接、验证
frontend/                Person 4 工作入口说明
presentation/            Person 5 工作入口说明
```

## 当前边界

这是本地联调版本。会话默认闲置 30 分钟后失效，最多 500 个，每个保存最近 20 条消息；数据仅在内存中，过期会在下一次请求时清理，退出进程后清空。只运行一个 worker；不支持多进程共享会话。未实现登录、用户绑定、持久化或公网限流，不适合直接对公网开放。`session_id` 是不可预测的会话标识，但不等于身份认证。

Mock 意图识别使用少量规则，不能代表真实老人、方言或断续表达的普遍准确率。安全层采用保守关键词和模型分类复核，可能误拦截或漏检；不构成医疗或金融产品认证。系统不执行预约、购买、转账等操作。真实检索、语音、前端可用性与整队 MVP 验收尚未完成。

当前目录最初没有 Git 仓库；未自动初始化、提交或推送。赛事提前开发允许范围尚未核实，参赛前须由 Person 1 向主办方确认，详见 [交接说明](docs/PERSON1_HANDOVER.md)。

## ???????

| ?? | ???? | ????????? |
| --- | --- | --- |
| Person 1 | ??????AI ????? | ????????????????? |
| Person 2 | ??????? | ? `backend/app/integrations/speech/` ???????? ASR/TTS |
| Person 3 | ??????? | ? `backend/app/integrations/knowledge/` ??????????????? |
| Person 4 | ??????? | ? `docs/interfaces.md` ??????????????? |
| Person 5 | ?????????? | ????????????????????? |

??? `main` ???????????? `git switch -c feature/speech`????????????? Pull Request???????????????????? [??????](TEAM_PLAN.md) ? [Person 1 ??](docs/PERSON1_HANDOVER.md)???????????????????????
