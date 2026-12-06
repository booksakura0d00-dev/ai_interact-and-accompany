# Qwen 语音接口（ASR / TTS）

## 2. 新增与改动的文件

| 文件 | 说明 |
| --- | --- |
| `backend/app/integrations/speech/qwen.py` | 新增，真实 ASR/TTS 适配器（支持两种官方 ASR 协议） |
| `backend/app/integrations/speech/settings.py` | 新增，语音模块独立配置，**不改 P1 的 `config.py`** |
| `backend/app/integrations/speech/audio.py` | 新增，音频真实编码嗅探（只信字节，不信 MIME 声明） |
| `backend/app/api/routes/speech.py` | 新增，三个 HTTP 接口 |
| `backend/tests/test_speech.py` | 新增，43 项离线测试 |
| `scripts/speech_live_check.py` | 新增，真机验证脚本（需 Key，默认不随测试运行） |
| `scripts/degraded_audio_lab.py` | 新增，退化语音与听损模拟样本生成 |
| `backend/app/main.py` | **改动 4 处**：注入 speech 依赖、挂载路由、写入 `app.state.speech(_settings)`，需 P1 审 PR |
| `backend/.env.example`、`requirements.txt`、`requirements-lock.txt`、`.gitignore` | 追加语音配置、`python-multipart` 依赖、音频文件忽略规则；`.env.example` 含协议与热词示例 |

`backend/app/integrations/speech/base.py` 与 `mock.py` **未改动**，契约保持原样。

> 需 P1 同步更新：`docs/interfaces.md` 中"本版没有音频 HTTP 路由，禁止将 bytes 直接塞进聊天 JSON"这句，
> 后半句仍然成立（聊天 JSON 里依然不传 bytes），但前半句已过期——音频走独立的 `/api/v1/speech/*` 路由。

## 3. 运行环境与配置

依赖：在 P1 的基础上只多一个 `python-multipart`（FastAPI 解析 multipart 上传所需）。

```bash
python -m pip install -r backend/requirements.txt
```

`.env`（示例见 `backend/.env.example`）。**默认 `SPEECH_MODE=mock`，不需要任何密钥。**

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `SPEECH_MODE` | `mock` | `mock` / `qwen`；`qwen` 时必须同时配置 Key 与 ASR 地址，否则应用启动即失败 |
| `SPEECH_API_KEY` | 空 | 百炼 API Key，`SecretStr` 包裹，不进日志与错误正文 |
| `SPEECH_ASR_BASE_URL` | 空 | 形如 `https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api/v1`；必须 HTTPS、无凭证/查询参数 |
| `SPEECH_ASR_PROTOCOL` | `qwen_audio` | `qwen_audio`（原生，base_url 用 `/api/v1`）或 `qwen3_compatible`（OpenAI 兼容，base_url 用 `/compatible-mode/v1`）。协议与地址不匹配时**启动即报错**，不会等到调用时才暴露 |
| `SPEECH_ASR_MODEL` | `qwen-audio-3.1-asr-flash` | 原生协议还可用 `qwen-audio-3.0-asr-flash`；兼容协议填 `qwen3-asr-flash` |
| `SPEECH_ASR_LANGUAGE_HINT` | `zh` | 原生协议透传 `parameters.language_hints`，兼容协议透传 `asr_options.language`；请求级 `language_hint` 优先 |
| `SPEECH_ASR_EXTRA_PARAMETERS` | `{}` | JSON 对象。原生协议合并进 `parameters`，可用 `keep_dialect`、`vocabulary`、`vocabulary_id`；兼容协议合并进 `asr_options`，可用 `language`、`enable_itn`。示例：`{"vocabulary": {"社区": 5, "医保": 5, "挂号": 5, "体检": 5}}` |

热词与上下文增强的字段名已按官方 API 参考确认，可直接填：

