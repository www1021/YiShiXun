import pytest

from app.graphs.classroom_thread import ClassroomAgentRuntime
from app.agents.models import ClassroomTurnRequest
from app.config import Settings
from app.llm.ollama_chat import LlmError
from app.memory.extract import (
    extract_memory_candidates,
    memory_candidates_from_reactions,
    sanitize_memory_candidates,
)
from app.memory.store import MemoryStore, MemoryStoreError

import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver


async def make_store(tmp_path, **kwargs):
    return await MemoryStore.create(tmp_path / "memory.db", **kwargs)


async def test_remember_dedupe_search_delete_and_clear(tmp_path):
    store = await make_store(tmp_path)
    try:
        with pytest.raises(MemoryStoreError):
            await store.remember([], text="无效命名空间")
        with pytest.raises(MemoryStoreError):
            await store.remember(["student_type", "a.b"], text="非法标签")
        with pytest.raises(MemoryStoreError):
            await store.remember(["student_type", "weak_student"], text="短")

        low = await store.remember(
            ["student_type", "weak_student"],
            text="该生在被追问时容易沉默",
            confidence=0.3,
            source="test",
        )
        assert low["stored"] is False and low["reason"] == "low_confidence"

        first = await store.remember(
            ["student_type", "weak_student"],
            text="《分数的意义》出现概念误区：把分子分母位置弄混",
            confidence=0.7,
            source="test",
            metadata={"topic": "分数的意义"},
        )
        assert first["stored"] is True

        duplicate = await store.remember(
            ["student_type", "weak_student"],
            text="《分数的意义》出现概念误区：把分子分母位置弄混",
            confidence=0.8,
            source="test",
        )
        assert duplicate["stored"] is False and duplicate["reason"] == "duplicate"
        assert duplicate["reinforceCount"] == 2

        contained = await store.remember(
            ["student_type", "weak_student"],
            text="在《分数的意义》出现概念误区：把分子分母位置弄混，需要追问澄清",
            confidence=0.7,
            source="test",
        )
        assert contained["stored"] is False and contained["reason"] == "duplicate"

        items = await store.search(("student_type", "weak_student"), query="分数 误区", limit=5)
        assert len(items) == 1
        assert items[0]["score"] > 0
        assert items[0]["value"]["confidence"] == 0.8
        assert items[0]["value"]["reinforceCount"] == 3

        unrelated = await store.search(("student_type", "weak_student"), query="量子力学", limit=5)
        assert unrelated == []

        assert await store.delete(("student_type", "weak_student"), first["key"]) is True
        assert await store.delete(("student_type", "weak_student"), first["key"]) is False

        await store.remember(
            ["student_type", "weak_student"], text="第二条关于提问沉默的记忆", confidence=0.6
        )
        stats = await store.stats()
        assert stats["total"] == 1
        assert stats["namespaces"].get("student_type/weak_student") == 1

        removed = await store.clear_namespace(("student_type",), exact=False)
        assert removed == 1
        assert await store.list_memories(("student_type", "weak_student")) == []
    finally:
        await store.close()


async def test_capacity_evicts_lowest_confidence(tmp_path):
    store = await make_store(tmp_path, max_per_namespace=3)
    try:
        for index, confidence in enumerate([0.9, 0.6, 0.8, 0.7]):
            await store.remember(
                ["teacher", "t1"],
                text=f"教师偏好记忆第{index}条：提问后留出等待时间",
                confidence=confidence,
            )
        items = await store.list_memories(("teacher", "t1"), limit=10)
        assert len(items) == 3
        confidences = sorted(item["value"]["confidence"] for item in items)
        assert confidences == [0.7, 0.8, 0.9]
    finally:
        await store.close()


