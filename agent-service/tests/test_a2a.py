import asyncio
from types import SimpleNamespace

import httpx
from fastapi import FastAPI

from app.a2a.agent import LessonReviewAgent, TaskStore, build_agent_card, draft_from_text
from app.a2a.router import router
from app.llm.ollama_chat import LlmError

LESSON_INPUT = {
    "subject": "数学",
    "grade": "五年级",
    "topic": "分数的意义",
    "studentProfile": "学生已认识简单分数，但对单位“1”理解不稳固。",
}

DRAFT = {
    "title": "分数的意义 教学设计",
    "sections": [
        {"heading": "教学目标", "bullets": ["理解单位“1”", "能举例说明分数"]},
        {"heading": "教学重难点", "bullets": ["重点：理解分数的意义"]},
        {"heading": "学情分析", "body": "学生对单位“1”理解不稳固。"},
        {"heading": "教学过程", "bullets": ["导入 5 分钟", "新授 15 分钟", "练习 12 分钟", "总结 3 分钟"]},
        {"heading": "评价设计", "bullets": ["课堂提问与练习反馈"]},
        {"heading": "作业设计", "bullets": ["完成课后第 1-2 题"]},
    ],
}

CRITIQUE = {
    "overallScore": 86,
    "dimensions": [
        {"name": "目标对齐", "score": 88, "comment": "教学目标对应课标要求"},
        {"name": "学情适配", "score": 84, "comment": "学情分析提到单位“1”"},
        {"name": "活动设计", "score": 85, "comment": "新授环节有同桌交流"},
        {"name": "评价闭环", "score": 86, "comment": "评价设计与目标一致"},
        {"name": "可操作性", "score": 87, "comment": "时间分配完整"},
    ],
    "issues": ["练习环节缺少分层设计"],
    "suggestions": ["为练习环节增加基础题与拓展题两层任务"],
}


class ReviewFakeLlm:
    provider = "fake"
    model = "fake-model"

    def __init__(self, *, fail: bool = False, raw: dict | None = None) -> None:
        self.fail = fail
        self.raw = raw if raw is not None else CRITIQUE
        self.calls: list[dict] = []

    async def chat_json(self, system, prompt, *, max_tokens=800, temperature=0.2):
        self.calls.append({"system": system, "prompt": prompt})
        if self.fail:
            raise LlmError("mock llm unavailable")
        return self.raw


def make_app(llm: ReviewFakeLlm, *, settings=None) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.a2a = LessonReviewAgent(
        llm=llm,
        store=TaskStore(),
        provider=getattr(llm, "provider", "unknown"),
        model=getattr(llm, "model", ""),
    )
    app.state.settings = settings or SimpleNamespace(
        agent_a2a_enabled=True, agent_a2a_public_url=""
    )
    return app


def rpc(method: str, params: dict | None = None, request_id: str = "req-1") -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}


def data_message(draft: dict | None = None, skill: str = "lesson_review") -> dict:
    return {
        "role": "user",
        "messageId": "msg-1",
        "parts": [
            {
                "kind": "data",
                "data": {
                    "skill": skill,
                    "lessonInput": LESSON_INPUT,
                    "draft": draft if draft is not None else DRAFT,
                },
            }
        ],
    }


async def test_agent_card_exposes_lesson_review_skill():
    app = make_app(ReviewFakeLlm())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/.well-known/agent-card.json")
    assert response.status_code == 200
    card = response.json()
    assert card["protocolVersion"] == "0.3.0"
    assert card["name"] == "YiShiXun 教研评审 Agent"
    assert card["url"] == "http://test/a2a"
    assert card["preferredTransport"] == "JSONRPC"
    assert card["capabilities"]["stateTransitionHistory"] is True
    assert [skill["id"] for skill in card["skills"]] == ["lesson_review"]
    assert "application/json" in card["defaultInputModes"]


def test_agent_card_uses_configured_public_url():
    card = build_agent_card("https://agent.example.com/")
    assert card["url"] == "https://agent.example.com/a2a"