| 目的 | 字段 | 说明 |
| --- | --- | --- |
| 即时热词（当前请求） | `vocabulary` | `{"社区": 4}`，权重 1–5，越大越倾向输出该词；`50` 为超级热词，最多 50 个。与预编译热词合并超过 2000 个时随机取 2000 |
| 预编译热词（复用词表） | `vocabulary_id` | 先用「创建热词列表」接口生成，`target_model` 必须与所用模型完全一致，否则**静默失效且无报错** |
| 上下文增强 | `input.messages` 里加 `input_text` 轮次 | 可在音频消息前插入领域词表或前几轮识别结果。`input_text` 与 `text` 各最多 5 条、每轮 ≤400 字符，含音频的 user 消息必须放最后。**注意：这条要在代码里组装 messages，不是填进 EXTRA_PARAMETERS** |
| 保留方言表达 | `keep_dialect` | 默认 `false` 转普通话；`true` 保留方言表达 |
| 数字转阿拉伯数字 | `enable_itn`（仅兼容协议） | 中文/英文音频有效，`"一百二十三"` → `123` |

超纲提醒：上下文增强目前**未实现**（需要多轮历史接进 ASR，属 12h 之后的增量）。`EXTRA_PARAMETERS` 只能加
`parameters` 里的平铺字段，塞 `messages` 进去会得到 400。
| `SPEECH_TTS_BASE_URL` | 空 | 留空则复用 ASR 地址；用 `qwen3_compatible` 协议时**必须单独填** `/api/v1` 地址（TTS 没有兼容接口） |
| `SPEECH_TTS_INSTRUCTION` | 空 | 可选自然语言指令（如「请讲四川话。」）。语速不走指令，由 `rate` 控制 |
| `SPEECH_TTS_MODEL` / `_VOICE` / `_FORMAT` / `_SAMPLE_RATE` | `qwen-audio-3.1-tts-flash` / `longanhuan_v3.1` / `wav` / `24000` | 合成模型与音色 |
| `SPEECH_TIMEOUT_SECONDS` | `30` | 单次请求超时；超时返回 `*_TIMEOUT` 且 `retryable=true` |
| `SPEECH_ASR_MAX_BYTES` / `SPEECH_TTS_MAX_BYTES` | `5242880` | 契约上限，超出在本地拦截，不浪费配额 |

启动：

```bash
python -m uvicorn app.main:app --app-dir backend --reload
# 接口文档 http://127.0.0.1:8000/docs
```

## 4. 接口说明

### 4.1 `POST /api/v1/speech/transcribe`（multipart）

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `audio` | 是 | 录音文件，multipart 文件字段 |
| `media_type` | 否 | 覆盖浏览器上报的 content-type；两者都给以表单值为准 |
| `language_hint` | 否 | ≤50 字符，如 `zh`、`yue` |

浏览器上报的 `audio/webm;codecs=opus` 会自动去掉参数部分后匹配契约类型。

```bash
curl -X POST http://127.0.0.1:8000/api/v1/speech/transcribe \
  -F "audio=@clip.webm;type=audio/webm" -F "language_hint=zh"
```

成功（HTTP 200）：

```json
{"text": "社区体检在哪里报名", "confidence": null, "is_mock": false, "error": null}
```

服务层失败同样是 **HTTP 200**，错误放在 `error` 里，前端就地提示、不要当网络异常处理：

```json
{"text": null, "confidence": null, "is_mock": true,
 "error": {"code": "ASR_NOT_CONFIGURED", "message": "语音识别尚未接入，请改用文字输入。", "retryable": false}}
```

请求本身不合法时返回 P1 的错误信封（HTTP 413/415/422）：

```json
{"status": "error", "error": {"code": "ASR_MEDIA_UNSUPPORTED", "message": "本版只接收 audio/wav、audio/mpeg 或 audio/webm 格式的录音，请检查录音设置。", "retryable": false}}
```

**这个接口只做转写，内部不调用对话编排**（有专门测试断言它不创建会话）。
转写结果必须先显示给用户确认或修改，再由前端调用 `/api/v1/chat`。

