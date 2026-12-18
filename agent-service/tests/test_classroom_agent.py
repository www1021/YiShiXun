import asyncio

import pytest
import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.graphs.classroom_thread import ClassroomAgentError, ClassroomAgentRuntime
from app.agents.models import ClassroomControlRequest, ClassroomTurnRequest
from app.config import Settings
from app.llm.ollama_chat import LlmError
from app.memory.store import MemoryStore

STUDENTS = [
    {
        "id": "s1",
        "name": "林小满",
        "type": "top_student",
        "level": "high",
        "currentStatus": "focused",
        "participationWillingness": 0.9,
        "personality": "积极",
        "knowledgeFoundation": "扎实",
        "misconception": "无",
        "behaviorBlueprint": {
            "goal": "用准确的语言补充关键结论",
            "triggers": ["开放提问"],
            "responseStyle": "条理清晰",
            "interruptPolicy": "when_question_matches",
        },
    },
    {
        "id": "s2",
        "name": "周小舟",
        "type": "weak_student",
        "level": "low",
        "currentStatus": "confused",
        "participationWillingness": 0.5,
        "personality": "慢热",
        "knowledgeFoundation": "薄弱",
        "misconception": "把分子分母位置弄混",
        "behaviorBlueprint": {
            "goal": "在追问下尝试说出自己的理解",
            "triggers": ["教师追问", "被点名"],
            "responseStyle": "犹豫、简短",
            "interruptPolicy": "only_when_called",
        },
    },
    {
        "id": "s3",
        "name": "陈小闹",
        "type": "naughty_student",
        "level": "middle",
        "currentStatus": "distracted",
        "participationWillingness": 0.4,
        "personality": "活泼",
        "knowledgeFoundation": "一般",
        "misconception": "审题不仔细",
        "behaviorBlueprint": {
            "goal": "引起同伴注意",
            "triggers": ["课堂气氛沉闷"],
            "responseStyle": "随口接话",
            "interruptPolicy": "often",
        },
    },
]


def make_summary(**overrides):
    summary = {
        "subject": "数学",
        "grade": "初中",
        "topic": "分数的意义",
        "currentStage": "提问",
        "difficulty": "medium",
        "knowledgeBaseIds": ["kb_1"],
        "recentTimeline": [{"speaker": "教师", "content": "同学们，谁能说说分数表示什么？"}],
        "openEvents": [],
        "students": STUDENTS,
    }
    summary.update(overrides)
    return summary


def make_turn(**overrides):
    payload = {
        "sessionId": "sess-1",
        "teacherText": "谁能说说分数表示什么？",
        "action": {
            "actionType": "question",
            "questionKind": "concept",
            "contentFocus": "分数的意义",
            "topicKeywords": ["分数", "意义"],
            "stage": "提问",
        },
        "state": make_summary(),
        "control": {"mode": "running", "directives": []},
    }
    payload.update(overrides)
    return ClassroomTurnRequest(**payload)


class FakeChatClient:
    provider = "fake"
    model = "fake-model"

    def __init__(
        self,
        *,
        orchestrator=None,
        student_replies=None,
        fail=False,
        student_delay=0.0,
    ):
        self.orchestrator = orchestrator or {
            "responderIds": ["s1"],
            "events": [],
            "observerTips": [],
            "reason": "mock",
        }
        self.student_replies = student_replies or {}
        self.fail = fail
        self.student_delay = student_delay
        self.calls = []
        self.active_students = 0
        self.max_active_students = 0
        self._lock = asyncio.Lock()

    async def chat_json(self, system, prompt, *, max_tokens=800, temperature=0.2):
        self.calls.append({"system": system, "prompt": prompt})
        if self.fail:
            raise LlmError("mock llm unavailable")
        if "调度智能体" in system:
            return dict(self.orchestrator)
        if "课堂记录员" in system:
            return {"summary": "前两轮围绕分数的意义展开，林小满能正确作答，课堂互动良好。"}
        async with self._lock:
            self.active_students += 1
            self.max_active_students = max(self.max_active_students, self.active_students)
        try:
            if self.student_delay:
                await asyncio.sleep(self.student_delay)
            for name, reply in self.student_replies.items():
                if f"学生姓名：{name}" in prompt:
                    return dict(reply)
            return {
                "content": "我觉得这个知识点要结合例子来理解。",
                "answerQuality": "partial",
                "reason": "mock",
            }
        finally:
            async with self._lock:
                self.active_students -= 1


