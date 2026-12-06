import pytest
from fastapi.testclient import TestClient
from app.config import Settings
from app.integrations.knowledge.mock import MockKnowledgeService
from app.main import create_app


@pytest.fixture
def client():
    # Person 1's scenario fixtures describe MockKnowledgeService results.
    with TestClient(create_app(Settings(), knowledge=MockKnowledgeService())) as instance:
        yield instance