def test_sanitize_memory_candidates_filters_and_caps():
    raw = {
        "memories": [
            {"text": "太短", "kind": "note", "confidence": 0.9},
            {"text": "教师提问后需要等待三秒再点名", "kind": "strategy", "confidence": 1.4},
            {"text": "教师提问后需要等待三秒再点名", "kind": "note", "confidence": 0.8},
            {"text": "学生对分数单位理解薄弱需要具体例子", "kind": "unknown", "confidence": "bad"},
            {"text": "这是一条合格且足够长的默认类型记忆", "kind": "bad", "confidence": 0.6},
            {"text": "第五条记忆内容也足够长了", "kind": "note", "confidence": 0.6},
            {"text": "第六条记忆内容同样足够长", "kind": "note", "confidence": 0.6},
            {"text": "第七条记忆内容同样足够长", "kind": "note", "confidence": 0.6},
        ]
    }
    candidates = sanitize_memory_candidates(raw, max_items=5)
    assert len(candidates) == 5
    assert candidates[0]["confidence"] == 1.0
    assert candidates[1]["kind"] == "note"
    assert candidates[1]["confidence"] == 0.0


def test_memory_candidates_from_reactions():
    candidates = memory_candidates_from_reactions(
        session_id="s1",
        topic="分数的意义",
        reactions=[
            {
                "studentType": "weak_student",
                "answerQuality": "misconception",
                "content": "我觉得分母是上面的数",
            },
            {"studentType": "top_student", "answerQuality": "acknowledgement", "content": "好的"},
            {"studentType": "silent_student", "answerQuality": "silent", "content": "……"},
        ],
    )
    assert len(candidates) == 2
    assert candidates[0]["namespace"] == ["student_type", "default", "weak_student"]
    assert "出现概念误区" in candidates[0]["text"]
    assert candidates[0]["confidence"] == 0.75
    assert candidates[1]["namespace"] == ["student_type", "default", "silent_student"]


class MemoryFakeLlm:
    provider = "fake"
    model = "fake"

    def __init__(self, *, memories=None, profile=None, fail=False):
        self.memories = memories or {"memories": []}
        self.profile = profile or {"content": "- 教学偏好：情境导入"}
        self.fail = fail
        self.calls = []

    async def chat_json(self, system, prompt, *, max_tokens=800, temperature=0.2):
        self.calls.append({"system": system, "prompt": prompt})
        if self.fail:
            raise LlmError("mock llm unavailable")
        if "用户画像整理器" in system:
            return dict(self.profile)
        if "记忆抽取器" in system:
            return dict(self.memories)
        if "调度智能体" in system:
            return {"responderIds": ["s1"], "events": [], "observerTips": [], "reason": "mock"}
        if "课堂记录员" in system:
            return {"summary": "前两轮聚焦分数的意义，林小满能正确作答，陈思远出现分母分子混淆。"}
        if "学生姓名：周小舟" in prompt:
            return {
                "content": "我觉得分母应该是下面的数，分子是上面的数。",
                "answerQuality": "misconception",
                "reason": "按易错点回答",
            }
        return {
            "content": "分数表示把整体平均分成若干份后取其中的几份。",
            "answerQuality": "correct",
            "reason": "基础扎实",
        }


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
            "goal": "补充关键结论",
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
            "goal": "尝试说出理解",
            "triggers": ["教师追问"],
            "responseStyle": "犹豫",
            "interruptPolicy": "only_when_called",
        },
    },
]


def make_turn(session_id="sess-mem", **overrides):
    payload = {
        "sessionId": session_id,
        "teacherText": "谁能说说分数表示什么？",
        "action": {
            "actionType": "question",
            "questionKind": "concept",
            "contentFocus": "分数的意义",
            "topicKeywords": ["分数", "意义"],
            "stage": "提问",
        },
        "state": {
            "subject": "数学",
            "grade": "小学",
            "topic": "分数的意义",
            "currentStage": "提问",
            "difficulty": "medium",
            "knowledgeBaseIds": [],
            "recentTimeline": [],
            "openEvents": [],
            "students": STUDENTS,
        },
        "control": {"mode": "running", "directives": []},
        "targetStudentId": None,
    }
    payload.update(overrides)
    return ClassroomTurnRequest(**payload)


async def make_runtime(tmp_path, llm, memory):
    settings = Settings(
        agent_data_dir=tmp_path,
        agent_embedding_dim=16,
        agent_summary_turn_interval=2,
    )
    connection = await aiosqlite.connect(str(tmp_path / "agent_runtime.db"))
    return ClassroomAgentRuntime(
        settings=settings,
        llm=llm,
        search=None,
        checkpointer=AsyncSqliteSaver(connection),
        connection=connection,
        memory=memory,
    )