async def make_runtime(
    tmp_path, llm, search=None, memory=None, external_search=None, **setting_overrides
):
    settings = Settings(
        agent_data_dir=tmp_path, agent_embedding_dim=16, **setting_overrides
    )
    connection = await aiosqlite.connect(str(tmp_path / "agent_runtime.db"))
    return ClassroomAgentRuntime(
        settings=settings,
        llm=llm,
        search=search,
        checkpointer=AsyncSqliteSaver(connection),
        connection=connection,
        memory=memory,
        external_search=external_search,
    )


async def test_turn_runs_retrieval_and_parallel_student_actors(tmp_path):
    search_calls = []

    async def fake_search(query, base_ids, top_k):
        search_calls.append((query, base_ids, top_k))
        return [
            {
                "documentName": "课标.md",
                "headingPath": "分数的意义",
                "snippet": "分数表示整体与部分的关系。",
                "score": 0.9,
            }
        ]

    llm = FakeChatClient(
        orchestrator={
            "responderIds": ["s1", "s2", "s3"],
            "events": [{"type": "off_topic", "description": "有学生开始讨论与课堂无关的动画片"}],
            "observerTips": [],
            "reason": "多人符合触发条件",
        },
        student_replies={
            "林小满": {
                "content": "分数表示把整体平均分成若干份后取其中的几份。",
                "answerQuality": "correct",
                "reason": "基础扎实",
            },
            "周小舟": {
                "content": "我猜分数是不是先分成几份再取一份？",
                "answerQuality": "partial",
                "reason": "不太确定",
            },
            "陈小闹": {
                "content": "老师，刚才说的动画片是不是要放？",
                "answerQuality": "off_topic",
                "reason": "走神",
            },
        },
        student_delay=0.05,
    )
    runtime = await make_runtime(tmp_path, llm, fake_search)
    try:
        result = await runtime.run_turn(make_turn())
        assert result["status"] == "completed"
        assert result["turnCount"] == 1
        assert result["plan"]["responderIds"] == ["s1", "s2", "s3"]
        assert result["plan"]["events"][0]["type"] == "off_topic"
        assert result["plan"]["stoppedBy"] == "completed"
        assert {reaction["studentId"] for reaction in result["reactions"]} == {"s1", "s2", "s3"}
        assert all(reaction["generationMode"] == "llm" for reaction in result["reactions"])
        assert llm.max_active_students >= 2
        assert search_calls and search_calls[0][1] == ["kb_1"]
        nodes = [step["node"] for step in result["trace"]]
        assert nodes[0] == "retrieve"
        assert "orchestrate" in nodes
        assert nodes.count("student_actor") == 3
        assert nodes[-1] == "observer"
        orchestrator_prompt = next(
            call["prompt"] for call in llm.calls if "调度智能体" in call["system"]
        )
        assert "知识库参考" in orchestrator_prompt
        assert "分数的意义" in orchestrator_prompt
    finally:
        await runtime.close()


