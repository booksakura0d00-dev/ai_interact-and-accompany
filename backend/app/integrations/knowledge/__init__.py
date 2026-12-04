"""知识检索与知识服务（Person 3）。

对外入口：

- ``ZhihuKnowledgeService``：实现 ``app/integrations/knowledge/base.py`` 的异步协议，
  在 ``create_app(knowledge=...)`` 注入
- ``build_knowledge_service()``：按环境变量装配；没有 Access Secret 时自动使用团队整理的
  13 条已核验演示资料，接口全部可用
- ``RetrievalEngine``：底层检索引擎（知乎站内检索 + 演示资料降级 + 摘要 + 风险），
  也可单独用来跑命令行 / 冒烟脚本

协议、字段与错误码见 ``docs/interfaces.md`` 的「Person 3：知识模块」。
"""

from .service import KnowledgeService as RetrievalEngine
from .zhihu import ZhihuKnowledgeService


def build_knowledge_service(service: RetrievalEngine | None = None) -> ZhihuKnowledgeService:
    """给 ``main.py`` 用的一行接线：

        app.state.dialogue = DialogueService(config, provider, build_knowledge_service())
    """
    return ZhihuKnowledgeService(service)


__all__ = ["RetrievalEngine", "ZhihuKnowledgeService", "build_knowledge_service"]
