import httpx
from fastapi import FastAPI

from app.llm.ollama_chat import LlmError
from app.memory.router import router
from app.memory.store import MemoryStore


class StubLlm:
    async def chat_json(self, system, prompt, *, max_tokens=800, temperature=0.2):
        if "用户画像整理器" in system:
            return {"content": "- 教学偏好：情境导入\n- 注意：活动不超过 2 个"}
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
                "namespace": ["user", "default"],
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
                "namespace": ["user", "default"],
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
            json={"namespace": ["user", "default"], "query": "提问 点名", "limit": 5},
        )
        assert searched.status_code == 200
        items = searched.json()["items"]
        assert len(items) == 2
        assert all(item["score"] > 0 for item in items)

        listed = await client.get(
            "/agent/memory/items", params={"namespace": ["user", "default"]}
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
        assert {item["namespace"][0] for item in listed_all} == {"user"}

        all_items = await client.get("/agent/memory/all")
        assert all_items.status_code == 200
        listed_all = all_items.json()["items"]
        assert len(listed_all) == 2
        assert {item["namespace"][0] for item in listed_all} == {"user"}

        key = items[0]["key"]
        deleted = await client.delete(
            f"/agent/memory/items/{key}", params={"namespace": ["user", "default"]}
        )
        assert deleted.status_code == 200 and deleted.json()["deleted"] is True

        cleared = await client.delete(
            "/agent/memory/namespaces", params={"namespace": ["user", "default"]}
        )
        assert cleared.status_code == 200
        assert cleared.json()["removed"] == 1

        invalid = await client.post(
            "/agent/memory/remember", json={"namespace": [], "text": "没有命名空间"}
        )
        assert invalid.status_code == 400
    await store.close()

    await store.close()


async def test_memory_router_settings_ingest_profile_and_update(tmp_path):
    store = await MemoryStore.create(tmp_path / "memory.db", min_confidence=0.55)
    app = FastAPI()
    app.state.memory = store
    app.state.memory_llm = StubLlm()
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        settings = await client.get("/agent/memory/settings")
        assert settings.status_code == 200 and settings.json()["enabled"] is True

        # 显式「记住…」解析与写入
        ingested = await client.post(
            "/agent/memory/ingest",
            json={"text": "记住：我偏好情境导入；每节课活动不超过 2 个"},
        )
        assert ingested.status_code == 200
        body = ingested.json()
        assert body["explicit"] is True and body["stored"] == 2
        assert {item["kind"] for item in body["saved"]} == {"preference"}
        duplicate = await client.post(
            "/agent/memory/ingest",
            json={"text": "记住我偏好情境导入"},
        )
        assert duplicate.json()["stored"] == 0
        assert duplicate.json()["saved"][0]["duplicate"] is True
        not_command = await client.post("/agent/memory/ingest", json={"text": "今天天气不错"})
        assert not_command.json()["explicit"] is False and not_command.json()["saved"] == []

        # 搜索带 kinds 与引用计数
        searched = await client.post(
            "/agent/memory/search",
            json={
                "namespace": ["user", "default"],
                "query": "情境 导入 活动",
                "limit": 5,
                "kinds": ["preference"],
                "track": True,
            },
        )
        items = searched.json()["items"]
        assert len(items) >= 1 and searched.json()["enabled"] is True
        assert items[0]["value"]["metadata"]["useCount"] == 1

        # 编辑记忆
        key = items[0]["key"]
        updated = await client.patch(
            f"/agent/memory/items/{key}",
            json={"namespace": ["user", "default"], "text": "偏好生活情境导入，活动不超过 1 个", "kind": "note"},
        )
        assert updated.status_code == 200
        assert updated.json()["item"]["value"]["text"].startswith("偏好生活情境导入")
        missing = await client.patch(
            "/agent/memory/items/missing", json={"namespace": ["user", "default"], "text": "不存在的记忆"}
        )
        assert missing.status_code == 404

        # 画像：未生成时返回确定性摘要，手动保存后来源为 manual，强制刷新调用 LLM
        profile = await client.get("/agent/memory/profile")
        assert profile.status_code == 200
        assert "教学偏好" in profile.json()["content"]
        assert profile.json()["enabled"] is True
        manual = await client.put(
            "/agent/memory/profile", json={"content": "- 手动画像：小学语文老师"}
        )
        assert manual.json()["source"] == "manual"
        kept = await client.post("/agent/memory/profile/refresh", json={})
        assert kept.json()["source"] == "manual"
        refreshed = await client.post("/agent/memory/profile/refresh", json={"force": True})
        assert refreshed.json()["source"] == "llm"
        assert "情境导入" in refreshed.json()["content"]

        # 关闭开关后 ingest / extract 不写入，搜索为空
        off = await client.put("/agent/memory/settings", json={"enabled": False})
        assert off.json()["enabled"] is False
        blocked = await client.post(
            "/agent/memory/ingest", json={"text": "记住我喜欢小组合作"}
        )
        assert blocked.json()["disabled"] is True and blocked.json()["saved"] == []
        extracted = await client.post(
            "/agent/memory/extract",
            json={"namespace": ["user", "default"], "text": "一段足够长的对话内容用于抽取", "user": True},
        )
        assert extracted.json().get("disabled") is True
        empty = await client.post(
            "/agent/memory/search",
            json={"namespace": ["user", "default"], "query": "情境导入", "limit": 5},
        )
        assert empty.json()["items"] == [] and empty.json()["enabled"] is False
        await client.put("/agent/memory/settings", json={"enabled": True})

        # 记忆清空后重新生成画像：自动画像应被清掉，不残留旧内容
        cleared = await client.delete(
            "/agent/memory/namespaces",
            params=[("namespace", "user"), ("namespace", "default")],
        )
        assert cleared.json()["removed"] >= 1
        emptied = await client.post("/agent/memory/profile/refresh", json={"force": True})
        assert emptied.json()["source"] == "empty"
        assert emptied.json()["content"] == ""
    await store.close()


async def test_memory_router_isolates_users_by_header(tmp_path):
    store = await MemoryStore.create(tmp_path / "memory.db", min_confidence=0.55)
    app = FastAPI()
    app.state.memory = store
    app.state.memory_llm = StubLlm()
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        a = {"x-user-id": "u_a"}
        b = {"x-user-id": "u_b"}

        # A 的显式记住默认落到自己的命名空间 user/u_a
        saved = await client.post(
            "/agent/memory/ingest", headers=a, json={"text": "记住：我偏好情境导入"}
        )
        assert saved.status_code == 200 and saved.json()["stored"] == 1

        # B 看不到 A 的记忆、统计与画像，开关也互相独立
        assert (await client.get("/agent/memory/all", headers=b)).json()["items"] == []
        assert (await client.get("/agent/memory/stats", headers=b)).json()["total"] == 0
        assert (await client.get("/agent/memory/profile", headers=b)).json()["content"] == ""
        await client.put("/agent/memory/settings", headers=a, json={"enabled": False})
        assert (await client.get("/agent/memory/settings", headers=a)).json()["enabled"] is False
        assert (await client.get("/agent/memory/settings", headers=b)).json()["enabled"] is True
        await client.put("/agent/memory/settings", headers=a, json={"enabled": True})

        # B 跨用户搜索 / 写入 / 删除 A 的命名空间 → 403
        search = await client.post(
            "/agent/memory/search",
            headers=b,
            json={"namespace": ["user", "u_a"], "query": "情境导入"},
        )
        assert search.status_code == 403
        remember = await client.post(
            "/agent/memory/remember",
            headers=b,
            json={"namespace": ["user", "u_a"], "text": "越权写入"},
        )
        assert remember.status_code == 403
        deleted = await client.delete(
            "/agent/memory/items/whatever",
            headers=b,
            params=[("namespace", "user"), ("namespace", "u_a")],
        )
        assert deleted.status_code == 403
        cleared = await client.delete(
            "/agent/memory/namespaces",
            headers=b,
            params=[("namespace", "user"), ("namespace", "u_a")],
        )
        assert cleared.status_code == 403

        # B 自己的画像独立保存，不影响 A
        await client.put("/agent/memory/profile", headers=b, json={"content": "- B 的画像"})
        assert (await client.get("/agent/memory/profile", headers=b)).json()["content"] == "- B 的画像"
        a_profile = await client.get("/agent/memory/profile", headers=a)
        assert a_profile.json()["source"] == "derived"
        assert "情境导入" in a_profile.json()["content"]

        # 列表各自只看到自己的记忆
        a_items = (await client.get("/agent/memory/all", headers=a)).json()["items"]
        assert len(a_items) == 1 and a_items[0]["namespace"] == ["user", "u_a"]
        assert (await client.get("/agent/memory/all", headers=b)).json()["items"] == []
    await store.close()