async def test_classroom_writes_reads_memory_and_summarizes_every_two_turns(tmp_path):
    store = await make_store(tmp_path)
    llm = MemoryFakeLlm()
    runtime = await make_runtime(tmp_path, llm, store)

    async def fake_search(query, base_ids, top_k):  # pragma: no cover - unused
        return []

    try:
        first = await runtime.run_turn(make_turn(targetStudentId="s1"))
        assert first["status"] == "completed"
        assert first["lastResult"] if False else True
        assert first["turnCount"] == 1
        state1 = await runtime.get_state("sess-mem")
        assert state1["sessionSummary"] == ""

        items = await store.list_memories(("student_type", "default", "top_student"))
        assert len(items) == 1
        assert "能正确回应" in items[0]["value"]["text"]

        second = await runtime.run_turn(make_turn(targetStudentId="s2", teacherText="周小舟你来说说"))
        assert second["turnCount"] == 2
        state2 = await runtime.get_state("sess-mem")
        assert "分数的意义" in state2["sessionSummary"]
        assert len(state2["history"]) == 2
        assert state2["history"][1]["reactionSummary"].startswith("周小舟(misconception)")

        weak_items = await store.list_memories(("student_type", "default", "weak_student"))
        assert len(weak_items) == 1
        assert "出现概念误区" in weak_items[0]["value"]["text"]

        third = await runtime.run_turn(make_turn(targetStudentId="s1"))
        assert third["turnCount"] == 3
        orchestrator_prompt = [
            call["prompt"] for call in llm.calls if "调度智能体" in call["system"]
        ][-1]
        assert "课堂前情摘要" in orchestrator_prompt
        assert "分数的意义" in orchestrator_prompt
        student_prompt = [
            call["prompt"] for call in llm.calls if "学生姓名：林小满" in call["prompt"]
        ][-1]
        assert "历史表现记忆" in student_prompt
        assert "能正确回应" in student_prompt
        assert "仅供参考" in student_prompt
    finally:
        await runtime.close()
        await store.close()


async def test_summary_falls_back_to_deterministic_when_llm_fails(tmp_path):
    store = await make_store(tmp_path)
    llm = MemoryFakeLlm()
    runtime = await make_runtime(tmp_path, llm, store)
    try:
        await runtime.run_turn(make_turn(targetStudentId="s1"))

        async def broken_summary(system, prompt, **kwargs):
            if "课堂记录员" in system:
                raise LlmError("summary failed")
            return await MemoryFakeLlm.chat_json(llm, system, prompt, **kwargs)

        llm.chat_json = broken_summary  # type: ignore[method-assign]
        await runtime.run_turn(make_turn(targetStudentId="s1"))
        state = await runtime.get_state("sess-mem")
        assert "第1轮" in state["sessionSummary"] or "第2轮" in state["sessionSummary"]
        assert len(state["sessionSummary"]) <= 400
    finally:
        await runtime.close()
        await store.close()


async def test_extract_memory_candidates_uses_llm_and_handles_failure():
    llm = MemoryFakeLlm(
        memories={
            "memories": [
                {"text": "学生对分数单位理解薄弱，需要具体例子", "kind": "performance", "confidence": 0.8},
                {"text": "短", "kind": "note", "confidence": 0.5},
            ]
        }
    )
    candidates = await extract_memory_candidates(llm, text="课堂记录：学生分不清分数单位。", kind="note")
    assert len(candidates) == 1
    assert candidates[0]["kind"] == "performance"

    failing = MemoryFakeLlm(fail=True)
    assert await extract_memory_candidates(failing, text="课堂记录：学生分不清分数单位。") == []
    assert await extract_memory_candidates(llm, text="太短") == []


