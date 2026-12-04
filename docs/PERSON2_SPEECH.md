# Person 2 语音模块交付说明（ASR / TTS）

> 状态：代码与离线测试已完成并全部通过；**真实 Qwen 语音服务尚未用真机 Key 验证**。
> 没有 Key 时整条链路仍可运行，只会明确返回"语音未接入，请改用文字"，不伪造转写、不生成虚构音频地址。
> 2026-12-04 逐项核对官方文档后修正了三处实现错误，见第 12 节。

## 1. 一分钟结论

| 项 | 结论 |
| --- | --- |
| 选型 | ASR 主用 `qwen-audio-3.1-asr-flash`（原生 HTTP API），`qwen3-asr-flash` 作为可切换备选；TTS 用 `qwen-audio-3.1-tts-flash`；开源自部署不进 48 小时窗口 |
| 录音格式 | **不需要转码**：两个模型的音频规格表都含 webm，Person 4 用浏览器默认 `audio/webm;codecs=opus` 即可 |
| 传输方式 | 新增 `POST /api/v1/speech/transcribe`，multipart 上传，不用 base64，不把 bytes 塞进聊天 JSON |
| 置信度 | 同步识别接口不返回整句置信度，`confidence` 固定为 `null`，不编造数值 |
| 语速 | 官方有数值语速参数 `input.rate`（0.5–2.0），契约的 `speed` 直接透传；如需播放时再调，前端用 `playbackRate` |
| 降级 | 任何失败都返回结构化 `error`，前端就地提示改用文字；语音不可用不阻塞主流程 |

事实来源：阿里云百炼官方文档「非实时语音识别」「Qwen-Audio-ASR HTTP API」「Qwen-ASR HTTP API」「非实时语音合成」
「Qwen-Audio-TTS HTTP API」及各模型详情页与「新人免费额度」页（2026-12-04 查阅）。

### 为什么默认用 `qwen-audio-3.1-asr-flash` 而不是 `qwen3-asr-flash`

两者是不同产品线，请求结构不兼容，不能只换模型名：

| | `qwen-audio-3.1-asr-flash` | `qwen3-asr-flash` |
| --- | --- | --- |
| 接口 | 原生 `/services/aigc/multimodal-generation/generation` | OpenAI 兼容 `/compatible-mode/v1/chat/completions` |
| 语种参数 | `parameters.language_hints`（数组，最多 4 个） | `asr_options.language`（单值） |
| 即时热词 | 支持（`vocabulary`，权重 1–5，50 为超级热词） | 该接口无热词参数 |
| 方言 | 支持 `keep_dialect`，默认转普通话；16 种中文方言 | `language` 取 `zh`（含四川话/闽南语/吴语）或 `yue` |
| 上下文增强 | 支持（`input_text` / `text` 消息，各最多 5 条、每轮 ≤400 字符） | 支持（system message） |
| 音频上限 | ≤2 GB、≤5 分钟 | ≤10 MB、≤5 分钟 |
| 限流 | RPM 600 | RPM 100 |
| 计费 | 输入 0.8 / 输出 2.7 元每百万 Token（北京） | 0.00022 元/秒（北京） |

老人场景要的恰好是方言、热词（社区/医保/挂号/体检）和上下文纠错，所以默认选前者。
切到 `qwen3-asr-flash` 只需改 `.env` 的 `SPEECH_ASR_PROTOCOL=qwen3_compatible` + `SPEECH_ASR_MODEL` + base_url，代码不动。

本模块对外仍按 P1 契约限 5 MiB，取契约与模型上限中更严的一个。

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

## 6. 测试记录

```
python -m pytest -q backend/tests/test_speech.py   → 50 passed
python -m pytest -q                                 → 131 passed（原有 81 项无回归）
python scripts/smoke_test.py                        → PASS（真实 TCP / Uvicorn，mock 模式）
python scripts/speech_live_check.py                 → exit 2，正确报告"SPEECH_MODE 不是 qwen，真机验证未执行"
```

覆盖的典型情况：两种协议各自的请求体结构与 Data URI 前缀、`parameters.format` 取音频实际容器（wav/mp3/webm 三种）、
语种参数在两种协议下的落位、协议与 base_url 不匹配时启动失败、声明与实际编码冲突（不发请求）、
不支持的容器、超限本地拦截、空转写、超长转写、超时/401/429/503/400/网络错误/非 JSON/结构异常的脱敏降级、
mock 模式不调用供应商、TTS 数值语速 `rate` 的五档透传与指令仅在显式配置时出现、TTS 下载内容非音频、TTS 超限、
非 HTTPS 音频地址、配置快速失败与密钥脱敏、环境变量覆盖、三个 HTTP 接口的输入校验与错误信封、转写接口不创建会话。

**证据边界**：以上全部是离线 Mock 传输与注入故障的结果。
未调用真实百炼服务，不代表账户、配额、网络、方言识别准确率已经验证；也没有真实老人录音的准确率数据。
真机跑完 `scripts/speech_live_check.py` 后，把输出（含失败）追加到 `docs/VERIFICATION.md`。

## 7. 与 Person 4 的联调清单

