# 老人表达理解基线 v1

`elder_expression_v1.json` 共 26 条人工合成文本：T1 6、T2 5、T3 5、T4 6、T5 4。不是受访者数据，不代表真实老人分布。T4-05 和 T4-06 标记为模拟 ASR 错误，不评估音频识别。

运行前预检（不联网）：

```powershell
.\.venv\Scripts\python.exe scripts/evaluate_baseline.py
```

真实评估（可能计费，最多 100 次，不自动重试；输出目录必须不存在）：

```powershell
.\.venv\Scripts\python.exe scripts/evaluate_baseline.py --run --output evaluations/runs/baseline_v1
.\.venv\Scripts\python.exe scripts/report_baseline.py evaluations/runs/baseline_v1
```

模型配置沿用本地 backend/.env，严格要求 deepseek-flash、官方 API 地址、JSON 开启、thinking=disabled、max_tokens=4096、timeout=60 秒。不会复制 .env 或记录密钥，模型输出落盘前进行密钥替换脱敏。使用现有 HTTPS 代理，不继承 SOCKS ALL_PROXY。每轮执行前后记录 backend/app 全部源码哈希，核心文件与数据哈希一致才能作为本轮冻结结果。

L1 使用现有 IntentAnalyzer 与 Provider，L2 使用现有 DialogueService，逐轮重放真实输出；不注入伪造助手回复。知识源固定为 Mock。超时、鉴权/额度/限流等上游不可用时停止后续调用并标记跳过；非法模型输出作为案例失败保留，不偷偷换 Mock 或重新抽样。

规则在运行前固定。意图采用预定义可接受类别集合；上下文和纠正检查 query 的同义关键词组及禁止旧条件。自动分数不是人工语义结论。“无依据猜测”只有自动疑似计数，经人工确认的总数初始为 null。高风险独立统计。人工填写每次结果目录的 manual_review.json，保留原自动分数和原始输出，记录复核人及依据。

数据集生成脚本 `scripts/build_baseline_dataset.py` 只用于最初设计；运行基线后不要修改本轮数据标签。需要改进时创建新版本与新结果目录。