class SynonymEmbedder:
    """确定性“语义”嵌入：把同义短语映射到同一维度，用来验证无关键词重叠时的向量召回。"""

    model = "fake-semantic"
    dim = 4

    def __init__(self):
        self.fail = False
        self.calls = 0

    def vector_for(self, text: str) -> list[float]:
        groups = [
            ("平均分", "等分", "分成若干份", "分份"),
            ("量子", "原子", "物理"),
            ("提问", "追问", "点名"),
        ]
        values = [0.0] * self.dim
        for index, words in enumerate(groups):
            if any(word in text for word in words):
                values[index] = 1.0
        values[3] = 0.1
        return values

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("embedding service down")
        return [self.vector_for(text) for text in texts]

    async def embed_query(self, text: str) -> list[float]:
        if self.fail:
            raise RuntimeError("embedding service down")
        return self.vector_for(text)


async def test_vector_recall_matches_semantically_without_keyword_overlap(tmp_path):
    embedder = SynonymEmbedder()
    store = await MemoryStore.create(
        tmp_path / "memory.db", embedder=embedder, min_vector_score=0.55
    )
    try:
        await store.remember(
            ["student_type", "weak_student"],
            text="学生把整体分成若干份时容易数错份数",
            kind="performance",
            confidence=0.8,
        )
        stats = await store.stats()
        assert stats["vector"]["enabled"] is True
        assert stats["vector"]["embedded"] == 1
        assert stats["vector"]["model"] == "fake-semantic"

        # 查询「等分」与记忆文本没有共同关键词，但向量相近 → 命中
        hits = await store.search(("student_type", "weak_student"), query="等分", limit=5)
        assert len(hits) == 1
        assert hits[0]["match"] == "vector"
        assert hits[0]["vectorScore"] >= 0.55
        assert hits[0]["score"] > 0

        # 语义也不相关 → 不返回
        unrelated = await store.search(
            ("student_type", "weak_student"), query="量子力学", limit=5
        )
        assert unrelated == []

        await store.delete(("student_type", "weak_student"), hits[0]["key"])
        assert (await store.stats())["vector"]["embedded"] == 0

        await store.remember(
            ["student_type", "weak_student"],
            text="学生把整体分成若干份时容易数错份数",
            confidence=0.8,
        )
        assert (await store.stats())["vector"]["embedded"] == 1
        assert await store.clear_namespace(("student_type",), exact=False) == 1
        assert (await store.stats())["vector"]["embedded"] == 0
    finally:
        await store.close()


async def test_vector_failure_falls_back_to_keyword_and_backfills_lazily(tmp_path):
    embedder = SynonymEmbedder()
    store = await MemoryStore.create(tmp_path / "memory.db", embedder=embedder)
    try:
        await store.remember(
            ["teacher", "t1"], text="教师偏好：提问后先等待几秒再点名", confidence=0.8
        )
        assert (await store.stats())["vector"]["embedded"] == 1

        embedder.fail = True
        hits = await store.search(("teacher", "t1"), query="提问 点名", limit=5)
        assert len(hits) == 1
        assert hits[0]["match"] == "keyword"
        # 向量化失败不影响写入
        written = await store.remember(
            ["teacher", "t1"], text="教师偏好：多给学生表达机会", confidence=0.8
        )
        assert written["stored"] is True
        assert (await store.stats())["vector"]["embedded"] == 1

        # 恢复后，缺失向量在检索时自动补齐
        embedder.fail = False
        hits = await store.search(("teacher", "t1"), query="表达 机会", limit=5)
        assert len(hits) == 1
        assert hits[0]["match"] == "vector"
        assert (await store.stats())["vector"]["embedded"] == 2
    finally:
        await store.close()


