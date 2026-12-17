import json

import httpx
from fastapi import FastAPI

from app.llm.ollama_chat import LlmError
from app.workflows.lesson_workflow import (
    REQUIRED_HEADINGS,
    build_initial_state,
    build_lesson_graph,
    fallback_draft,
)
from app.workflows.router import router

LESSON_INPUT = {
    "subject": "数学",
    "grade": "五年级",
    "topic": "分数的意义",
    "duration": "1课时",
    "textbookContext": "义务教育数学课程标准（2022年版）数与代数领域",
    "studentProfile": "学生已认识分数，但对单位“1”的理解不稳固。",
    "knowledgeBaseIds": ["kb_1"],
    "skills": [],
}


def make_draft(title="分数的意义 教学设计"):
    return {
        "title": title,
        "sections": [
            {"heading": "教学目标", "bullets": ["理解单位“1”", "能举例说明分数"]},
            {"heading": "教学重难点", "bullets": ["重点：理解分数的意义"]},
            {"heading": "学情分析", "body": "学生对单位“1”理解不稳固。"},
            {"heading": "教学过程", "bullets": ["导入 5 分钟", "新授 15 分钟", "练习 12 分钟", "总结 3 分钟"]},
            {"heading": "评价设计", "bullets": ["课堂提问与练习反馈"]},
            {"heading": "作业设计", "bullets": ["完成课后第 1-2 题"]},
        ],
        "sourceNote": "依据课标与教材。",
    }


class LessonFakeLlm:
    provider = "fake"
    model = "fake-model"

    def __init__(self, *, scores=None, fail=False, revise_title="修订版：分数的意义 教学设计"):
        self.scores = list(scores or [70, 92])
        self.fail = fail
        self.revise_title = revise_title
        self.calls = []
        self.critic_calls = 0

    async def chat_json(self, system, prompt, *, max_tokens=800, temperature=0.2):
        self.calls.append({"system": system, "prompt": prompt})
        if self.fail:
            raise LlmError("mock llm unavailable")
        if "资深教研员" in system:
            return make_draft()
        if "评审专家" in system:
            score = self.scores[min(self.critic_calls, len(self.scores) - 1)]
            self.critic_calls += 1
            return {
                "overallScore": score,
                "dimensions": [
                    {"name": "目标对齐", "score": score, "comment": "依据充分"},
                    {"name": "学情适配", "score": score, "comment": "贴合学情"},
                    {"name": "活动设计", "score": score, "comment": "活动清晰"},
                    {"name": "评价闭环", "score": score, "comment": "评价一致"},
                    {"name": "可操作性", "score": score, "comment": "可落地"},
                ],
                "issues": ["教学过程时间分配还不够具体"] if score < 85 else [],
                "suggestions": ["为每个环节补充师生活动"] if score < 85 else [],
            }
        if "修改专家" in system:
            return make_draft(title=self.revise_title)
        raise AssertionError(f"unexpected system prompt: {system[:40]}")


async def fake_search(query, base_ids, top_k):
    return [
        {
            "documentName": "课标.md",
            "headingPath": "数与代数 / 分数的意义",
            "snippet": "结合具体情境理解分数的意义，感悟计数单位。",
            "score": 0.88,
        }
    ]


async def test_reflection_loop_revises_and_reviews_until_quality_met():
    llm = LessonFakeLlm(scores=[70, 92])
    graph = build_lesson_graph(llm=llm, search=fake_search)
    result = await graph.ainvoke(build_initial_state(LESSON_INPUT, max_revisions=1))

    assert result["revisionCount"] == 1
    assert [item["overallScore"] for item in result["critiques"]] == [70.0, 92.0]
    assert result["draft"]["title"] == "修订版：分数的意义 教学设计"
    assert result["stoppedBy"] == "quality_met"
    nodes = [step["node"] for step in result["trace"]]
    assert nodes == ["retrieve", "draft", "critic", "revise", "critic"]
    assert result["knowledge"][0]["documentName"] == "课标.md"

    draft_prompt = next(call["prompt"] for call in llm.calls if "资深教研员" in call["system"])
    assert "知识库参考" in draft_prompt and "计数单位" in draft_prompt
    revise_prompt = next(call["prompt"] for call in llm.calls if "修改专家" in call["system"])
    assert "教学过程时间分配还不够具体" in revise_prompt
    assert "修订版" not in revise_prompt
    assert result["draftSource"] == "llm"


async def test_no_revision_when_first_draft_meets_threshold():
    llm = LessonFakeLlm(scores=[88])
    graph = build_lesson_graph(llm=llm, search=None)
    result = await graph.ainvoke(build_initial_state(LESSON_INPUT, max_revisions=2))
    assert result["revisionCount"] == 0
    assert result["stoppedBy"] == "quality_met"
    assert [step["node"] for step in result["trace"]] == ["retrieve", "draft", "critic"]
    assert llm.critic_calls == 1


async def test_llm_failure_falls_back_to_template_and_rule_critic():
    llm = LessonFakeLlm(fail=True)
    graph = build_lesson_graph(llm=llm, search=None)
    result = await graph.ainvoke(build_initial_state(LESSON_INPUT, max_revisions=1))

    draft = result["draft"]
    assert result["draftSource"] == "fallback"
    headings = {section["heading"] for section in draft["sections"]}
    assert set(REQUIRED_HEADINGS).issubset(headings)
    assert "分数的意义" in draft["title"]
    assert result["critique"]["source"] == "rule"
    assert result["revisionCount"] == 1
    assert result["stoppedBy"] == "max_revisions"
    draft_steps = [step for step in result["trace"] if step["node"] == "draft"]
    assert draft_steps[0]["ok"] is False
    assert fallback_draft(LESSON_INPUT)["sections"][0]["heading"] == "教学目标"


async def test_lesson_api_and_sse_stream():
    llm = LessonFakeLlm(scores=[70, 90])
    app = FastAPI()
    app.state.lesson_workflow = build_lesson_graph(llm=llm, search=fake_search)
    app.state.lesson_llm = llm
    app.include_router(router)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/agent/lesson/draft",
            json={"input": LESSON_INPUT, "maxRevisions": 1, "qualityThreshold": 80},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["draft"]["title"].startswith("修订版")
        assert len(body["critiques"]) == 2
        assert body["provider"] == "fake"
        assert body["latencyMs"] >= 0

        llm.critic_calls = 0
        async with client.stream(
            "POST",
            "/agent/lesson/draft/stream",
            json={"input": LESSON_INPUT, "maxRevisions": 1, "qualityThreshold": 80},
        ) as stream_response:
            assert stream_response.headers["content-type"].startswith("text/event-stream")
            raw = ""
            async for chunk in stream_response.aiter_text():
                raw += chunk
        events = [line.split(": ", 1)[1] for line in raw.splitlines() if line.startswith("event: ")]
        assert events[0] == "step"
        assert events[-1] == "done"
        assert events.count("step") >= 5
        done_data = json.loads(
            [line for line in raw.splitlines() if line.startswith("data: ")][-1][6:]
        )
        assert done_data["draft"]["title"].startswith("修订版")
        assert done_data["stoppedBy"] == "quality_met"
        assert len(done_data["trace"]) == 5
