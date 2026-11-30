# Person 1 验证记录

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

## 团队复测建议

Person 2 和 Person 3 替换实现后各自运行模块测试，并由 Person 1 复测此闭环；Person 4 在实际演示浏览器核对来源、Mock 提示、错误和确认按钮；Person 5 记录真实设备、样例来源与实际结果，完成全队验收。