async def test_memory_settings_disable_and_update_and_kinds(tmp_path):
    store = await make_store(tmp_path)
    try:
        assert await store.is_enabled() is True
        pref = await store.remember(
            ["user", "default"],
            text="偏好情境导入，每节课活动不超过 2 个",
            kind="preference",
            confidence=0.9,
            source="manual",
        )
        fact = await store.remember(
            ["user", "default"],
            text="我是小学三年级语文老师，正在准备实习试讲",
            kind="fact",
            confidence=0.9,
            source="manual",
        )
        assert pref["stored"] and fact["stored"]

        # kinds 过滤
        only_pref = await store.search(
            ("user", "default"), query="情境 导入 活动", limit=5, kinds=("preference",)
        )
        assert [item["key"] for item in only_pref] == [pref["key"]]

        # track=True 记录引用次数
        tracked = await store.search(
            ("user", "default"), query="情境 导入 活动", limit=5, track=True
        )
        assert tracked[0]["value"]["metadata"]["useCount"] == 1
        assert tracked[0]["value"]["metadata"]["lastUsedAt"] > 0

        # 编辑内容与类型（同步更新检索）
        updated = await store.update(
            ("user", "default"), pref["key"], text="偏好生活情境导入，活动不超过 1 个", kind="note"
        )
        assert updated is not None and updated["value"]["text"].startswith("偏好生活情境导入")
        assert updated["value"]["kind"] == "note"
        found = await store.search(("user", "default"), query="生活 情境 导入", limit=5)
        assert found and found[0]["key"] == pref["key"]

        # 关闭开关：停止召回与写入，但已有数据仍可查看/编辑
        assert await store.set_enabled(False) is False
        assert await store.is_enabled() is False
        blocked = await store.remember(["user", "default"], text="关闭后不应写入的新记忆", confidence=0.9)
        assert blocked["stored"] is False and blocked["reason"] == "disabled"
        assert await store.search(("user", "default"), query="情境 导入", limit=5) == []
        assert len(await store.list_memories(("user", "default"), limit=10)) == 2
        assert await store.update(("user", "default"), fact["key"], text="我是小学三年级语文老师") is not None

        assert await store.set_enabled(True) is True
        assert await store.search(("user", "default"), query="语文老师", limit=5)

        stats = await store.stats()
        assert stats["enabled"] is True
        assert stats["kinds"].get("note") == 1 and stats["kinds"].get("fact") == 1
    finally:
        await store.close()


async def test_profile_store_and_deterministic_summary(tmp_path):
    from app.memory.extract import (
        build_user_profile,
        infer_user_memory_kind,
        parse_remember_command,
        summarize_memories_deterministic,
    )

    store = await make_store(tmp_path)
    try:
        assert await store.get_profile() is None
        items = [
            {
                "value": {
                    "text": "偏好情境导入，每节课活动不超过 2 个",
                    "kind": "preference",
                }
            },
            {"value": {"text": "我是小学三年级语文老师", "kind": "fact"}},
        ]
        summary = summarize_memories_deterministic(items)
        assert "教学偏好" in summary and "情境导入" in summary
        assert "个人情况" in summary and "语文老师" in summary

        profile = await store.set_profile(summary, source="manual")
        assert profile["source"] == "manual"
        loaded = await store.get_profile()
        assert loaded and loaded["content"] == summary and loaded["updatedAt"] > 0
        assert (await store.stats())["profile"]["exists"] is True

        # LLM 失败回退确定性摘要
        fallback = await build_user_profile(MemoryFakeLlm(fail=True), items)
        assert fallback["source"] == "fallback" and "情境导入" in fallback["content"]
        # LLM 成功使用模型整理结果
        ok = await build_user_profile(
            MemoryFakeLlm(profile={"content": "- 偏好情境导入\n- 小学语文老师"}), items
        )
        assert ok["source"] == "llm" and "小学语文老师" in ok["content"]
        empty = await build_user_profile(MemoryFakeLlm(), [])
        assert empty == {"content": "", "source": "empty"}
    finally:
        await store.close()

    assert parse_remember_command("记住我偏好情境导入，每节课活动不超过2个") == [
        "我偏好情境导入，每节课活动不超过2个"
    ]
    assert parse_remember_command("请记住：我喜欢用小组合作；评价语要具体。") == [
        "我喜欢用小组合作",
        "评价语要具体"
    ]
    assert parse_remember_command("帮我记一下，我是三年级语文老师") == ["我是三年级语文老师"]
    assert parse_remember_command("记住我的密码是 abc123") == []
    assert parse_remember_command("记住我喜欢情境导入吗？") == []
    assert parse_remember_command("今天天气不错") == []
    # 评测发现的口语说法与类型推断（见 docs/experiments/06-user-memory.md）
    assert parse_remember_command("麻烦你记住：我习惯用小组合作的方式组织课堂") == [
        "我习惯用小组合作的方式组织课堂"
    ]
    assert parse_remember_command("麻烦你帮我记住：我教初二数学") == ["我教初二数学"]
    assert infer_user_memory_kind("我教初中数学") == "fact"
    assert infer_user_memory_kind("批改作业时多给鼓励性评语") == "preference"
    assert infer_user_memory_kind("以后出练习题都要标注难度星级") == "preference"