async def test_pause_blocks_turns_until_resumed_with_steer_directives(tmp_path):
    llm = FakeChatClient(
        orchestrator={
            "responderIds": ["s1"],
            "events": [],
            "observerTips": ["关注还没有发言的学生"],
            "reason": "mock",
        }
    )
    runtime = await make_runtime(tmp_path, llm)
    try:
        first = await runtime.run_turn(make_turn())
        assert first["turnCount"] == 1
        calls_before_pause = len(llm.calls)

        paused = await runtime.control(ClassroomControlRequest(sessionId="sess-1", action="pause"))
        assert paused["control"]["mode"] == "paused"

        blocked = await runtime.run_turn(make_turn(teacherText="继续讲课"))
        assert blocked["status"] == "paused"
        assert blocked["reactions"] == []
        assert len(llm.calls) == calls_before_pause

        steered = await runtime.control(
            ClassroomControlRequest(
                sessionId="sess-1", action="steer", instruction="点名让沉默的学生回答"
            )
        )
        assert steered["control"]["directives"][0]["instruction"] == "点名让沉默的学生回答"

        with pytest.raises(ClassroomAgentError) as empty_error:
            await runtime.control(
                ClassroomControlRequest(sessionId="sess-1", action="steer", instruction="  ")
            )
        assert empty_error.value.status_code == 400

        resumed = await runtime.control(
            ClassroomControlRequest(sessionId="sess-1", action="resume")
        )
        assert resumed["control"]["mode"] == "running"
        assert len(resumed["control"]["directives"]) == 1

        second = await runtime.run_turn(make_turn(teacherText="那请一位同学具体说说"))
        assert second["status"] == "completed"
        assert second["turnCount"] == 2
        orchestrator_prompt = [
            call["prompt"] for call in llm.calls if "调度智能体" in call["system"]
        ][-1]
        assert "点名让沉默的学生回答" in orchestrator_prompt
        assert "最高优先级" in orchestrator_prompt
        student_prompt = [
            call["prompt"] for call in llm.calls if "学生姓名：" in call["prompt"]
        ][-1]
        assert "点名让沉默的学生回答" in student_prompt

        cleared = await runtime.control(
            ClassroomControlRequest(sessionId="sess-1", action="clear_steer")
        )
        assert cleared["control"]["directives"] == []
        state = await runtime.get_state("sess-1")
        assert state["turnCount"] == 2
        assert len(state["history"]) == 2
    finally:
        await runtime.close()


async def test_steer_directive_limits(tmp_path):
    runtime = await make_runtime(tmp_path, FakeChatClient())
    try:
        with pytest.raises(ClassroomAgentError) as too_long:
            await runtime.control(
                ClassroomControlRequest(sessionId="sess-2", action="steer", instruction="字" * 201)
            )
        assert too_long.value.status_code == 400
        for index in range(5):
            await runtime.control(
                ClassroomControlRequest(
                    sessionId="sess-2", action="steer", instruction=f"指令{index}"
                )
            )
        with pytest.raises(ClassroomAgentError) as too_many:
            await runtime.control(
                ClassroomControlRequest(sessionId="sess-2", action="steer", instruction="第六条")
            )
        assert too_many.value.status_code == 400
        assert "最多保留 5 条" in str(too_many.value)
    finally:
        await runtime.close()


async def test_llm_failure_falls_back_to_deterministic_plan_and_answers(tmp_path):
    llm = FakeChatClient(fail=True)
    runtime = await make_runtime(tmp_path, llm)
    try:
        result = await runtime.run_turn(make_turn())
        assert result["status"] == "completed"
        plan = result["plan"]
        assert plan["stoppedBy"] == "llm_unavailable"
        assert plan["responderIds"] == ["s1", "s2"]
        assert plan["events"] == []
        assert len(result["reactions"]) == 2
        assert all(reaction["generationMode"] == "fallback" for reaction in result["reactions"])
        assert all(reaction["validationPassed"] is False for reaction in result["reactions"])
        assert all(len(reaction["content"]) >= 10 for reaction in result["reactions"])
        assert result["turnCount"] == 1
    finally:
        await runtime.close()


async def test_plan_sanitizes_unknown_students_events_and_tips(tmp_path):
    llm = FakeChatClient(
        orchestrator={
            "responderIds": ["s1", "ghost", "s1", "s2", "s3", "s4"],
            "events": [
                {"type": "unknown_event", "description": "非法事件类型不应通过"},
                {"type": "wrong_answer", "description": "短"},
                {"type": "time_risk", "description": "剩余时间不足，可能讲不完练习环节"},
                {"type": "no_response", "description": "第二条有效事件但应被截断"},
            ],
            "observerTips": ["可以点名让后排走神的学生复述结论", "追问回答不完整的学生补充依据", "第三条提示超过上限应被截断"],
            "reason": "测试清洗",
        }
    )
    runtime = await make_runtime(tmp_path, llm)
    try:
        result = await runtime.run_turn(make_turn())
        plan = result["plan"]
        assert plan["responderIds"] == ["s1", "s2", "s3"]
        assert [event["type"] for event in plan["events"]] == ["time_risk"]
        assert len(plan["observerTips"]) == 2
        assert result["observerTips"] == [
            "可以点名让后排走神的学生复述结论",
            "追问回答不完整的学生补充依据",
        ]
    finally:
        await runtime.close()


