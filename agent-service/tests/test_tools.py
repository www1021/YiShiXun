import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import app
from app.rag.service import create_qdrant_client
from app.tools import ToolError, create_default_registry
from app.tools.knowledge import build_rag_search_spec


class FakeRagService:
    def __init__(self) -> None:
        self.requests: list[object] = []

    async def search(self, request):
        self.requests.append(request)
        return {
            "citations": [
                {
                    "documentName": "课标.md",
                    "headingPath": "数学 / 分数",
                    "snippet": "分数表示整体的一部分",
                    "score": 0.91,
                }
            ],
            "refused": False,
        }


class FakeMemory:
    async def search(self, namespace, *, query=None, limit=5, exact=True):
        return [
            {
                "value": {"text": "往期比较分数容易混淆分子分母", "kind": "performance", "confidence": 0.7},
                "score": 1.0,
            }
        ]


async def test_rag_tool_registry_call_and_validation():
    rag = FakeRagService()
    registry = create_default_registry(rag_service=rag, max_hits=3)
    assert [tool["name"] for tool in registry.list_tools()] == ["rag_search"]

    result = await registry.call("rag_search", {"query": "分数是什么", "top_k": 10})
    assert result[0]["documentName"] == "课标.md"
    assert rag.requests[0].topK == 3  # 受 max_hits 限制

    with pytest.raises(ToolError) as invalid:
        await registry.call("rag_search", {})
    assert invalid.value.status_code == 400

    with pytest.raises(ToolError) as missing:
        await registry.call("not_exists", {})
    assert missing.value.status_code == 404


async def test_rag_search_tool_adapter_matches_graph_signature():
    rag = FakeRagService()
    spec = build_rag_search_spec(rag, max_hits=5)
    hits = await spec.handler.search("分数", ["kb_1"], 2)
    assert hits[0]["headingPath"] == "数学 / 分数"
    assert rag.requests[0].baseIds == ["kb_1"]
    assert rag.requests[0].topK == 2


async def test_memory_search_tool():
    registry = create_default_registry(memory=FakeMemory())
    result = await registry.call(
        "memory_search", {"student_type": "weak_student", "query": "分数比较"}
    )
    assert result[0]["text"].startswith("往期")
    assert result[0]["confidence"] == 0.7


def test_qdrant_mode_switch(tmp_path):
    local = Settings(agent_data_dir=tmp_path, qdrant_mode="local")
    client = create_qdrant_client(local)
    assert client is not None
    server = Settings(agent_data_dir=tmp_path, qdrant_mode="server")
    assert create_qdrant_client(server) is not None


def test_runtime_memory_and_rag_share_agent_runtime_db(tmp_path):
    settings = Settings(agent_data_dir=tmp_path)
    assert settings.runtime_db_path == tmp_path / "agent_runtime.db"
    assert settings.agent_memory_db_path == settings.runtime_db_path
    assert settings.rag_db_path == settings.runtime_db_path


def test_tools_http_endpoint_and_health(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("QDRANT_MODE", "local")
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            response = client.get("/agent/tools")
            assert response.status_code == 200
            names = {tool["name"] for tool in response.json()["tools"]}
            assert {"rag_search", "memory_search"} <= names

            health = client.get("/health").json()
            assert health["qdrantMode"] == "local"
            assert health["runtimeDb"] == health["memoryDb"] == health["ragDb"]
            assert health["observability"]["langfuse"] is False
    finally:
        get_settings.cache_clear()