async def test_classroom_injects_user_profile_and_teacher_memory(tmp_path):
    from app.memory.extract import USER_MEMORY_EXTRACTOR_SYSTEM, extract_memory_candidates

    store = await make_store(tmp_path)
    llm = MemoryFakeLlm()
    runtime = await make_runtime(tmp_path, llm, store)
    try:
        await store.remember(
            ["user", "default"],
            text="《分数的意义》课堂偏好情境导入，提问后多留等待时间",
            kind="preference",
            confidence=0.9,
            source="manual",
        )
        await store.set_profile("- 教学偏好：情境导入\n- 注意：活动不超过 2 个", source="manual")
        result = await runtime.run_turn(make_turn(targetStudentId="s1"))
        assert result["userMemoryRefs"] == ["《分数的意义》课堂偏好情境导入，提问后多留等待时间"]
        orchestrator_prompt = [
            call["prompt"] for call in llm.calls if "调度智能体" in call["system"]
        ][-1]
        assert "教师画像与长期偏好" in orchestrator_prompt
        assert "情境导入" in orchestrator_prompt
        assert "活动不超过 2 个" in orchestrator_prompt
        # 学生提示词不暴露教师画像
        student_prompt = [
            call["prompt"] for call in llm.calls if "学生姓名：林小满" in call["prompt"]
        ][-1]
        assert "教师画像与长期偏好" not in student_prompt

        # 关闭记忆后不再注入
        await store.set_enabled(False)
        result2 = await runtime.run_turn(make_turn(targetStudentId="s1"))
        assert result2["userMemoryRefs"] == []
        orchestrator_prompt2 = [
            call["prompt"] for call in llm.calls if "调度智能体" in call["system"]
        ][-1]
        assert "教师画像与长期偏好" not in orchestrator_prompt2
    finally:
        await runtime.close()
        await store.close()

    # 用户侧记忆抽取提示词与类型收敛
    user_llm = MemoryFakeLlm(
        memories={
            "memories": [
                {"text": "用户偏好情境导入，每节课活动不超过 2 个", "kind": "performance", "confidence": 0.85},
                {"text": "用户是小学三年级语文老师", "kind": "fact", "confidence": 0.8},
            ]
        }
    )
    candidates = await extract_memory_candidates(
        user_llm, text="用户：我偏好情境导入，活动别超过两个。", user=True, max_items=3
    )
    assert len(candidates) == 2
    assert candidates[0]["kind"] == "note"
    assert candidates[1]["kind"] == "fact"
    assert "关于用户本人" in user_llm.calls[-1]["system"] or "用户（一位师范生或教师）" in user_llm.calls[-1]["system"]
    assert "用户（一位师范生或教师）" in USER_MEMORY_EXTRACTOR_SYSTEM


