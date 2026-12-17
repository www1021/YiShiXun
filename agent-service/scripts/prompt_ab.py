"""Prompt 版本 A/B：课堂调度提示词 v0 vs v1（真实本地模型 qwen2.5:7b）。

- v0 = 旧版调度提示词（未点名时「选 1-3 名最符合行为蓝图触发条件的学生，避免总是同一批人」），
  且 prompt 中不包含「最近已发言学生」；
- v1 = 当前版本（未点名时提问/追问选 2-3 人、覆盖不同水平、优先最近未发言；prompt 注入最近已发言学生）。

固定 3 个课题 × 4 轮不点名提问 × 2 次重复，比较客观调度指标（不依赖 LLM 评委）：
平均每轮回应人数、每会话覆盖的学生类型数、连续两轮重复选中次数、姓名前缀污染率、
LLM 生成占比、契约校验通过率、平均耗时。

用法（仓库根目录，需 Ollama qwen2.5:7b）：
    uv run --directory agent-service python scripts/prompt_ab.py
结果写入 docs/experiments/data/prompt-orchestrator-ab.json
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

import app.graphs.classroom_turn as classroom_turn  # noqa: E402
from app.agents import prompts as prompt_module  # noqa: E402
from app.agents.models import ClassroomSessionRequest, ClassroomTurnRequest  # noqa: E402
from app.config import Settings, get_settings  # noqa: E402
from app.graphs.classroom_thread import ClassroomAgentRuntime  # noqa: E402
from app.llm.ollama_chat import OllamaChatClient  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
OUT_PATH = REPO_ROOT / "docs" / "experiments" / "data" / "prompt-orchestrator-ab.json"
DATA_ROOT = Path(__file__).resolve().parents[1] / "data" / "experiments" / "prompt-ab"

OLD_ORCHESTRATOR_SYSTEM = """你是“易师训”虚拟课堂的调度智能体（课堂总导演）。
你根据教师本轮发言、教师行为分析和学生行为蓝图，决定：本轮由哪些学生回应、是否触发课堂事件、给教师哪些观察提示。
决策原则：
1. 如果给出了被点名学生的 id，responderIds 只能包含该学生；否则选 1-3 名最符合行为蓝图触发条件的学生，避免总是同一批人。
2. 训练者调控指令是最高优先级意图，必须落实到选择、事件或提示中。
3. 宁可少触发事件，也不要制造与教师行为无关的事件；当前已有的未处理事件不要重复触发。
4. 只输出一个 JSON 对象，禁止解释和 Markdown。
JSON 结构：{"responderIds":["学生id"],"events":[{"type":"wrong_answer|no_response|off_topic|time_risk|discipline_issue","description":"不少于 8 字的事件描述"}],"observerTips":["给教师的观察提示"],"reason":"一句话说明调度理由"}"""


def build_orchestrator_prompt_v0(payload: dict[str, Any]) -> str:
    """v0 的 prompt 构造：在当前构造结果上移除 v1 才加入的「最近已发言学生」提示行。"""
    text = prompt_module.build_orchestrator_prompt(payload)
    return "\n".join(line for line in text.split("\n") if not line.startswith("最近已发言学生："))


def apply_prompt_version(version: str) -> None:
    if version == "v0":
        classroom_turn.ORCHESTRATOR_SYSTEM = OLD_ORCHESTRATOR_SYSTEM
        classroom_turn.build_orchestrator_prompt = build_orchestrator_prompt_v0
    elif version == "v1":
        classroom_turn.ORCHESTRATOR_SYSTEM = prompt_module.ORCHESTRATOR_SYSTEM
        classroom_turn.build_orchestrator_prompt = prompt_module.build_orchestrator_prompt
    else:
        raise ValueError(f"unknown prompt version: {version}")


STUDENTS: list[dict[str, Any]] = [
    {
        "id": "s1",
        "name": "林一诺",
        "type": "top_student",
        "level": "high",
        "currentStatus": "focused",
        "participationWillingness": 92,
        "personality": "思维敏捷，喜欢把问题追问到底",
        "knowledgeFoundation": "基础扎实，能举一反三",
        "misconception": "容易提前给结论",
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
        "personality": "认真但基础薄弱",
        "knowledgeFoundation": "前置知识不稳，依赖具体例子",
        "misconception": "容易混淆概念",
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
        "personality": "内向谨慎，不确定时保持沉默",
        "knowledgeFoundation": "基础尚可，但缺少表达自信",
        "misconception": "不确定时保持沉默",
        "behaviorBlueprint": {
            "goal": "避免答错",
            "triggers": ["被点名", "问题足够具体"],
            "responseStyle": "简短小声",
            "interruptPolicy": "when_called",
        },
    },
    {
        "id": "s4",
        "name": "王子涵",
        "type": "naughty_student",
        "level": "middle",
        "currentStatus": "distracted",
        "participationWillingness": 55,
        "personality": "活泼好动，容易插嘴跑题",
        "knowledgeFoundation": "基础一般，对感兴趣的话题反应快",
        "misconception": "容易把话题带偏",
        "behaviorBlueprint": {
            "goal": "吸引注意",
            "triggers": ["课堂气氛活跃", "教师提问开放"],
            "responseStyle": "俏皮、跳脱",
            "interruptPolicy": "often",
        },
    },
    {
        "id": "s5",
        "name": "赵明轩",
        "type": "misunderstanding_student",
        "level": "middle",
        "currentStatus": "focused",
        "participationWillingness": 60,
        "personality": "认真但理解有偏差",
        "knowledgeFoundation": "有前概念干扰",
        "misconception": "容易按直觉误解概念",
        "behaviorBlueprint": {
            "goal": "表达自己的理解",
            "triggers": ["教师提问", "概念辨析"],
            "responseStyle": "自信但理由不完整",
            "interruptPolicy": "when_question_matches",
        },
    },
]

SCENARIOS: list[dict[str, Any]] = [
    {
        "id": "fraction",
        "config": {
            "subject": "数学",
            "grade": "小学三年级",
            "topic": "分数的初步认识",
            "difficulty": "普通",
        },
        "utterances": [
            "同学们，把一个蛋糕平均分成4份，每份是这个蛋糕的几分之几？",
            "谁能说说分数表示什么？把一个整体平均分成几份，取其中几份，可以用分数怎么表示？",
            "如果把一个圆平均分成8份，取其中3份，用分数怎么表示？为什么？",
            "小明吃了一个平均分成4份的蛋糕中的2份，他吃了这个蛋糕的几分之几？",
        ],
    },
    {
        "id": "spring",
        "config": {
            "subject": "语文",
            "grade": "初中七年级",
            "topic": "朱自清《春》",
            "difficulty": "普通",
        },
        "utterances": [
            "同学们，朱自清在《春》里描绘了哪几幅春天的画面？",
            "“小草偷偷地从土里钻出来”这句话用了什么修辞手法？好在哪里？",
            "作者为什么把春天比作“刚落地的娃娃”“小姑娘”“健壮的青年”？",
            "请模仿“春天像……”的句式，自己说一句比喻。",
        ],
    },
    {
        "id": "sound",
        "config": {
            "subject": "科学",
            "grade": "小学四年级",
            "topic": "声音的传播",
            "difficulty": "普通",
        },
        "utterances": [
            "同学们，声音是怎样产生的？谁能用刚才的实验现象说一说？",
            "声音能在哪些物质中传播？真空能不能传声？",
            "为什么宇航员在太空里不能直接面对面说话，需要靠无线电？",
            "如果把闹钟放在玻璃罩里不断抽气，声音会有什么变化？为什么？",
        ],
    },
]


def build_state_summary(scenario: dict[str, Any], timeline: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "subject": scenario["config"]["subject"],
        "grade": scenario["config"]["grade"],
        "topic": scenario["config"]["topic"],
        "currentStage": "新授",
        "difficulty": scenario["config"]["difficulty"],
        "knowledgeBaseIds": [],
        "recentTimeline": timeline,
        "openEvents": [],
        "students": STUDENTS,
    }


def build_action(scenario: dict[str, Any], index: int) -> dict[str, Any]:
    topic = scenario["config"]["topic"]
    return {
        "actionType": "question" if index == 0 else "follow_up",
        "questionKind": "concept" if index % 2 == 0 else "reasoning",
        "specificity": "明确",
        "contentFocus": topic,
        "topicKeywords": [scenario["config"]["subject"], topic],
    }


def has_name_prefix(content: str, student_name: str) -> bool:
    text = content.strip()
    if not text.startswith(student_name):
        return False
    return text[len(student_name) : len(student_name) + 1] in (":", "：")


async def run_session(
    llm: OllamaChatClient, scenario: dict[str, Any], version: str, repeat: int
) -> dict[str, Any]:
    data_dir = DATA_ROOT / f"{version}-r{repeat}-{scenario['id']}-{uuid.uuid4().hex[:6]}"
    if data_dir.exists():
        shutil.rmtree(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        agent_data_dir=data_dir,
        ollama_model=llm.model,
        agent_classroom_llm_timeout_s=90.0,
    )
    connection = await aiosqlite.connect(str(data_dir / "runtime.db"))
    checkpointer = AsyncSqliteSaver(connection)
    runtime = ClassroomAgentRuntime(
        settings=settings,
        llm=llm,
        search=None,
        checkpointer=checkpointer,
        connection=connection,
        memory=None,
    )
    session_id = f"prompt-{version}-{scenario['id']}-r{repeat}-{uuid.uuid4().hex[:6]}"
    timeline: list[dict[str, Any]] = []
    turns: list[dict[str, Any]] = []
    await runtime.start_session(
        ClassroomSessionRequest(
            sessionId=session_id,
            state=build_state_summary(scenario, timeline),
            control={"mode": "running", "directives": []},
        )
    )
    try:
        for index, teacher_text in enumerate(scenario["utterances"]):
            state = build_state_summary(scenario, list(timeline))
            started = time.perf_counter()
            result = await runtime.run_turn(
                ClassroomTurnRequest(
                    sessionId=session_id,
                    teacherText=teacher_text,
                    action=build_action(scenario, index),
                    state=state,
                    control={"mode": "running", "directives": []},
                    targetStudentId=None,
                )
            )
            duration_ms = round((time.perf_counter() - started) * 1000, 1)
            reactions = result.get("reactions") or []
            plan = result.get("plan") or {}
            turns.append(
                {
                    "turn": index + 1,
                    "teacherText": teacher_text,
                    "durationMs": duration_ms,
                    "responderIds": plan.get("responderIds") or [],
                    "responderCount": len(reactions),
                    "responders": [
                        {
                            "studentName": item.get("studentName"),
                            "studentType": item.get("studentType"),
                            "answerQuality": item.get("answerQuality"),
                            "generationMode": item.get("generationMode"),
                            "validationPassed": item.get("validationPassed"),
                            "namePrefixPolluted": has_name_prefix(
                                str(item.get("content") or ""), str(item.get("studentName") or "")
                            ),
                            "content": str(item.get("content") or "")[:160],
                        }
                        for item in reactions
                    ],
                }
            )
            timeline.append({"role": "teacher", "speaker": "教师", "content": teacher_text})
            for item in reactions:
                timeline.append(
                    {
                        "role": "student",
                        "speaker": item.get("studentName"),
                        "content": str(item.get("content") or "")[:80],
                    }
                )
            print(
                f"[prompt-ab] {version} {scenario['id']} r{repeat} turn {index + 1}: "
                f"{duration_ms}ms responders={len(reactions)} "
                f"{[(r['studentType'], r['answerQuality']) for r in turns[-1]['responders']]}"
            )
    finally:
        await runtime.close()
    return {
        "scenarioId": scenario["id"],
        "version": version,
        "repeat": repeat,
        "sessionId": session_id,
        "turns": turns,
    }


def summarize_version(runs: list[dict[str, Any]]) -> dict[str, Any]:
    turns = [turn for run in runs for turn in run["turns"]]
    reactions = [item for turn in turns for item in turn["responders"]]
    counts = [turn["responderCount"] for turn in turns]
    durations = [turn["durationMs"] for turn in turns]

    unique_types_per_session: list[int] = []
    repeat_select_counts: list[int] = []
    consecutive_repeat_turns = 0
    for run in runs:
        selected_types: set[str] = set()
        selected_ids: list[list[str]] = []
        for turn in run["turns"]:
            ids = [str(item) for item in turn["responderIds"]]
            selected_ids.append(ids)
            for item in turn["responders"]:
                selected_types.add(str(item["studentType"]))
        unique_types_per_session.append(len(selected_types))
        flat_ids = [sid for ids in selected_ids for sid in ids]
        repeat_select_counts.append(len(flat_ids) - len(set(flat_ids)))
        for prev, curr in zip(selected_ids, selected_ids[1:]):
            if set(prev) & set(curr):
                consecutive_repeat_turns += 1

    def rate(numerator: int, denominator: int) -> float | None:
        return round(numerator / denominator, 3) if denominator else None

    quality: dict[str, int] = {}
    for item in reactions:
        key = str(item["answerQuality"])
        quality[key] = quality.get(key, 0) + 1
    checked = [item for item in reactions if item.get("validationPassed") is not None]
    return {
        "sessions": len(runs),
        "turns": len(turns),
        "reactionCount": len(reactions),
        "avgRespondersPerTurn": round(sum(counts) / max(1, len(counts)), 2),
        "responderCountDistribution": {
            str(k): counts.count(k) for k in sorted(set(counts))
        },
        "avgUniqueStudentTypesPerSession": round(
            sum(unique_types_per_session) / max(1, len(unique_types_per_session)), 2
        ),
        "allStudentTypesCovered": sorted(
            {str(item["studentType"]) for item in reactions}
        ),
        "consecutiveRepeatTurns": consecutive_repeat_turns,
        "consecutiveRepeatTurnRate": rate(consecutive_repeat_turns, max(0, len(turns) - len(runs))),
        "repeatSelectionCount": sum(repeat_select_counts),
        "llmReactionRate": rate(
            sum(1 for item in reactions if item.get("generationMode") == "llm"), len(reactions)
        ),
        "validationPassedRate": rate(
            sum(1 for item in checked if item.get("validationPassed")), len(checked)
        ),
        "namePrefixPollutedCount": sum(1 for item in reactions if item.get("namePrefixPolluted")),
        "avgTurnDurationMs": round(sum(durations) / max(1, len(durations)), 1),
        "qualityDistribution": quality,
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--out", default=str(OUT_PATH))
    args = parser.parse_args()

    settings = get_settings()
    llm = OllamaChatClient(
        base_url=settings.ollama_root,
        model=settings.ollama_model,
        timeout_s=120.0,
    )

    runs: list[dict[str, Any]] = []
    for version in ("v0", "v1"):
        apply_prompt_version(version)
        for scenario in SCENARIOS:
            for repeat in range(1, args.repeats + 1):
                runs.append(await run_session(llm, scenario, version, repeat))

    by_version = {
        version: summarize_version([run for run in runs if run["version"] == version])
        for version in ("v0", "v1")
    }
    payload = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "model": settings.ollama_model,
        "repeats": args.repeats,
        "scenarios": [scenario["id"] for scenario in SCENARIOS],
        "versions": {
            "v0": {
                "systemPrompt": OLD_ORCHESTRATOR_SYSTEM,
                "notes": "未点名时选 1-3 名符合行为蓝图的学生；prompt 无「最近已发言学生」",
            },
            "v1": {
                "systemPrompt": prompt_module.ORCHESTRATOR_SYSTEM,
                "notes": "未点名时提问/追问选 2-3 人、覆盖不同水平、优先最近未发言；prompt 注入最近已发言学生",
            },
        },
        "runs": runs,
        "summary": by_version,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[prompt-ab] summary={json.dumps(by_version, ensure_ascii=False)}")
    print(f"[prompt-ab] written to {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
