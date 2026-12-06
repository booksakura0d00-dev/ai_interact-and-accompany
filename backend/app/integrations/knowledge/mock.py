from app.schemas.knowledge import KnowledgeQuery, KnowledgeResult, Source

from .telemetry import trace_provider


class MockKnowledgeService:
    async def search(self, request: KnowledgeQuery) -> KnowledgeResult:
        samples = [
            ("社区", "社区活动通知（人工 Mock）", "这是一条虚构的联调通知：示例社区将开展阅读活动。真实时间和地点需要向社区核实。"),
            ("手机", "手机字体设置（人工 Mock）", "演示步骤：打开手机设置，找到显示或字体选项，再调大字号。具体名称因手机而异。"),
            ("图书馆", "图书馆查询（人工 Mock）", "演示提示：先确认图书馆名称，再通过它的官方通知核实开放时间。本数据没有真实营业时间。"),
        ]
        sources = [Source(title=title, snippet=snippet, source_name="本地人工联调样例（非知乎检索）", is_mock=True)
                   for keyword, title, snippet in samples if keyword in request.query][:request.limit]
        with trace_provider("mock_knowledge", "mock", "local") as trace:
            trace.outcome = "ok" if sources else "empty"
            return KnowledgeResult(
                results=sources, is_mock=True, provider_kind="mock",
                message=None if sources else "Mock 样例中没有相关资料，尚未进行真实检索。",
            )