async def test_message_send_blocking_returns_completed_task_with_artifact():
    llm = ReviewFakeLlm()
    app = make_app(llm)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/a2a",
            json=rpc(
                "message/send",
                {"message": data_message(), "configuration": {"blocking": True}},
            ),
        )
    assert response.status_code == 200
    body = response.json()
    assert body["jsonrpc"] == "2.0"
    assert body["id"] == "req-1"
    task = body["result"]
    assert task["kind"] == "task"
    assert task["status"]["state"] == "completed"
    assert task["status"]["message"]["role"] == "agent"
    assert len(task["history"]) == 2
    assert task["history"][0]["role"] == "user"
    assert task["metadata"]["skill"] == "lesson_review"
    assert task["metadata"]["source"] == "llm"
    assert task["metadata"]["overallScore"] == 86
    assert task["metadata"]["provider"] == "fake"
    states = [item["state"] for item in task["metadata"]["stateTransitions"]]
    assert states == ["submitted", "working", "completed"]
    assert [step["node"] for step in task["metadata"]["trace"]] == [
        "a2a.receive",
        "critic",
        "a2a.artifact",
    ]

    artifact = task["artifacts"][0]
    assert artifact["name"] == "教研评审报告"
    data_part = next(part for part in artifact["parts"] if part["kind"] == "data")
    text_part = next(part for part in artifact["parts"] if part["kind"] == "text")
    assert data_part["data"]["overallScore"] == 86
    assert len(data_part["data"]["dimensions"]) == 5
    assert "教研评审报告：分数的意义 教学设计" in text_part["text"]
    assert "练习环节缺少分层设计" in text_part["text"]
    # 复用备课工作流的 critic 提示词
    assert "严格的教学设计评审专家" in llm.calls[0]["system"]
    assert "分数的意义" in llm.calls[0]["prompt"]


async def test_message_send_falls_back_to_rule_review_when_llm_unavailable():
    llm = ReviewFakeLlm(fail=True)
    app = make_app(llm)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/a2a", json=rpc("message/send", {"message": data_message()}))
    task = response.json()["result"]
    assert task["status"]["state"] == "completed"
    assert task["metadata"]["source"] == "rule"
    assert task["metadata"]["trace"][1]["ok"] is False
    assert "mock llm unavailable" in task["metadata"]["trace"][1]["detail"]
    assert "回退规则评审" in task["status"]["message"]["parts"][0]["text"]
    critique = task["artifacts"][0]["parts"][0]["data"]
    assert len(critique["dimensions"]) == 5
    assert 0 <= critique["overallScore"] <= 100


async def test_non_blocking_message_send_can_be_polled_with_tasks_get():
    llm = ReviewFakeLlm()
    app = make_app(llm)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/a2a",
            json=rpc(
                "message/send",
                {"message": data_message(), "configuration": {"blocking": False}},
            ),
        )
        task = response.json()["result"]
        assert task["status"]["state"] == "submitted"
        assert task["artifacts"] == []

        final = None
        for _ in range(50):
            polled = await client.post(
                "/a2a", json=rpc("tasks/get", {"id": task["id"]}, request_id="req-2")
            )
            payload = polled.json()
            assert payload["id"] == "req-2"
            final = payload["result"]
            if final["status"]["state"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.02)
    assert final is not None
    assert final["status"]["state"] == "completed"
    assert final["artifacts"][0]["name"] == "教研评审报告"
    assert final["metadata"]["overallScore"] == 86
    states = [item["state"] for item in final["metadata"]["stateTransitions"]]
    assert states[0] == "submitted"
    assert "working" in states
    assert states[-1] == "completed"