纲要里"必须立刻定的三件事"，现在的结论：

1. **传输方式**：已定 multipart，路由 `POST /api/v1/speech/transcribe`。不用 base64（体积涨 1/3，更容易撞上限）。
2. **谁加路由**：我（P2）已写好 handler 与 `main.py` 的 4 行接线，**请 P1 审 PR**；P1 不需要再写。
3. **录音格式**：已查官方音频规格表，两种 ASR 模型的格式清单都含 webm，**不需要 ffmpeg 转码**。P4 直接用 `MediaRecorder` 默认 `audio/webm;codecs=opus` 即可；如需保险可录 wav。

交给 P4 的落地清单：

- [ ] 启动时请求 `GET /api/v1/speech/capabilities`，`asr_enabled=false` 时隐藏或禁用录音按钮，不画假能力。
- [ ] 录音上传用 `FormData`，字段名 `audio`，文件名随意，建议附带 `media_type`。
- [ ] **识别结果必须落进一个可编辑文本框**（大字、高对比），老人确认或改完才调 `/api/v1/chat`。禁止识别完直接执行。
- [ ] 响应 200 但 `error` 非空时，就地提示 `error.message`，`retryable=true` 才显示"重试"。
- [ ] 413/415/422 走 P1 的错误信封（`{"status":"error","error":{...}}`），文案直接用 `error.message`。
- [ ] 朗读按钮调 `/api/v1/speech/synthesize`，拿 blob 播放；慢速用请求体 `speed: 0.8`（后端透传为 `input.rate`），还嫌快再用 `audio.playbackRate = 0.8` 叠加。
- [ ] 录音按钮需要"按住说话"而不是"点一下开始/再点结束"，并显示录音时长与音量指示（老人需要确认机器在听）。
- [ ] CORS：后端默认放行 `http://localhost:5173`、`http://127.0.0.1:5173`，端口不同请改 `CORS_ORIGINS`。
- [ ] 联调必须在**演示设备**上过一遍（麦克风权限、HTTPS/localhost 限制、浏览器是否支持 webm）。

## 8. 退化语音测试集：录什么、怎么录

真实老人录音拿不到，改为团队自录"退化语音"。可控、可复现、能做"清晰版 vs 退化版"对照，demo 现场更有说服力。

合规（方案要求"经同意且去标识化"）：录之前说明用途、可随时删除；文件名不用真名（用 `p2_s03_dialect.wav` 这类编号）；
**音频不提交 Git**（`.gitignore` 已加 `*.wav`、`*.webm`、`tmp/`）；素材只留在本地并在赛后删除。

每条录两份：清晰基线 + 退化版，用于对照说明"系统接住了什么"。建议 8 类、每类 3 条：

| 类型 | 示例脚本 | 要验证的能力 |
| --- | --- | --- |
| 方言口音 | 用粤语/四川话/东北话说"社区免费体检在哪里报名" | 方言识别；`language_hint` 效果 |
| 说一半 | "那个体检……就是上回说的那个" | 指代不明 → 应触发追问确认，不是硬猜 |
| 忘词替换 | "我要去那个……量血压的地方" | 语义纠错 |
| 中途改口 | "我周三去，不对，是周四" | 最新更正优先（P1 的 corrections 链路） |
| 极慢语速与长停顿 | 字间停顿 1–2 秒 | VAD 不要提前截断 |
| 低音量/远场 | 离手机 1.5 米正常说话 | 低信噪比；`quiet` 预设可复现 |
| 背景噪声 | 电视或菜市场背景 | 噪声鲁棒性 |
| 含糊发音 | 吞字、辅音不清 | 高频损伤场景下的识别下限 |

记录模板（填进 `docs/VERIFICATION.md` 或 P5 的测试表）：
`编号 | 类型 | 原话 | 转写结果 | 是否可用 | 错误类型（漏字/同音错/整句错/空结果/超时） | 用户是否需要手改`。

## 9. 听损模拟脚本（路演对照用）

`scripts/degraded_audio_lab.py` 只用标准库处理 16 位 PCM WAV，不引入新依赖。

```bash
python scripts/degraded_audio_lab.py clear.wav --preset presbycusis
python scripts/degraded_audio_lab.py samples/ --preset all --out tmp/degraded
```

预设：`presbycusis`（低通 4 kHz，模拟高频优先损伤）、`severe`（低通 2 kHz 再衰减 6 dB）、
`quiet`（整体 −18 dB）、`noisy`（白噪声至 5 dB SNR）、`combo`（三者叠加）。
输出 JSON 报告含每个样本的参数与处理前后 RMS，可直接当测试证据。

实测效果（1 秒合成样本，300 Hz + 5.2 kHz 双音，Goertzel 测幅值）：

| 样本 | 300 Hz | 5200 Hz |
| --- | --- | --- |
| 原始 | 2222.0 | 1777.6 |
| `presbycusis` | 2221.9 | 219.7（约 −18 dB） |
| `severe` | 1113.1 | 3.7（约 −54 dB） |

