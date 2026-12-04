# Person 1 验证记录

## 2026-12-01 更新密钥后：DeepSeek 真实验收通过

用户更新本地密钥并明确要求重新测试。配置检查 ready=true 后执行 `scripts/test_deepseek_live.py --run`，整体结果 PASS。只在测试子进程中移除 ALL_PROXY，保留 HTTP/HTTPS 代理；未改动系统代理、项目配置或密钥。此前 401 为历史失败记录，本次未再出现。

| 真实检查 | 结果 | 耗时 |
| --- | --- | --- |
| 连接及 analyze 合法意图 JSON | PASS | 1.078 秒 |
| answer 根据模拟资料生成中文 | PASS | 1.613 秒 |
| 无上下文的模糊输入触发追问 | PASS | 2.050 秒 |
| 多轮对话保留社区活动背景 | PASS | 1.452 秒 |
| 周六改为周日且保留原任务 | PASS | 1.588 秒 |

共 6 次成功 API 请求（5 次 analyze、1 次 answer），总耗时 9.147 秒，包含建立社区任务的中间步骤。没有超时、鉴权失败、自动重试或模型回退。模型为 deepseek-flash，官方 API 根地址，JSON Output 开启，thinking 显式 disabled。

实际观察：手机字体问题被分类为 knowledge，confidence=0.9；回答明确说明资料是模拟通知、不是现实活动。纠正后的查询保留“朝阳社区阅读活动”，时间改为周日，不含周六；模型指出仍缺具体日期，confidence=0.72，needs_confirmation=true，继续询问“哪个周日（几月几日）”，没有因纠正而直接跳过澄清。

结论：真实 Provider 已完成此次小样本连接和业务验收，可以开始效果测试。知识服务仍是 Mock，本次不是知乎真实检索验收；一次通过不能代表广泛的意图准确率或生产稳定性。超时、限流、上游错误等沿用此前离线故障注入结果，本次未人为触发官方服务故障。代码未修改，因此未重复执行上轮已通过的 81 项离线测试。只更新本验证记录，未提交或推送 GitHub，未输出密钥。

## 2026-12-01 DeepSeek 真实调用尝试：鉴权未通过

用户本地填写密钥并授权测试后执行。未打印、复制或保存密钥，未修改 `.env`；该文件仍被 Git 忽略。

1. 无网络配置检查返回 ready=true，说明参数齐全，不代表凭据有效。
2. 首次真实测试在创建 HTTP 客户端时失败（约 0.05 秒）：继承了 ALL_PROXY 的 SOCKS 设置，但环境没有 socksio；请求尚未发送。通过仅打印异常类型和代码位置定位，没有输出异常正文或代理凭据。
3. 仅在后续测试子进程中移除 ALL_PROXY，保留已有 HTTP/HTTPS 代理。未新增依赖，未更改系统代理或项目配置。
4. 再次运行真实脚本，首个 analyze 调用失败，用时 0.761 秒，整次测试 0.764 秒。应用响应为 LLM_UNAVAILABLE，HTTP 503，retryable=false。
5. 一次脱敏诊断核实上游实际返回 HTTP 401，错误类别为 authentication。未输出上游正文。随后停止真实请求，没有自动重试或回退 Mock。

实际结果：真实 analyze 尚未取得合法意图，answer、模糊追问、多轮上下文和局部纠正的真实验收均未执行，不能报告为通过。用户需在本地核对或替换 DeepSeek 官方 API Key 后再验收。不是已确认的余额不足或模型效果问题。

失败后的离线验证：完整套件 81 passed（0.32 秒），Mock HTTP 冒烟 PASS；仍有原有第三方测试客户端弃用提醒。所有离线检查都不代表真实模型效果。本次未提交或推送 GitHub。

## 2026-12-01 DeepSeek 配置准备（尚未真实验收）

