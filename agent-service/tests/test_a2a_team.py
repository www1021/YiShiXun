"""A2A 多智能体协同测试：并行派发、聚合、回退与 Agent Card 技能暴露。"""

import asyncio
from types import SimpleNamespace

import httpx
from fastapi import FastAPI

from app.a2a.agent import LessonReviewAgent, TaskStore
from app.a2a.router import router
from app.a2a.team import SUB_SKILL_IDS, TEAM_SKILL_ID, create_team_orchestrator
from app.llm.ollama_chat import LlmError

QUESTION = "请设计《分数的意义》这节课的导入，并说明如何评价学生是否理解单位“1”。"


class ParallelLlm:
    provider = "fake"
    model = "team-fake"

    def __init__(self, *, fail: bool = False, barrier: asyncio.Barrier | None = None) -> None:
        self.fail = fail
        self.barrier = barrier
        self.calls: list[str] = []

    async def chat_json(self, system, prompt, *, max_tokens=800, temperature=0.2):
        self.calls.append(system)
        if self.barrier is not None:
            await asyncio.wait_for(self.barrier.wait(), timeout=2.0)
        if self.fail:
            raise LlmError("mock llm unavailable")
        if "学情分析助手" in system:
            return {
                "summary": "五年级学生，偏好游戏闯关导入",
                "constraints": ["课堂活动不超过 2 个"],
                "evidence": ["用户长期记忆"],
            }
        return {
            "summary": "目标、活动、评价需对齐",
            "dimensions": [
                {"name": "目标对齐", "issue": "目标不可观察", "suggestion": "改为行为目标"}
            ],
            "checkpoints": ["目标可评价"],
        }


class MemoryFake:
    def __init__(self) -> None:
        self.searches: list[tuple] = []

    async def get_profile(self, user_id):
        return "- 小学五年级数学教师\n- 不喜欢满堂灌"

    async def search(self, namespace, *, query=None, limit=5, **kwargs):
        self.searches.append(tuple(namespace))
        return [{"value": {"text": "我习惯用数学游戏闯关导入新课"}}]


class RagFake:
    async def search(self, request):
        return {
            "citations": [
                {"documentName": "课标.md", "snippet": "分数意义需结合具体情境", "source": "rag"}
            ]
        }


async def external_search(query, limit):
    return [{"documentName": "教研建议.md", "snippet": "用动手操作理解单位“1”"}]


def make_app(llm, *, with_team=True):
    store = TaskStore()
    app = FastAPI()
    app.include_router(router)
    app.state.a2a = LessonReviewAgent(
        llm=llm, store=store, provider=llm.provider, model=llm.model
    )
    app.state.settings = SimpleNamespace(agent_a2a_enabled=True, agent_a2a_public_url="")
    if with_team:
        app.state.a2a_team = create_team_orchestrator(
            SimpleNamespace(
                memory=MemoryFake(), rag=RagFake(), llm=llm, external_search=external_search
            ),
            store=store,
        )
    else:
        app.state.a2a_team = None
    return app, llm


def team_message(user_id="u_test"):
    return {
        "role": "user",
        "messageId": "msg-team-1",
        "parts": [{"kind": "data", "data": {"skill": TEAM_SKILL_ID, "question": QUESTION, "userId": user_id}}],
    }


async def request(client, method, params, request_id="r"):
    response = await client.post(
        "/a2a", json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    )
    return response.json()


async def test_team_subagents_run_in_parallel_and_aggregate():
    barrier = asyncio.Barrier(2)
    app, llm = make_app(ParallelLlm(barrier=barrier))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await request(
            client, "message/send", {"message": team_message(), "configuration": {"blocking": False}}
        )
        task_id = created["result"]["id"]
        assert created["result"]["status"]["state"] == "submitted"
        for _ in range(50):
            polled = await request(client, "tasks/get", {"id": task_id})
            task = polled["result"]
            if task["status"]["state"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.02)

    assert task["status"]["state"] == "completed", task.get("metadata", {}).get("error")
    subs = {sub["skill"]: sub for sub in task["metadata"]["subtasks"]}
    assert set(subs) == set(SUB_SKILL_IDS)
    assert all(subs[skill]["state"] == "completed" for skill in SUB_SKILL_IDS)
    assert all(isinstance(subs[skill]["latencyMs"], (int, float)) for skill in SUB_SKILL_IDS)
    # 两个 LLM 子任务必须同时进入（barrier=2），串行调用会在此超时。
    assert len(llm.calls) == 2
    artifact = task["artifacts"][0]
    data = next(part["data"] for part in artifact["parts"] if part["kind"] == "data")
    assert "分数的意义" in data["context"]
    assert "游戏闯关" in data["context"]
    assert "课标.md" in data["context"]
    assert data["subagents"]["resource_scout"]["source"] == "retrieval"
    assert len(task["metadata"]["trace"]) == 3
    # 流式进展：每个子智能体各写 start + completed 两条，共 6 条，供 BFF 增量推送。
    stream_log = task["metadata"]["streamLog"]
    assert len(stream_log) == 6
    assert {entry["phase"] for entry in stream_log} == {"start", "completed"}
    assert all(entry.get("text") for entry in stream_log)


async def test_team_falls_back_to_rules_when_llm_unavailable():
    app, _ = make_app(ParallelLlm(fail=True))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await request(client, "message/send", {"message": team_message()})
    task = created["result"]
    assert task["status"]["state"] == "completed"
    subs = {sub["skill"]: sub for sub in task["metadata"]["subtasks"]}
    assert subs["student_analyst"]["data"]["source"] == "fallback"
    assert subs["lesson_critic"]["data"]["source"] == "fallback"
    assert len(subs["lesson_critic"]["data"]["dimensions"]) == 4


async def test_agent_card_exposes_team_skills():
    app, _ = make_app(ParallelLlm())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        card = (await client.get("/.well-known/agent-card.json")).json()
    skill_ids = {skill["id"] for skill in card["skills"]}
    assert TEAM_SKILL_ID in skill_ids
    assert set(SUB_SKILL_IDS).issubset(skill_ids)


async def test_team_disabled_falls_back_to_review_agent():
    app, _ = make_app(ParallelLlm(), with_team=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await request(client, "message/send", {"message": team_message()})
    assert "error" in result or result["result"]["metadata"]["skill"] == "lesson_review"
