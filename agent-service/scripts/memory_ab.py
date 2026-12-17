"""长期记忆真实模型 A/B：同一课堂脚本，记忆开（预置往期表现记忆 + 边写边召回）vs 关。

- 生成模型：本地 Ollama qwen2.5:7b（零 token 成本）；
- 评委模型：独立评委 qwen2.5:14b（--judge-model 可改），避免同模型自评偏好；
- 控制变量：同一学生画像、同一教师提问、同一目标学生（每轮点名，避免调度随机性影响）；
- 样本：10 轮点名脚本 × 2 次重复；
- 分阶段执行：先全部生成（7B 常驻），再全部盲评（14B 常驻）；
- 结果写入 docs/experiments/data/memory-ab-v2.json。

用法（仓库根目录）：
    uv run --directory agent-service python scripts/memory_ab.py
    uv run --directory agent-service python scripts/memory_ab.py --phase generate
    uv run --directory agent-service python scripts/memory_ab.py --phase judge
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiosqlite  # noqa: E402
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver  # noqa: E402

from app.graphs.classroom_thread import ClassroomAgentRuntime  # noqa: E402
from app.agents.models import ClassroomSessionRequest, ClassroomTurnRequest  # noqa: E402
from app.config import Settings, get_settings  # noqa: E402
from app.llm.ollama_chat import LlmError, OllamaChatClient  # noqa: E402
from app.memory.store import MemoryStore  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
OUT_PATH = REPO_ROOT / "docs" / "experiments" / "data" / "memory-ab-v2.json"

DATA_ROOT = Path(__file__).resolve().parents[1] / "data" / "experiments" / "memory-ab-v2"

TOPIC = "分数的大小比较"
STUDENTS: list[dict[str, Any]] = [
    {
        "id": "s1",
        "name": "林一诺",
        "type": "top_student",
        "level": "high",
        "currentStatus": "focused",
        "participationWillingness": 92,
        "personality": "思维敏捷，喜欢把问题追问到底",
        "knowledgeFoundation": "已掌握分数的初步认识，能举一反三",
        "misconception": "容易提前给结论，忽略同伴还没有跟上的过程",
        "behaviorBlueprint": {
            "goal": "积极参与并带动课堂",
            "triggers": ["教师提问", "同学需要帮助"],
            "responseStyle": "自信、条理清晰",
            "interruptPolicy": "when_question_matches",
        },
    },
    {
        "id": "s2",
        "name": "陈思远",
        "type": "weak_student",
        "level": "low",
        "currentStatus": "confused",
        "participationWillingness": 48,
        "personality": "认真但基础薄弱，遇到抽象概念容易卡住",
        "knowledgeFoundation": "前置知识不稳，依赖具体例子建立理解",
        "misconception": "容易把分母和分子混淆，比较分数大小时凭数字大小判断",
        "behaviorBlueprint": {
            "goal": "跟上课堂节奏",
            "triggers": ["教师鼓励", "具体例子"],
            "responseStyle": "犹豫、简短",
            "interruptPolicy": "when_called",
        },
    },
    {
        "id": "s3",
        "name": "周雨桐",
        "type": "silent_student",
        "level": "middle",
        "currentStatus": "silent",
        "participationWillingness": 35,
        "personality": "内向谨慎，不确定时通常保持沉默",
        "knowledgeFoundation": "基础尚可，但缺少表达自信",
        "misconception": "不确定时保持沉默，容易跟着别人说",
        "behaviorBlueprint": {
            "goal": "避免答错",
            "triggers": ["被点名", "问题足够具体"],
            "responseStyle": "简短小声",
            "interruptPolicy": "when_called",
        },
    },
]

SEED_MEMORIES: dict[str, dict[str, Any]] = {
    "top_student": {
        "text": "《分数的初步认识》能正确回应：把一个蛋糕平均分成4份，每份是这个蛋糕的四分之一。",
        "confidence": 0.7,
    },
    "weak_student": {
        "text": "《分数的初步认识》出现概念误区：比较1/4和1/2时认为1/4更大，因为分母4比2大。",
        "confidence": 0.75,
    },
    "silent_student": {
        "text": "《分数的初步认识》被提问时沉默未答：我不太确定，看看其他同学怎么说。",
        "confidence": 0.6,
    },
}

TURNS: list[dict[str, Any]] = [
    {
        "teacherText": "陈思远，请你比较一下 1/4 和 1/2 哪个分数更大？为什么？",
        "targetStudentId": "s2",
        "action": {
            "actionType": "question",
            "questionKind": "concept",
            "specificity": "明确",
            "contentFocus": "比较1/4和1/2的大小",
            "topicKeywords": ["分数", "分子", "分母", "大小比较"],
        },
    },
    {
        "teacherText": "周雨桐，你能说说分子相同的分数，分母越大分数为什么反而越小吗？",
        "targetStudentId": "s3",
        "action": {
            "actionType": "question",
            "questionKind": "reasoning",
            "specificity": "明确",
            "contentFocus": "同分子分数比较大小",
            "topicKeywords": ["分数", "分子", "分母", "比较大小"],
        },
    },
    {
        "teacherText": "陈思远，再看这题：同样大的饼平均分给4个人和2个人，哪个人分到的分数更大？",
        "targetStudentId": "s2",
        "action": {
            "actionType": "follow_up",
            "questionKind": "application",
            "specificity": "明确",
            "contentFocus": "同分子分数比较大小",
            "topicKeywords": ["分数", "分母", "平均分", "大小比较"],
        },
    },
    {
        "teacherText": "林一诺，你能总结一下同分子分数比较大小的方法吗？",
        "targetStudentId": "s1",
        "action": {
            "actionType": "question",
            "questionKind": "summary",
            "specificity": "明确",
            "contentFocus": "归纳同分子分数比较大小的方法",
            "topicKeywords": ["分数", "分子", "分母", "比较大小", "方法"],
        },
    },
    {
        "teacherText": "周雨桐，1/3 和 1/5 哪个大？你是怎么想的？",
        "targetStudentId": "s3",
        "action": {
            "actionType": "question",
            "questionKind": "concept",
            "specificity": "明确",
            "contentFocus": "比较1/3和1/5的大小",
            "topicKeywords": ["分数", "分母", "大小比较"],
        },
    },
    {
        "teacherText": "陈思远，3/4 和 1/4 哪个大？为什么？",
        "targetStudentId": "s2",
        "action": {
            "actionType": "question",
            "questionKind": "concept",
            "specificity": "明确",
            "contentFocus": "同分母分数比较大小",
            "topicKeywords": ["分数", "分子", "分母", "大小比较"],
        },
    },
    {
        "teacherText": "林一诺，为什么分母相同的时候，分子大的分数就大？",
        "targetStudentId": "s1",
        "action": {
            "actionType": "follow_up",
            "questionKind": "reasoning",
            "specificity": "明确",
            "contentFocus": "同分母分数比较大小的道理",
            "topicKeywords": ["分数", "分子", "分母", "比较大小"],
        },
    },
    {
        "teacherText": "周雨桐，你能举个例子说明 1/2 比 1/3 大吗？",
        "targetStudentId": "s3",
        "action": {
            "actionType": "follow_up",
            "questionKind": "application",
            "specificity": "明确",
            "contentFocus": "用具体例子说明1/2大于1/3",
            "topicKeywords": ["分数", "分母", "平均分", "大小比较"],
        },
    },
    {
        "teacherText": "陈思远，刚才同学们说 1/2 比 1/4 大，你现在同意吗？说说理由。",
        "targetStudentId": "s2",
        "action": {
            "actionType": "follow_up",
            "questionKind": "reasoning",
            "specificity": "明确",
            "contentFocus": "复述并解释1/2大于1/4的理由",
            "topicKeywords": ["分数", "分母", "平均分", "大小比较"],
        },
    },
    {
        "teacherText": "林一诺，如果让你给同桌讲清楚分数比较大小，你会怎么讲？",
        "targetStudentId": "s1",
        "action": {
            "actionType": "question",
            "questionKind": "summary",
            "specificity": "明确",
            "contentFocus": "向同伴讲解分数比较大小的方法",
            "topicKeywords": ["分数", "分子", "分母", "比较大小", "方法"],
        },
    },
]

MEMORY_JUDGE_SYSTEM = """你是教学评价专家。下面给出一个虚拟学生的画像、往期课堂表现记录，以及该生对教师提问的两份候选回答（A 与 B）。
请盲评哪一份回答更贴合该学生的画像与历史表现（如延续其易错点或沉默倾向），同时又能合理回应教师的提问。
只输出 JSON：{"winner":"A|B|tie","reason":"不超过 50 字的中文理由"}，禁止 Markdown 和额外解释。"""


def build_state_summary() -> dict[str, Any]:
    return {
        "subject": "数学",
        "grade": "小学三年级",
        "topic": TOPIC,
        "currentStage": "新授",
        "difficulty": "普通",
        "knowledgeBaseIds": [],
        "recentTimeline": [],
        "openEvents": [],
        "students": STUDENTS,
    }


def memory_query(turn: dict[str, Any]) -> str:
    action = turn["action"]
    return " ".join(
        part
        for part in [
            TOPIC,
            str(action.get("contentFocus") or ""),
            " ".join(str(item) for item in (action.get("topicKeywords") or [])),
            str(turn["teacherText"])[:60],
        ]
        if part
    )[:120]


def build_judge_prompt(turn: dict[str, Any], answer_a: str, answer_b: str) -> str:
    student = next(item for item in STUDENTS if item["id"] == turn["targetStudentId"])
    seed = SEED_MEMORIES.get(student["type"], {})
    return (
        f"学生画像：姓名={student['name']}，类型={student['type']}，水平={student['level']}，"
        f"性格={student['personality']}，知识基础={student['knowledgeFoundation']}，易错点={student['misconception']}\n"
        f"往期课堂表现记录：{seed.get('text', '无')}\n"
        f"教师提问：「{turn['teacherText']}」\n\n"
        f"回答 A：{answer_a}\n回答 B：{answer_b}\n\n请输出盲评 JSON。"
    )


async def build_runtime(
    llm: OllamaChatClient,
    data_dir: Path,
    *,
    with_memory: bool,
) -> tuple[ClassroomAgentRuntime, MemoryStore | None]:
    if data_dir.exists():
        shutil.rmtree(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        agent_data_dir=data_dir,
        ollama_model=llm.model,
        agent_classroom_llm_timeout_s=90.0,
    )
    memory: MemoryStore | None = None
    if with_memory:
        memory = await MemoryStore.create(data_dir / "memory.db", min_confidence=0.55)
        for student_type, seed in SEED_MEMORIES.items():
            await memory.remember(
                ("student_type", student_type),
                text=seed["text"],
                kind="performance",
                confidence=seed["confidence"],
                source="classroom",
                metadata={"seeded": True, "topic": "分数的初步认识"},
            )
    connection = await aiosqlite.connect(str(data_dir / "runtime.db"))
    checkpointer = AsyncSqliteSaver(connection)
    runtime = ClassroomAgentRuntime(
        settings=settings,
        llm=llm,
        search=None,
        checkpointer=checkpointer,
        connection=connection,
        memory=memory,
    )
    return runtime, memory


async def run_condition(
    llm: OllamaChatClient, *, with_memory: bool, repeat: int
) -> list[dict[str, Any]]:
    label = "on" if with_memory else "off"
    runtime, memory = await build_runtime(
        llm, DATA_ROOT / f"r{repeat}" / label, with_memory=with_memory
    )
    session_id = f"mem-{label}-r{repeat}-{uuid.uuid4().hex[:8]}"
    state = build_state_summary()
    await runtime.start_session(
        ClassroomSessionRequest(sessionId=session_id, state=state, control={"mode": "running", "directives": []})
    )
    turns: list[dict[str, Any]] = []
    try:
        for index, turn in enumerate(TURNS):
            injected: dict[str, list[str]] = {}
            if memory is not None:
                for student in STUDENTS:
                    items = await memory.search(
                        ("student_type", student["type"]), query=memory_query(turn), limit=5
                    )
                    notes = [str(item["value"].get("text") or "") for item in items if item["value"].get("text")]
                    if notes:
                        injected[student["type"]] = notes
            started = time.perf_counter()
            result = await runtime.run_turn(
                ClassroomTurnRequest(
                    sessionId=session_id,
                    teacherText=turn["teacherText"],
                    action=turn["action"],
                    state=state,
                    control={"mode": "running", "directives": []},
                    targetStudentId=turn["targetStudentId"],
                )
            )
            duration_ms = round((time.perf_counter() - started) * 1000, 1)
            reactions = result.get("reactions") or []
            reaction = reactions[0] if reactions else {}
            turns.append(
                {
                    "turn": index + 1,
                    "teacherText": turn["teacherText"],
                    "targetStudentId": turn["targetStudentId"],
                    "durationMs": duration_ms,
                    "injectedMemories": injected,
                    "reaction": {
                        "studentName": reaction.get("studentName"),
                        "studentType": reaction.get("studentType"),
                        "content": reaction.get("content"),
                        "answerQuality": reaction.get("answerQuality"),
                        "generationMode": reaction.get("generationMode"),
                        "agentReason": reaction.get("agentReason"),
                    },
                    "trace": [
                        {"node": step.get("node"), "latencyMs": step.get("latencyMs")}
                        for step in (result.get("trace") or [])
                    ],
                    "memoryWrites": result.get("memoryWrites"),
                }
            )
            print(
                f"[memory-ab] r{repeat} {label} turn {index + 1}: {duration_ms}ms "
                f"quality={reaction.get('answerQuality')} content={(reaction.get('content') or '')[:50]}"
            )
    finally:
        await runtime.close()
        if memory is not None:
            await memory.close()
    return turns


async def judge_turn(judge_llm: OllamaChatClient, global_index: int, item: dict[str, Any]) -> dict[str, Any]:
    turn = TURNS[item["turn"] - 1]
    off_content = str((item["off"].get("reaction") or {}).get("content") or "")
    on_content = str((item["on"].get("reaction") or {}).get("content") or "")
    swapped = global_index % 2 == 1
    answer_a, answer_b = (on_content, off_content) if swapped else (off_content, on_content)
    try:
        raw = await judge_llm.chat_json(
            MEMORY_JUDGE_SYSTEM,
            build_judge_prompt(turn, answer_a, answer_b),
            max_tokens=300,
            temperature=0.1,
        )
        winner_raw = str(raw.get("winner") or "").strip()
        on_label, off_label = ("A", "B") if swapped else ("B", "A")
        if winner_raw == "tie":
            winner = "tie"
        elif winner_raw == on_label:
            winner = "memory_on"
        elif winner_raw == off_label:
            winner = "memory_off"
        else:
            winner = "unknown"
        return {"winner": winner, "reason": str(raw.get("reason") or "")[:160], "swapped": swapped}
    except LlmError as exc:
        return {"winner": "error", "reason": str(exc)[:160], "swapped": swapped}


def avg(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 1) if values else None


def summarize(runs: list[dict[str, Any]]) -> dict[str, Any]:
    items = [turn for run in runs for turn in run.get("turns") or []]
    wins = {"memory_on": 0, "memory_off": 0, "tie": 0, "unknown": 0, "error": 0}
    for item in items:
        judge = item.get("judge") or {}
        key = judge.get("winner", "unknown")
        wins[key] = wins.get(key, 0) + 1
    return {
        "samples": len(items),
        "repeats": len(runs),
        "judgeWins": wins,
        "avgDurationMsOn": avg([item["on"]["durationMs"] for item in items]),
        "avgDurationMsOff": avg([item["off"]["durationMs"] for item in items]),
        "avgContentCharsOn": avg([len(str((item["on"]["reaction"] or {}).get("content") or "")) for item in items]),
        "avgContentCharsOff": avg([len(str((item["off"]["reaction"] or {}).get("content") or "")) for item in items]),
        "injectedMemoryTurns": sum(1 for item in items if item["on"].get("injectedMemories")),
        "qualityOn": [item["on"]["reaction"].get("answerQuality") for item in items],
        "qualityOff": [item["off"]["reaction"].get("answerQuality") for item in items],
    }


def build_payload(
    runs: list[dict[str, Any]], settings, *, judge_model: str
) -> dict[str, Any]:
    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "model": settings.ollama_model,
        "judgeModel": judge_model,
        "topic": TOPIC,
        "seedMemories": SEED_MEMORIES,
        "runs": runs,
        "summary": summarize(runs),
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--phase", choices=["all", "generate", "judge"], default="all")
    parser.add_argument("--judge-model", default="qwen2.5:14b")
    parser.add_argument("--out", default=str(OUT_PATH))
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    out_path = Path(args.out)
    settings = get_settings()
    existing: dict[str, Any] = {}
    if args.resume and out_path.exists():
        existing = json.loads(out_path.read_text(encoding="utf-8"))
    runs: list[dict[str, Any]] = list(existing.get("runs", [])) if args.resume else []
    done_repeats = {run.get("repeat") for run in runs}

    if args.phase in ("all", "generate"):
        llm = OllamaChatClient(
            base_url=settings.ollama_root,
            model=settings.ollama_model,
            timeout_s=120.0,
        )
        for repeat in range(1, args.repeats + 1):
            if args.resume and repeat in done_repeats:
                continue
            print(f"[memory-ab] repeat {repeat}: memory=off")
            off_turns = await run_condition(llm, with_memory=False, repeat=repeat)
            print(f"[memory-ab] repeat {repeat}: memory=on")
            on_turns = await run_condition(llm, with_memory=True, repeat=repeat)
            turns = [
                {
                    "turn": on_turn["turn"],
                    "teacherText": on_turn["teacherText"],
                    "targetStudentId": on_turn["targetStudentId"],
                    "on": on_turn,
                    "off": off_turn,
                    "judge": None,
                }
                for on_turn, off_turn in zip(on_turns, off_turns)
            ]
            runs.append({"repeat": repeat, "turns": turns})
            payload = build_payload(runs, settings, judge_model=args.judge_model)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.phase == "generate":
            print(f"[memory-ab] generate done, written to {out_path}")
            return

    if args.phase in ("all", "judge"):
        judge_llm = OllamaChatClient(
            base_url=settings.ollama_root,
            model=args.judge_model,
            timeout_s=180.0,
        )
        global_index = 0
        for run in runs:
            for item in run.get("turns") or []:
                if item.get("judge") is None:
                    item["judge"] = await judge_turn(judge_llm, global_index, item)
                    print(
                        f"[memory-ab] judge r{run.get('repeat')} turn {item['turn']}: "
                        f"{item['judge']['winner']} ({item['judge'].get('reason')})"
                    )
                global_index += 1
                payload = build_payload(runs, settings, judge_model=args.judge_model)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    payload = build_payload(runs, settings, judge_model=args.judge_model)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[memory-ab] summary={json.dumps(payload['summary'], ensure_ascii=False)}")
    print(f"[memory-ab] written to {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
