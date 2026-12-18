import json

import httpx
from fastapi import FastAPI

from app.llm.ollama_chat import LlmError
from app.graphs.lesson_workflow import (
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

    def __init__(
        self, *, scores=None, fail=False, revise_title="修订版：分数的意义 教学设计", force_issues=False
    ):
        self.scores = list(scores or [70, 92])
        self.fail = fail
        self.revise_title = revise_title
        self.force_issues = force_issues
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
                "issues": ["教学过程时间分配还不够具体"]
                if score < 85 or self.force_issues
                else [],
                "suggestions": ["为每个环节补充师生活动"]
                if score < 85 or self.force_issues
                else [],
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


def _parse_sse(raw: str) -> list[tuple[str, dict]]:
    parsed: list[tuple[str, dict]] = []
    current_event: str | None = None
    for line in raw.splitlines():
        if line.startswith("event: "):
            current_event = line[7:]
        elif line.startswith("data: ") and current_event:
            parsed.append((current_event, json.loads(line[6:])))
    return parsed


async def test_refine_mode_reviews_existing_draft_then_revises():
    llm = LessonFakeLlm(scores=[68, 90])
    graph = build_lesson_graph(llm=llm, search=fake_search)
    current = make_draft(title="旧版：分数的意义 教学设计")
    result = await graph.ainvoke(
        build_initial_state(LESSON_INPUT, mode="refine", current_draft=current, max_revisions=1)
    )

    assert [step["node"] for step in result["trace"]] == ["retrieve", "critic", "revise", "critic"]
    assert result["revisionCount"] == 1
    assert [item["overallScore"] for item in result["critiques"]] == [68.0, 90.0]
    assert result["draft"]["title"].startswith("修订版")
    assert result["stoppedBy"] == "quality_met"
    # 优化模式不重新写初稿，只对现有教案评审与修订。
    assert all("资深教研员" not in call["system"] for call in llm.calls)
    critic_prompt = next(call["prompt"] for call in llm.calls if "评审专家" in call["system"])
    assert "旧版：分数的意义 教学设计" in critic_prompt


async def test_refine_mode_skips_revision_when_draft_is_high_score_and_issue_free():
    llm = LessonFakeLlm(scores=[92])
    graph = build_lesson_graph(llm=llm, search=None)
    current = make_draft(title="旧版：分数的意义 教学设计")
    result = await graph.ainvoke(
        build_initial_state(LESSON_INPUT, mode="refine", current_draft=current)
    )

    assert result["revisionCount"] == 0
    assert result["draft"]["title"] == "旧版：分数的意义 教学设计"
    assert result["stoppedBy"] == "quality_met"
    assert [step["node"] for step in result["trace"]] == ["retrieve", "critic"]
    assert llm.critic_calls == 1


async def test_refine_mode_revises_high_score_draft_when_issues_exist():
    llm = LessonFakeLlm(scores=[82, 90], force_issues=True)
    graph = build_lesson_graph(llm=llm, search=None)
    result = await graph.ainvoke(
        build_initial_state(LESSON_INPUT, mode="refine", current_draft=make_draft())
    )

    assert result["revisionCount"] == 1
    assert result["draft"]["title"].startswith("修订版")
    assert [step["node"] for step in result["trace"]] == ["retrieve", "critic", "revise", "critic"]
    assert result["lastRevisionChanged"] is True


async def test_refine_api_requires_current_draft_and_streams_rich_steps():
    llm = LessonFakeLlm(scores=[70, 92])
    app = FastAPI()
    app.state.lesson_workflow = build_lesson_graph(llm=llm, search=fake_search)
    app.state.lesson_llm = llm
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        bad = await client.post(
            "/agent/lesson/draft", json={"input": LESSON_INPUT, "mode": "refine"}
        )
        assert bad.status_code == 422

        response = await client.post(
            "/agent/lesson/draft",
            json={
                "input": LESSON_INPUT,
                "mode": "refine",
                "currentDraft": make_draft(title="旧版：分数的意义"),
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["mode"] == "refine"
        assert body["draft"]["title"].startswith("修订版")

        llm.critic_calls = 0
        async with client.stream(
            "POST",
            "/agent/lesson/draft/stream",
            json={
                "input": LESSON_INPUT,
                "mode": "refine",
                "currentDraft": make_draft(title="旧版：分数的意义"),
            },
        ) as stream_response:
            raw = "".join([chunk async for chunk in stream_response.aiter_text()])

    events = _parse_sse(raw)
    step_events = [payload for event, payload in events if event == "step"]
    assert [payload["node"] for payload in step_events] == [
        "retrieve",
        "critic",
        "revise",
        "critic",
        "finalize",
    ]
    critic_steps = [payload for payload in step_events if payload["node"] == "critic"]
    assert [payload["round"] for payload in critic_steps] == [1, 2]
    assert [payload["score"] for payload in critic_steps] == [70.0, 92.0]
    assert critic_steps[0]["issues"] == 1
    finalize = next(payload for payload in step_events if payload["node"] == "finalize")
    assert finalize["stoppedBy"] == "quality_met"
    assert finalize["score"] == 92.0
    assert finalize["revisionCount"] == 1


async def fake_external_search(query, top_k):
    return [
        {
            "documentName": "示例教研资料-核心素养与教学建议.md",
            "headingPath": "分数的意义",
            "snippet": "用 4 个苹果平均分给 2 人，引出单位 1。",
            "score": 0.9,
            "source": "mcp",
            "server": "filesystem",
        }
    ]


async def test_lesson_retrieve_merges_external_mcp_knowledge_without_knowledge_base():
    llm = LessonFakeLlm(scores=[90])
    graph = build_lesson_graph(llm=llm, search=None, external_search=fake_external_search)
    input_without_kb = {**LESSON_INPUT, "knowledgeBaseIds": []}
    result = await graph.ainvoke(build_initial_state(input_without_kb, max_revisions=1))

    assert len(result["knowledge"]) == 1
    assert result["knowledge"][0]["source"] == "mcp"
    assert result["knowledge"][0]["documentName"] == "示例教研资料-核心素养与教学建议.md"
    assert "external=1" in result["trace"][0]["detail"]
    draft_prompt = next(call["prompt"] for call in llm.calls if "资深教研员" in call["system"])
    assert "外部 MCP 教研资料" in draft_prompt
    assert "单位 1" in draft_prompt


async def test_lesson_stream_reports_external_hits_and_exposes_knowledge():
    llm = LessonFakeLlm(scores=[90])
    app = FastAPI()
    app.state.lesson_workflow = build_lesson_graph(
        llm=llm, search=fake_search, external_search=fake_external_search
    )
    app.state.lesson_llm = llm
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async with client.stream(
            "POST",
            "/agent/lesson/draft/stream",
            json={"input": LESSON_INPUT, "maxRevisions": 1, "qualityThreshold": 80},
        ) as stream_response:
            raw = "".join([chunk async for chunk in stream_response.aiter_text()])

    events = _parse_sse(raw)
    retrieve_step = next(
        payload for event, payload in events if event == "step" and payload["node"] == "retrieve"
    )
    assert retrieve_step["hits"] == 2
    assert retrieve_step["externalHits"] == 1
    done = next(payload for event, payload in events if event == "done")
    assert any(item.get("source") == "mcp" for item in done["knowledge"])


async def test_lesson_workflow_injects_user_profile_and_memories(tmp_path):
    from app.memory.store import MemoryStore

    store = await MemoryStore.create(tmp_path / "memory.db")
    try:
        await store.remember(
            ["user", "default"],
            text="《分数的意义》偏好情境导入，每节课活动不超过 2 个",
            kind="preference",
            confidence=0.9,
            source="manual",
        )
        await store.set_profile("- 教学偏好：情境导入\n- 注意：活动不超过 2 个", source="manual")
        llm = LessonFakeLlm(scores=[90])
        graph = build_lesson_graph(llm=llm, search=None, memory=store)
        result = await graph.ainvoke(build_initial_state(LESSON_INPUT, max_revisions=0))

        assert len(result["memories"]) == 1
        assert "情境导入" in result["memories"][0]["text"]
        assert "活动不超过 2 个" in result["userProfile"]
        retrieve_step = next(step for step in result["trace"] if step["node"] == "retrieve")
        assert "memories=1" in retrieve_step["detail"]
        draft_prompt = next(call["prompt"] for call in llm.calls if "资深教研员" in call["system"])
        assert "教师画像与长期记忆" in draft_prompt
        assert "情境导入" in draft_prompt
        assert "活动不超过 2 个" in draft_prompt
        critic_prompt = next(call["prompt"] for call in llm.calls if "评审专家" in call["system"])
        assert "教师长期偏好与要求" in critic_prompt
        assert "情境导入" in critic_prompt

        # 其他用户（userId 不同）看不到这份记忆与画像
        llm_other = LessonFakeLlm(scores=[90])
        graph_other = build_lesson_graph(llm=llm_other, search=None, memory=store)
        result_other = await graph_other.ainvoke(
            build_initial_state(LESSON_INPUT, max_revisions=0, user_id="u_other")
        )
        assert result_other["memories"] == [] and result_other["userProfile"] == ""
        draft_prompt_other = next(
            call["prompt"] for call in llm_other.calls if "资深教研员" in call["system"]
        )
        assert "教师画像与长期记忆" not in draft_prompt_other

        # 其他用户（userId 不同）看不到这份记忆与画像
        llm_other = LessonFakeLlm(scores=[90])
        graph_other = build_lesson_graph(llm=llm_other, search=None, memory=store)
        result_other = await graph_other.ainvoke(
            build_initial_state(LESSON_INPUT, max_revisions=0, user_id="u_other")
        )
        assert result_other["memories"] == [] and result_other["userProfile"] == ""
        draft_prompt_other = next(
            call["prompt"] for call in llm_other.calls if "资深教研员" in call["system"]
        )
        assert "教师画像与长期记忆" not in draft_prompt_other

        # 关闭记忆后不再注入画像与记忆
        await store.set_enabled(False)
        llm2 = LessonFakeLlm(scores=[90])
        graph2 = build_lesson_graph(llm=llm2, search=None, memory=store)
        result2 = await graph2.ainvoke(build_initial_state(LESSON_INPUT, max_revisions=0))
        assert result2["memories"] == [] and result2["userProfile"] == ""
        draft_prompt2 = next(call["prompt"] for call in llm2.calls if "资深教研员" in call["system"])
        assert "教师画像与长期记忆" not in draft_prompt2
    finally:
        await store.close()