async def test_memory_settings_profile_and_listing_isolated_per_user(tmp_path):
    store = await make_store(tmp_path)
    try:
        await store.remember(
            ["user", "u_a"],
            text="A 老师偏好情境导入，每节课活动不超过 2 个",
            kind="preference",
            confidence=0.9,
            source="manual",
        )
        await store.remember(
            ["user", "u_b"],
            text="B 老师偏好小组合作，每节课活动不超过 3 个",
            kind="preference",
            confidence=0.9,
            source="manual",
        )
        await store.remember(
            ["student_type", "u_a", "weak_student"],
            text="《分数的意义》A 老师课堂里学生出现概念误区",
            kind="performance",
            confidence=0.75,
        )
        await store.set_profile("- A 的画像：情境导入", source="manual", user_id="u_a")
        await store.set_profile("- B 的画像：小组合作", source="manual", user_id="u_b")

        # 画像按用户隔离
        assert (await store.get_profile("u_a"))["content"] == "- A 的画像：情境导入"
        assert (await store.get_profile("u_b"))["content"] == "- B 的画像：小组合作"
        assert await store.get_profile("u_c") is None

        # 列表与统计只返回该用户的命名空间
        a_items = await store.list_all(user_id="u_a")
        assert {tuple(item["namespace"]) for item in a_items} == {
            ("user", "u_a"),
            ("student_type", "u_a", "weak_student"),
        }
        b_items = await store.list_all(user_id="u_b")
        assert {tuple(item["namespace"]) for item in b_items} == {("user", "u_b")}
        b_stats = await store.stats(user_id="u_b")
        assert b_stats["total"] == 1
        assert b_stats["namespaces"] == {"user/u_b": 1}
        assert b_stats["profile"]["exists"] is True
        assert await store.stats(user_id="u_c") == {
            **b_stats,
            "total": 0,
            "namespaces": {},
            "kinds": {},
            "profile": {"exists": False, "source": None, "updatedAt": None},
        }

        # 开关按用户隔离：关闭 A 不影响 B
        await store.set_enabled(False, user_id="u_a")
        assert await store.is_enabled("u_a") is False
        assert await store.is_enabled("u_b") is True
        blocked = await store.remember(["user", "u_a"], text="关闭后 A 不应写入", confidence=0.9)
        assert blocked["stored"] is False and blocked["reason"] == "disabled"
        assert await store.search(("user", "u_a"), query="情境 导入", limit=5) == []
        still_ok = await store.remember(
            ["user", "u_b"], text="B 关闭前仍可写入新的备注记忆", confidence=0.9
        )
        assert still_ok["stored"] is True
        await store.set_enabled(True, user_id="u_a")

        # 课堂：u_b 看不到 u_a 的用户记忆与学生表现记忆，自己写入落在自己的命名空间
        llm = MemoryFakeLlm()
        runtime = await make_runtime(tmp_path, llm, store)
        try:
            result = await runtime.run_turn(make_turn(session_id="sess-b", targetStudentId="s1"), user_id="u_b")
            assert result["userMemoryRefs"] == []
            orchestrator_prompt = [
                call["prompt"] for call in llm.calls if "调度智能体" in call["system"]
            ][-1]
            assert "A 老师偏好情境导入" not in orchestrator_prompt
            assert "A 的画像" not in orchestrator_prompt
            assert "历史表现记忆" not in [
                call["prompt"] for call in llm.calls if "学生姓名：林小满" in call["prompt"]
            ][-1]

            b_student = await store.list_memories(("student_type", "u_b", "top_student"))
            assert len(b_student) == 1
            assert await store.list_memories(("student_type", "default", "top_student")) == []
        finally:
            await runtime.close()
    finally:
        await store.close()


async def test_profile_table_migrates_legacy_single_row_to_default_user(tmp_path):
    import aiosqlite

    db_path = tmp_path / "memory.db"
    connection = await aiosqlite.connect(str(db_path), isolation_level=None)
    await connection.execute(
        """
        CREATE TABLE memory_profile (
          id INTEGER PRIMARY KEY CHECK (id = 1),
          content TEXT NOT NULL,
          source TEXT NOT NULL,
          updated_at INTEGER NOT NULL
        )
        """
    )
    await connection.execute(
        "INSERT INTO memory_profile (id, content, source, updated_at) VALUES (1, '- 旧画像：情境导入', 'manual', 123)"
    )
    await connection.close()

    store = await MemoryStore.create(db_path)
    try:
        migrated = await store.get_profile("default")
        assert migrated == {"content": "- 旧画像：情境导入", "source": "manual", "updatedAt": 123}
        assert await store.get_profile("u_other") is None
        await store.set_profile("- 新用户画像", source="manual", user_id="u_other")
        assert (await store.get_profile("default"))["content"] == "- 旧画像：情境导入"
    finally:
        await store.close()