即低频几乎不动、高频被削掉——这正是老年性聋"能听到声音却听不懂内容"的机制：
汉语的区别信息大量承载在辅音（4 kHz 以上），老人收到的是一条**音素级缺损的有损信道**。

**路演口径**：这是面向演示的感知模拟，不是听力学测量，不要说成临床数据或患者实测结果。

## 10. 还没解决 / 需要别人确认的事

1. **工作空间域名**：官方地址是 `https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api/v1`，`WorkspaceId` 要从控制台业务空间详情页取；拿到后只改 `.env`，代码不动。
2. **ASR 模型需单独开通**：官方免费额度页写明"**ASR 类模型需在控制台业务空间逐一开通权限**后才能调用并消耗额度"。这一步没做，调用会失败。
3. **真机验证**：`scripts/speech_live_check.py` 尚未用真实 Key 跑过，ASR/TTS 的真实延迟、错误形态与方言准确率未知。
4. **P1 需审的改动**：`main.py` 的接线、新增路由是否接受当前错误码/HTTP 状态映射、是否同步更新 `docs/interfaces.md` 那句过期描述。
5. **方言转写策略**：`qwen-audio-3.1-asr-flash` 默认把方言转成普通话文本，`keep_dialect: true` 可保留方言表达。老人场景下建议保持默认（转普通话便于检索），但要在演示里说明这是产品选择而不是模型局限。
6. **热词要不要开**：字段名已确认（`vocabulary` / `vocabulary_id`），但热词加多了会拖累其他词的识别，官方建议普通热词权重取 4 左右。真机跑通后再按实测决定是否开，别盲填。

### 计价与额度（官方页面核实，2026-12-04）

| 模型 | 计费（华北2 北京） | 限流 |
| --- | --- | --- |
| `qwen-audio-3.1-asr-flash` | 输入 0.8 / 输出 2.7 元每百万 Token | RPM 600 |
| `qwen3-asr-flash` | 0.00022 元/秒（约 0.79 元/小时） | RPM 100 |
| `qwen-audio-3.1-tts-flash` | 输入 1.5 / 输出 12 元每百万 Token | RPM 180 |

免费额度规则（官方「新人免费额度」页）：**仅华北2（北京）地域**发放、需实名认证、有效期 **90 天**、
用完自动转按量付费（可开"用完即停"，耗尽后返回 HTTP 403 `AllocationQuota.FreeTierOnly`）。
各模型额度独立，通常每个模型 100 万 Token。**具体剩余额度只能在控制台「免费额度」页看，PPT 里不要写死数字。**
黑客松这种用量（几十条几秒钟的录音）按上表折算远低于 1 元，成本不是风险，**配额权限没开通才是风险**。

## 11. 48 小时窗口内的降级退路

按"先交降级，再交功能"的策略，当前已经满足最低交付：

- 不配 Key：链路完整可跑，所有语音入口明确返回未接入错误，前端走文字降级，**不影响 P0 功能**。
- 配了 Key 但服务异常：全部失败都是结构化错误 + 可公开文案 + `retryable` 标记，前端一律可降级到文字。
- 真机验证失败：按职责约定，交"语音模块的替代方案 + 明确降级说明"，即本文件第 5、6、11 节；
  不得在演示中把 mock 或未验证能力说成真实语音识别。

## 12. 2026-12-04 官方文档核对：修正了三处实现错误

初版实现是照二手技术博客写的，逐条对官方文档后发现三处会直接导致真机 400 的错误，已全部修正并加测试：

| 问题 | 原实现 | 官方要求 | 后果 |
| --- | --- | --- | --- |
| ASR 缺必填参数 | 请求体没有 `parameters.format` | `format` **必填**，填音频实际格式（`wav`/`mp3`/`opus`…） | 真机直接 400，本地 Mock 测不出来 |
| 请求体与模型协议不匹配 | 用原生 `input.messages` 结构去调 `qwen3-asr-flash` | `qwen3-asr-flash` 走 OpenAI 兼容 `/chat/completions` + `asr_options`；原生结构属于 `qwen-audio-*` | 结构错、语种参数落错位置，调用必失败 |
| 语速被当成"无参数限制" | 用 `instruction` 自然语言近似，并对外声明"供应商没有数值语速" | `input.rate` 是数值语速，范围 0.5–2.0 | 白丢一个精确可控的参数，还给前端留下错误预期 |

修正后：
- 新增 `SPEECH_ASR_PROTOCOL`，两种协议各自组装请求体，**协议与 base_url 不匹配时启动即报错**（不让错误留到演示现场）。
- 默认模型改为 `qwen-audio-3.1-asr-flash`（原生协议）：支持热词、`keep_dialect`、上下文增强、16 种方言，RPM 600，更适合老人场景。
- `input.rate` 直接透传契约的 `speed`；`instruction` 改为可选配置项，只用于方言/语气，不再兼职语速。

**教训（值得在复盘里写一句）**：二手博客写的"支持 Prompt 增强、内置 VAD、针对口音优化"这类能力描述大体不错，
但**请求参数名、必填项和接口路径必须以官方 API 参考为准**。这一版如果没核对，12 月 5 日现场就是"点了录音没反应"。
