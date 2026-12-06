# Person 4 适老化前端

当前前端包含四个功能入口，使用单文件 HTML、CSS 和 JavaScript。从仓库根目录执行 `.\.venv\Scripts\python.exe backend/serve.py` 后，打开 <http://127.0.0.1:8000/> 可直接联机。CloudBase 使用同一入口提供页面和 API。

也可用浏览器打开 `index.html` 体验内置样例，或在已运行本地后端时单独预览前端：

```powershell
.\.venv\Scripts\python.exe -m http.server 5173 --bind 127.0.0.1 --directory frontend
```

打开 <http://127.0.0.1:5173/>。默认 API 地址为 `http://127.0.0.1:8000`，可在「设置 → 联机」中修改，修改地址会开始新会话。前端没有包管理器、外部运行依赖或构建产物。

联机状态由后端健康检查显示。模拟语音模式直接提供文字输入；语音能力可用时，录音转写可先编辑，点发送才开始对话。要试资料阅读，请在「阅读资料」粘贴原文或点「试读示例」，可看摘要、追问、查阅答案依据和原文。

接口见 [HTTP 接口说明](../docs/interfaces.md)，启动与配置见 [项目 README](../README.md)。
