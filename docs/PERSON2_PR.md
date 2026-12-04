# PR：P2 语音模块（ASR / TTS）接入

> 分支：`person-2` → `person-1`　｜　提交：`353c9a7`　｜　日期：2026-12-04
> 审阅人：P1（按分工由 P1 审 PR 并负责最终集成）

## 一句话

新增语音模块，**没有改动 P1 的契约**（`integrations/speech/base.py`、`mock.py` 保持原样），
`main.py` 只加了依赖注入与路由挂载。不配 Key 时链路完全可跑，所有语音入口明确返回"未接入，请改用文字"。

## 变更清单

| 类型 | 文件 | 说明 |
| --- | --- | --- |
| 新增 | `backend/app/integrations/speech/qwen.py` | 真实 ASR/TTS 适配器，支持两条官方协议 |
| 新增 | `backend/app/integrations/speech/settings.py` | 语音独立配置，不改 `config.py` |
| 新增 | `backend/app/integrations/speech/audio.py` | 按字节嗅探容器，只信内容不信 MIME |
| 新增 | `backend/app/api/routes/speech.py` | 3 个接口 |
| 新增 | `backend/tests/test_speech.py` | 50 项离线测试 |
| 新增 | `scripts/speech_live_check.py` | 真机验证脚本（需 Key） |
| 新增 | `scripts/degraded_audio_lab.py` | 听损/退化语音模拟，只用标准库 |
| 新增 | `docs/PERSON2_SPEECH.md` | 交付说明 |
| 改动 | `backend/app/main.py` | **+17/−2**：注入 speech 依赖、挂载路由 |
| 改动 | `backend/.env.example` | 语音配置项 |
| 改动 | `backend/requirements.txt`、`requirements-lock.txt` | 只多一个 `python-multipart` |
| 改动 | `.gitignore` | 忽略 `*.wav`、`*.webm`、`tmp/` |
| 改动 | `docs/VERIFICATION.md` | 追加语音模块验证记录与证据边界 |

## P1 需要重点看的四处

1. **`main.py` 的接线**（唯一改动 P1 文件的地方）
   `create_app()` 新增两个可选参数 `speech` / `speech_settings`，行为与 `llm` / `knowledge` 的注入方式一致；
   `SpeechSettings.from_env()` 在创建应用时调用一次。请确认这符合你的装配约定。
2. **错误码与 HTTP 状态映射**
   转写：请求不合法走 P1 错误信封（413/415/422），服务层失败返回 **HTTP 200 + `error` 字段**
   （理由：前端据此就地提示"改用文字"，不该按网络异常弹重试）。
   合成：返回二进制；`*_NOT_CONFIGURED` 等未就绪/可重试类用 503，其余用 502。
   如果不接受"服务层失败也 200"，这条要一起改，但前端逻辑也要跟着动。
3. **`docs/interfaces.md` 那句已过期**
   原文"本版没有音频 HTTP 路由，禁止将 bytes 直接塞进聊天 JSON"——后半句仍成立，前半句已被本 PR 取代。
   按分工这句由 P1 改，我没有动你的文档。
4. **依赖只多一个 `python-multipart`**，FastAPI 解析 multipart 必需。已在 `requirements.txt` 与 lock 中。

## 验证结果（可复现）

```
python -m pytest -q backend/tests/test_speech.py   → 50 passed
python -m pytest -q                                → 131 passed（P1 原有 81 项无回归）
python scripts/smoke_test.py                       → PASS（真实 TCP / Uvicorn，mock 模式）
python scripts/speech_live_check.py                → exit 2，正确报告未配置真机 Key
```

## 证据边界（请勿在汇报中省略）

以上**全部是离线 Mock 传输与注入故障的结果，没有一次真实百炼调用**。
账户与业务空间权限、配额、网络、真实延迟、方言识别率、真机 webm 上传**均未验证**。
`docs/VERIFICATION.md` 里已按同样口径写明，不要在 PPT 里说成"已通过真机测试"。

## 已做的官方文档核对（重要）

初版实现照二手博客写，逐条对官方文档后发现三处会直接导致真机 400，已在本 PR 内修正：

1. ASR 缺官方必填的 `parameters.format`（应为音频实际容器）。
2. 用 Qwen-Audio 原生结构去调 `qwen3-asr-flash`，而它走 OpenAI 兼容 `/chat/completions` + `asr_options`。
3. 语速被当成"无参数"，实际 `input.rate` 支持 0.5–2.0，已直接透传契约的 `speed`。

因此默认模型改为 `qwen-audio-3.1-asr-flash`（原生协议，支持热词、`keep_dialect`、上下文增强、16 种方言，RPM 600）；
`qwen3-asr-flash` 改为可切换备选（`SPEECH_ASR_PROTOCOL=qwen3_compatible`）。详见 `docs/PERSON2_SPEECH.md` 第 12 节。

## 合并前待办

- [ ] P1 审阅上述四处
- [ ] 控制台**为 ASR 模型单独开通业务空间权限**（官方免费额度页明确要求，不做则调用必失败）
- [ ] 填 `.env` 的真实 `WorkspaceId` 与 API Key，跑一次 `scripts/speech_live_check.py`
- [ ] 真机输出（含失败）追加到 `docs/VERIFICATION.md`