### 4.2 `POST /api/v1/speech/synthesize`（JSON → 音频二进制）

```bash
curl -X POST http://127.0.0.1:8000/api/v1/speech/synthesize \
  -H 'Content-Type: application/json' \
  -d '{"text":"社区体检在卫生服务中心报名。","speed":0.8}' --output reply.wav
```

成功返回音频二进制，`Content-Type: audio/wav`、`Cache-Control: no-store`、`X-Speech-Is-Mock: false`。
失败返回错误信封：服务未就绪或可重试类错误用 503，其余用 502。

`speed` 范围 0.5–2，直接透传为官方的数值语速 `input.rate`（同样是 0.5–2.0，默认 1.0），不再用自然语言指令近似。
给老人做慢速播放建议 `speed=0.8`；若还想在播放端继续微调，前端可叠加 `audio.playbackRate`（能保住音高不变）。

### 4.3 `GET /api/v1/speech/capabilities`

前端启动时调一次，决定是否显示录音与朗读按钮，避免把未接入的能力画成可用：

```json
{"mode": "mock", "is_mock": true, "asr_enabled": false, "tts_enabled": false,
 "accepted_media_types": ["audio/wav", "audio/mpeg", "audio/webm"],
 "max_audio_bytes": 5242880, "speed_range": [0.5, 2],
 "speed_is_approximate": false, "transcript_requires_user_confirmation": true}
```

## 5. 错误码表（前端按 code 分支，按 retryable 决定是否显示"重试"）

| code | HTTP | retryable | 含义与处置 |
| --- | --- | --- | --- |
| `ASR_NOT_CONFIGURED` | 200 | false | 未配置真实服务，提示改用文字 |
| `ASR_AUDIO_EMPTY` | 422 | false | 没收到录音内容，提示重录 |
| `ASR_AUDIO_TOO_LARGE` | 413 / 200 | false | 超过 5 MiB，提示分段 |
| `ASR_MEDIA_UNSUPPORTED` | 415 | false | 声明的 MIME 不在 wav/mpeg/webm 内 |
| `ASR_AUDIO_UNREADABLE` | 200 | false | 字节内容不是受支持的容器（会在消息里写出实际容器，如 ogg、mp4/m4a） |
| `ASR_MEDIA_MISMATCH` | 200 | false | 实际编码与声明不一致，**本地拦截，不消耗配额** |
| `ASR_NO_SPEECH` | 200 | true | 识别为空，提示靠近手机再说一遍 |
| `ASR_TEXT_TOO_LONG` | 200 | false | 转写超过 2000 字，提示分句；**不截断**，不交残缺文本 |
| `ASR_TIMEOUT` | 200 | true | 超时 |
| `ASR_UNAUTHORIZED` | 200 | false | 鉴权失败，运维处理 |
| `ASR_RATE_LIMITED` | 200 | true | 限流/排队 |
| `ASR_UNAVAILABLE` | 200 | true | 5xx 或网络不可达 |
| `ASR_REJECTED` | 200 | false | 供应商 4xx（参数/格式问题） |
| `ASR_INVALID_RESPONSE` | 200 | true | 响应结构异常 |
| `TTS_NOT_CONFIGURED` | 503 | false | 未接入，提示阅读文字 |
| `TTS_EMPTY_AUDIO` | 503 | true | 返回空音频 |
| `TTS_AUDIO_UNREADABLE` | 502 | true | 下载到的内容不是声明格式（防止前端拿到播不出声的文件） |
| `TTS_AUDIO_TOO_LARGE` | 502 | false | 超过上限 |
| `TTS_TIMEOUT` / `TTS_UNAVAILABLE` / `TTS_RATE_LIMITED` / `TTS_UNAUTHORIZED` | 503 | 见上 | 同 ASR 规则 |
| `TTS_REJECTED` / `TTS_INVALID_RESPONSE` | 502 | — | 同 ASR 规则 |

所有错误信息都是可公开文案，**不包含上游响应正文**（有专项测试断言敏感串不出现在消息里）。
