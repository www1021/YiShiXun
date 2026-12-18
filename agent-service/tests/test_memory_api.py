import httpx
from fastapi import FastAPI

from app.llm.ollama_chat import LlmError
from app.memory.router import router
from app.memory.store import MemoryStore


class StubLlm:
    async def chat_json(self, system, prompt, *, max_tokens=800, temperature=0.2):
        if "记忆抽取器" in system:
            return {
                "memories": [
                    {
                        "text": "教师偏好：提问后先等待几秒再点名",
                        "kind": "preference",
                        "confidence": 0.9,
                    },
                    {"text": "低置信度噪声记忆不应入库", "kind": "note", "confidence": 0.2},
                ]
            }
        raise LlmError("unexpected")


async def test_memory_router_end_to_end(tmp_path):
    store = await MemoryStore.create(tmp_path / "memory.db", min_confidence=0.55)
    app = FastAPI()
    app.state.memory = store
    app.state.memory_llm = StubLlm()
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        remembered = await client.post(
            "/agent/memory/remember",
            json={
                "namespace": ["teacher", "default"],
                "text": "教师偏好：提问后等待三秒再点名",
                "kind": "preference",
                "confidence": 0.8,
            },
        )
        assert remembered.status_code == 200
        assert remembered.json()["stored"] is True

        extracted = await client.post(
            "/agent/memory/extract",
            json={
                "namespace": ["teacher", "default"],
                "text": "这节课教师提问后都会停顿几秒，再请学生回答。",
            },
        )
        assert extracted.status_code == 200
        body = extracted.json()
        assert body["candidates"] == 2
        assert len(body["stored"]) == 1
        assert body["skipped"] == 1

        searched = await client.post(
            "/agent/memory/search",
            json={"namespace": ["teacher", "default"], "query": "提问 点名", "limit": 5},
        )
        assert searched.status_code == 200
        items = searched.json()["items"]
        assert len(items) == 2
        assert all(item["score"] > 0 for item in items)

        listed = await client.get(
            "/agent/memory/items", params={"namespace": ["teacher", "default"]}
        )
        assert listed.status_code == 200
        assert len(listed.json()["items"]) == 2

        stats = await client.get("/agent/memory/stats")
        assert stats.status_code == 200
        assert stats.json()["total"] == 2
        assert stats.json()["vector"]["enabled"] is False

        all_items = await client.get("/agent/memory/all")
        assert all_items.status_code == 200
        listed_all = all_items.json()["items"]
        assert len(listed_all) == 2
        assert {item["namespace"][0] for item in listed_all} == {"teacher"}

        all_items = await client.get("/agent/memory/all")
        assert all_items.status_code == 200
        listed_all = all_items.json()["items"]
        assert len(listed_all) == 2
        assert {item["namespace"][0] for item in listed_all} == {"teacher"}

        key = items[0]["key"]
        deleted = await client.delete(
            f"/agent/memory/items/{key}", params={"namespace": ["teacher", "default"]}
        )
        assert deleted.status_code == 200 and deleted.json()["deleted"] is True

        cleared = await client.delete(
            "/agent/memory/namespaces", params={"namespace": ["teacher", "default"]}
        )
        assert cleared.status_code == 200
        assert cleared.json()["removed"] == 1

        invalid = await client.post(
            "/agent/memory/remember", json={"namespace": [], "text": "没有命名空间"}
        )
        assert invalid.status_code == 400
    await store.close()