async def test_message_send_accepts_plain_text_lesson_and_code_fenced_json():
    llm = ReviewFakeLlm()
    app = make_app(llm)
    transport = httpx.ASGITransport(app=app)
    plain_text = (
        "# 分数的意义\n\n## 教学目标\n理解单位“1”，能举例说明分数。\n\n"
        "## 教学过程\n导入 5 分钟；新授 15 分钟。"
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        text_response = await client.post(
            "/a2a",
            json=rpc(
                "message/send",
                {"message": {"role": "user", "parts": [{"kind": "text", "text": plain_text}]}},
            ),
        )
        fenced_response = await client.post(
            "/a2a",
            json=rpc(
                "message/send",
                {
                    "message": {
                        "role": "user",
                        "parts": [
                            {
                                "kind": "text",
                                "text": "```json\n"
                                + '{"draft": {"title": "分数的意义", "sections": '
                                + '[{"heading": "教学目标", "bullets": ["理解单位1"]}]}}'
                                + "\n```",
                            }
                        ],
                    }
                },
            ),
        )
    text_task = text_response.json()["result"]
    assert text_task["status"]["state"] == "completed"
    assert "分数的意义" in llm.calls[0]["prompt"]
    assert "教学目标" in llm.calls[0]["prompt"]
    fenced_task = fenced_response.json()["result"]
    assert fenced_task["status"]["state"] == "completed"
    assert "理解单位1" in llm.calls[1]["prompt"]


def test_draft_from_text_splits_markdown_headings():
    draft = draft_from_text("# 分数的意义\n\n## 教学目标\n理解单位1\n\n## 教学过程\n导入 5 分钟")
    assert draft["title"] == "分数的意义"
    assert [section["heading"] for section in draft["sections"]] == ["教学目标", "教学过程"]
    assert draft["sections"][0]["bullets"] == ["理解单位1"]


async def test_jsonrpc_error_cases():
    app = make_app(ReviewFakeLlm())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        unknown_method = await client.post("/a2a", json=rpc("tasks/unknown"))
        assert unknown_method.json()["error"]["code"] == -32601

        missing_task = await client.post("/a2a", json=rpc("tasks/get", {"id": "task-missing"}))
        assert missing_task.json()["error"]["code"] == -32001

        cancel = await client.post("/a2a", json=rpc("tasks/cancel", {"id": "task-missing"}))
        assert cancel.json()["error"]["code"] == -32001

        no_parts = await client.post(
            "/a2a", json=rpc("message/send", {"message": {"role": "user", "parts": []}})
        )
        assert no_parts.json()["error"]["code"] == -32602

        bad_skill = await client.post(
            "/a2a", json=rpc("message/send", {"message": data_message(skill="other")})
        )
        assert bad_skill.json()["error"]["code"] == -32602

        empty_sections = await client.post(
            "/a2a",
            json=rpc(
                "message/send",
                {"message": data_message(draft={"title": "空教案", "sections": []})},
            ),
        )
        assert empty_sections.json()["error"]["code"] == -32602

        not_rpc = await client.post("/a2a", json={"method": "message/send"})
        assert not_rpc.json()["error"]["code"] == -32600

        bad_json = await client.post(
            "/a2a", content="{not json", headers={"content-type": "application/json"}
        )
        assert bad_json.json()["error"]["code"] == -32700


async def test_tasks_cancel_running_task_is_not_cancelable():
    app = make_app(ReviewFakeLlm())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post("/a2a", json=rpc("message/send", {"message": data_message()}))
        task_id = created.json()["result"]["id"]
        cancel = await client.post("/a2a", json=rpc("tasks/cancel", {"id": task_id}))
    error = cancel.json()["error"]
    assert error["code"] == -32002
    assert error["data"]["taskId"] == task_id
    assert error["data"]["state"] == "completed"


async def test_disabled_a2a_returns_404():
    app = make_app(
        ReviewFakeLlm(),
        settings=SimpleNamespace(agent_a2a_enabled=False, agent_a2a_public_url=""),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        card = await client.get("/.well-known/agent-card.json")
        rpc_response = await client.post("/a2a", json=rpc("message/send", {"message": data_message()}))
    assert card.status_code == 404
    assert rpc_response.status_code == 404