async def test_target_student_override_limits_responders(tmp_path):
    llm = FakeChatClient(
        orchestrator={
            "responderIds": ["s1", "s2"],
            "events": [],
            "observerTips": [],
            "reason": "x",
        },
        student_replies={
            "周小舟": {
                "content": "我试试看，分数可能是把整体分成几份。",
                "answerQuality": "partial",
                "reason": "被点名后尝试回答",
            }
        },
    )
    runtime = await make_runtime(tmp_path, llm)
    try:
        result = await runtime.run_turn(
            make_turn(targetStudentId="s2", teacherText="周小舟你来回答")
        )
        assert result["plan"]["responderIds"] == ["s2"]
        assert [reaction["studentId"] for reaction in result["reactions"]] == ["s2"]
        assert result["reactions"][0]["eventType"] == "partial_answer"
        assert "被点名" in result["reactions"][0]["triggeredBy"]
    finally:
        await runtime.close()


async def test_thread_checkpoint_persists_across_runtime_restart(tmp_path):
    llm = FakeChatClient()
    runtime = await make_runtime(tmp_path, llm)
    try:
        first = await runtime.run_turn(make_turn())
        assert first["turnCount"] == 1
    finally:
        await runtime.close()

    runtime_again = await make_runtime(tmp_path, llm)
    try:
        state = await runtime_again.get_state("sess-1")
        assert state["turnCount"] == 1
        second = await runtime_again.run_turn(make_turn(teacherText="下一位同学来说说"))
        assert second["turnCount"] == 2
    finally:
        await runtime_again.close()


async def test_turn_reports_memories_used_for_responding_students(tmp_path):
    memory = await MemoryStore.create(tmp_path / "memory.db", min_confidence=0.55)
    await memory.remember(
        ["student_type", "weak_student"],
        text="分数意义理解薄弱，回答分数问题时容易紧张沉默",
        kind="performance",
        confidence=0.8,
    )
    llm = FakeChatClient(
        orchestrator={
            "responderIds": ["s2"],
            "events": [],
            "observerTips": [],
            "reason": "基础薄弱学生需要练习表达",
        }
    )
    runtime = await make_runtime(tmp_path, llm, memory=memory)
    try:
        result = await runtime.run_turn(make_turn())
        refs = result["memoryRefs"]
        assert len(refs) == 1
        assert refs[0]["studentId"] == "s2"
        assert refs[0]["studentName"] == "周小舟"
        assert refs[0]["studentType"] == "weak_student"
        assert refs[0]["memories"]
        student_prompt = next(
            call["prompt"] for call in llm.calls if "学生姓名：周小舟" in call["prompt"]
        )
        assert "历史表现记忆" in student_prompt
        # 本轮未应答的学生不会出现在 memoryRefs 中
        assert all(ref["studentId"] == "s2" for ref in refs)
    finally:
        await runtime.close()
        await memory.close()


async def test_turn_retrieve_merges_external_mcp_knowledge(tmp_path):
    calls = []

    async def fake_external_search(query, top_k):
        calls.append((query, top_k))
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

    llm = FakeChatClient()
    runtime = await make_runtime(tmp_path, llm, external_search=fake_external_search)
    try:
        result = await runtime.run_turn(make_turn())
        assert calls and calls[0][1] == 2
        retrieve_trace = next(step for step in result["trace"] if step["node"] == "retrieve")
        assert "external=1" in retrieve_trace["detail"]
        assert retrieve_trace["ok"] is True
        orchestrator_prompt = next(
            call["prompt"] for call in llm.calls if "调度智能体" in call["system"]
        )
        assert "示例教研资料-核心素养与教学建议.md" in orchestrator_prompt
        assert "单位 1" in orchestrator_prompt
    finally:
        await runtime.close()