核对官方 Chat Completions、Thinking Mode、JSON Output 文档后，沿用 OpenAICompatibleLLM，补充 `LLM_THINKING`、`LLM_MAX_TOKENS`，并拒绝 `finish_reason=length` 的截断输出。意图提示词附加契约 JSON 示例。真实配置采用 `deepseek-flash`，初始显式禁用思考。核心 DialogueService、IntentAnalyzer、LLM 接口抽象以及 Person 2/3/4 模块未在本阶段修改。

- Provider 专项：`pytest -q backend/tests/test_deepseek.py backend/tests/test_provider.py`，27 passed，0.07 秒。
- 全套离线回归：临时 `LLM_MODE=mock`，`pytest -q`，81 passed，0.36 秒。
- Mock Uvicorn/TCP 冒烟：PASS。
- 新增 19 项离线实例验证 DeepSeek URL/模型/JSON/thinking 参数、中文 answer、历史传递、空白/非法 JSON/结构不合规、截断、400/401/402/429/5xx 及超时；故障均注入，不请求官方故障接口。
- 仍有 1 条已有 Starlette TestClient 弃用提醒，无新增依赖。
- `backend/.env` 已创建，密钥为空；`git check-ignore backend/.env` 确认被忽略。未提交或推送。

真实 API、真实 analyze/answer 效果和时延：**尚未执行，等待用户本地填入密钥并通知继续**。准备的 `scripts/test_deepseek_live.py` 默认仅检查配置，只有显式 `--run` 才联网。已验证默认入口在配置未完成时安全退出；未执行 `--run`。该脚本使用当前 Provider 和 DialogueService，知识资料固定为 Mock，记录每次 API 调用和整体耗时，不回退、不自动重试。测试脚本的业务效果断言是待验收条件，不是预先宣称通过。

## 2026-12-01 确认与局部纠正定点修复

- 专项测试：`python -m pytest -q backend/tests/test_dialogue_repairs.py backend/tests/test_chat.py`，44 项通过。
- 完整测试：`python -m pytest -q`，62 项通过，仍有下述第三方弃用提醒。
- 真实 HTTP 冒烟：`python scripts/smoke_test.py`，PASS。
- `git diff --check` 通过。没有修改 API 字段、环境配置或其他成员的 integrations/frontend 模块，没有新增依赖、提交或推送。

新增 17 项参数化实例，覆盖：确认后模型仍要求信息、低置信度、缺 query、条件完整、三种周六→周日纠正、两种完整新任务、连续两轮追问与历史上限、确认/纠正异常事务回滚、旧条件回流拦截、Mock 纠正闭环、地点纠正和同任务追问、替换目标不存在、无法定位的局部纠正。测试同时检查真实 Session 状态、下游检索调用及模型输入；不只断言单个辅助函数。

原 `test_low_confidence_always_clarifies` 的“确认后直接 answered”断言与本次要求冲突，已改为继续追问且关闭确认按钮；新增独立状态测试验证实际业务修复。未使用真实密钥或外部模型；复杂语义纠正和供应商效果仍未验证。

以下为首版历史记录，保留用于对照。

执行日期：2026-11-30（Asia/Taipei）。设备：当前 Windows 工作区；解释器 Python 3.10.11；项目独立 `.venv`。完整依赖版本保存在 `backend/requirements-lock.txt`。

## 实际执行结果

| 命令（项目根目录） | 结果 |
| --- | --- |
| `.venv\Scripts\python.exe -m pytest -q` | 45 passed，1 条第三方弃用提醒 |
| `.venv\Scripts\python.exe scripts/smoke_test.py` | PASS：真实 TCP / Uvicorn，默认 Mock |
| `.venv\Scripts\python.exe -m pip check` | No broken requirements found |

测试覆盖：五类意图、低置信度确认后继续、没有历史时不编造候选、多轮确认与纠正、否认后不沿用旧候选、文字确认/否认、旧编号与重复确认、会话隔离、输入校验、无资料、未执行操作、高风险提前拦截、知识服务超时与异常回滚、LLM 请求协议/超时/鉴权/非法 JSON/不合规结构/空内容、配置和密钥表示脱敏、语音降级、会话容量/过期/处理中保护/历史上限、7 个人工场景。

冒烟脚本创建独立 Uvicorn 子进程并通过本机临时端口调用：健康检查、社区问题、带上下文追问、确认、改成手机问题、高风险问题、无效输入。脚本验证返回内容并关闭自己启动的进程。该结果不仅来自进程内 TestClient。

弃用提醒原文：`Using httpx with starlette.testclient is deprecated; install httpx2 instead.` 来自 Starlette TestClient 依赖，本次全部测试可正常运行；未来升级测试栈时再迁移。

## 证据边界

所有模型、检索与语音测试使用显式 Mock 或注入故障。未配置或调用真实模型、知乎检索、ASR/TTS，不代表第三方账户、配额、网络、模型能力已经验证。没有前端、真实老年用户测试或真实来源核查结果；没有生成准确率数据。自动测试的通过率不等于产品在真实用户上的准确率。

---

# Person 2 语音模块验证记录

## 2026-12-04 离线测试与官方文档核对（未做真机验证）

设备：当前 Windows 工作区；解释器为应用受管 Python。未配置 `SPEECH_API_KEY`，`SPEECH_MODE` 保持默认 `mock`。

| 命令（仓库根目录） | 结果 |
| --- | --- |
| `python -m pytest -q backend/tests/test_speech.py` | 50 passed |
| `python -m pytest -q` | 131 passed（P1 原有 81 项无回归） |
| `python scripts/smoke_test.py` | PASS：真实 TCP / Uvicorn，mock 模式，7 项检查 |
| `python scripts/speech_live_check.py` | exit 2：`SPEECH_MODE 不是 qwen，真机验证未执行`（预期行为） |

同日对照阿里云百炼官方文档逐条核对请求契约，修正了三处会导致真机直接 400 的实现错误：

1. ASR 请求体缺少官方必填的 `parameters.format`（应为音频实际容器）。
2. 用 Qwen-Audio 的原生 `input.messages` 结构去调 `qwen3-asr-flash`，而该模型走 OpenAI 兼容 `/chat/completions` + `asr_options`。
3. 把语速当成"供应商无参数"，实际官方 `input.rate` 支持 0.5–2.0 数值语速。

修正后新增 `SPEECH_ASR_PROTOCOL` 区分两套协议，并在配置校验里拦住"协议与域名不匹配"，避免错误流到演示现场。
详细对照见 `docs/PERSON2_SPEECH.md` 第 12 节。

## 语音模块证据边界

以上全部是离线 Mock 传输与注入故障的结果，**没有一次真实百炼调用**。因此以下均未验证：
账户与业务空间权限、ASR 模型是否已单独开通、配额、网络可达性、真实首字延迟与合成耗时、
方言与低音量录音的识别率、webm 上传在真机的实际表现。也**没有真实老人录音**的准确率数据。

真机跑完 `scripts/speech_live_check.py` 后，请把原始输出（含失败）追加到本节，不要美化。

### 听损模拟脚本的独立复现（2026-12-04）

为避免"文档里的数字是抄来的"，用自造双音样本（300 Hz + 5200 Hz，16 kHz/16 bit 单声道，1 秒）重新测了一遍：

| 样本 | 300 Hz 幅值 | 5200 Hz 幅值 |
| --- | --- | --- |
| 原始 | 5999.4 | 3999.8 |
| `presbycusis`（低通 4 kHz） | 5999.4 | 494.3 |

低频完全不变、高频衰减约 18 dB，与 `docs/PERSON2_SPEECH.md` 第 9 节的机制描述一致。
仍然要说清楚：这是面向演示的感知模拟，不是听力学测量，不能当成临床数据或患者实测。

## 团队复测建议

Person 2 和 Person 3 替换实现后各自运行模块测试，并由 Person 1 复测此闭环；Person 4 在实际演示浏览器核对来源、Mock 提示、错误和确认按钮；Person 5 记录真实设备、样例来源与实际结果，完成全队验收。
