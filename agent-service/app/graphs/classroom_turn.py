"""LangGraph turn subgraph: retrieve -> orchestrate -> parallel student actors -> observer."""

from __future__ import annotations

import operator
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from ..llm.ollama_chat import ChatJsonClient, LlmError
from ..observability import resolve_prompt
from ..agents.prompts import (
    ACTION_LABELS,
    ANSWER_QUALITIES,
    EVENT_TYPES,
    ORCHESTRATOR_SYSTEM,
    STUDENT_ACTOR_SYSTEM,
    build_orchestrator_prompt,
    build_student_prompt,
    default_quality_for,
)

RagSearchFn = Callable[[str, list[str], int], Awaitable[list[dict[str, Any]]]]
ExternalSearchFn = Callable[[str, int], Awaitable[list[dict[str, Any]]]]


class TurnState(TypedDict, total=False):
    sessionId: str
    turnId: str
    teacherText: str
    action: dict[str, Any]
    stateSummary: dict[str, Any]
    control: dict[str, Any]
    targetStudentId: str | None
    sessionSummary: str
    studentMemories: dict[str, list[str]]
    userMemories: list[str]
    userProfile: str
    knowledge: list[dict[str, Any]]
    plan: dict[str, Any]
    reactions: Annotated[list[dict[str, Any]], operator.add]
    observerTips: list[str]
    trace: Annotated[list[dict[str, Any]], operator.add]


def event_type_for(action: dict[str, Any], quality: str, target_only: bool) -> str:
    if quality == "correct":
        return "called_correct_answer" if target_only else "active_answer"
    if quality == "misconception":
        return "wrong_answer"
    if quality == "silent":
        return "no_response"
    if quality == "off_topic":
        return "off_topic"
    if quality == "partial":
        return "partial_answer"
    return f"student_{action.get('actionType') or 'question'}"


def sanitize_plan(
    raw: dict[str, Any], *, students: list[dict[str, Any]], target_student_id: str | None
) -> dict[str, Any]:
    known_ids = {str(student.get("id")) for student in students if student.get("id")}
    responders: list[str] = []
    for item in raw.get("responderIds") or []:
        if isinstance(item, str) and item in known_ids and item not in responders:
            responders.append(item)
    if target_student_id:
        responders = [target_student_id] if target_student_id in known_ids else []
    responders = responders[:3]

    events: list[dict[str, str]] = []
    for item in raw.get("events") or []:
        if not isinstance(item, dict):
            continue
        event_type = item.get("type")
        description = str(item.get("description") or "").strip()
        if (
            event_type in EVENT_TYPES
            and len(description) >= 6
            and not any(event["type"] == event_type for event in events)
        ):
            events.append({"type": str(event_type), "description": description[:120]})
        if len(events) >= 1:
            break

    tips: list[str] = []
    for item in raw.get("observerTips") or []:
        text = str(item).strip()
        if len(text) >= 4:
            tips.append(text[:120])
        if len(tips) >= 2:
            break

    reason = str(raw.get("reason") or "").strip()[:200] or "模型未给出调度理由"
    return {"responderIds": responders, "events": events, "observerTips": tips, "reason": reason}


def fallback_plan(
    *, students: list[dict[str, Any]], target_student_id: str | None, action: dict[str, Any]
) -> dict[str, Any]:
    known = [student for student in students if student.get("id")]
    if target_student_id:
        responders = [
            str(student["id"]) for student in known if str(student["id"]) == target_student_id
        ]
    else:
        ranked = sorted(
            known,
            key=lambda student: (
                -float(student.get("participationWillingness") or 0.5),
                1 if student.get("currentStatus") == "distracted" else 0,
            ),
        )
        count = (
            2
            if action.get("actionType") in ("question", "follow_up", "instruction")
            and len(ranked) >= 3
            else 1
        )
        responders = [str(student["id"]) for student in ranked[:count]]
    return {
        "responderIds": responders,
        "events": [],
        "observerTips": [],
        "reason": "模型不可用，按发言意愿规则回退调度",
    }


def fallback_quality_for(student: dict[str, Any]) -> str:
    return default_quality_for(student)


def _fallback_content(
    student: dict[str, Any], action: dict[str, Any], quality: str, topic: str
) -> str:
    keywords = [str(item) for item in (action.get("topicKeywords") or []) if item]
    focus = str(action.get("contentFocus") or "").strip() or (keywords[0] if keywords else "")
    keyword = keywords[0] if keywords else (topic or "这个知识点")
    if not focus:
        focus = keyword
    if quality == "correct":
        return f"我觉得{keyword}可以从“{focus}”来理解，关键是把条件和要回答的问题对应起来。"
    if quality == "misconception":
        return f"我原来以为{keyword}照着例题套一下就行，现在想想好像不只是这样。"
    if quality == "off_topic":
        return "老师，我刚才有点走神，没太听清问题，能再说一遍吗？"
    if quality == "silent":
        return "……（低头看课本，没有回答）"
    if quality == "acknowledgement":
        return "好的老师，我明白了。"
    return f"我大概听到了，{keyword}是不是和“{focus}”有关系？不过我还没想完整。"


def make_reaction(
    *,
    student: dict[str, Any],
    action: dict[str, Any],
    content: str,
    quality: str,
    reason: str,
    target_only: bool,
    generation_mode: str,
    validation_passed: bool,
    validation_issues: list[str],
) -> dict[str, Any]:
    triggered_by = (
        "被点名后的回应"
        if target_only
        else f"教师{ACTION_LABELS.get(str(action.get('actionType')), '发言')}"
    )
    return {
        "studentId": str(student.get("id")),
        "studentName": str(student.get("name") or ""),
        "studentType": student.get("type") or "silent_student",
        "content": content,
        "eventType": event_type_for(action, quality, target_only),
        "answerQuality": quality,
        "questionKind": action.get("questionKind") or "concept",
        "topicKeywords": [str(item) for item in (action.get("topicKeywords") or [])][:6],
        "agentReason": reason,
        "triggeredBy": triggered_by,
        "generationMode": generation_mode,
        "validationPassed": validation_passed,
        "validationIssues": validation_issues,
    }


def fallback_student_answer(
    *, student: dict[str, Any], action: dict[str, Any], topic: str, target_only: bool
) -> dict[str, Any]:
    quality = default_quality_for(student)
    content = _fallback_content(student, action, quality, topic)
    reaction = make_reaction(
        student=student,
        action=action,
        content=content,
        quality=quality,
        reason="模型不可用，按学生画像与行为蓝图回退生成",
        target_only=target_only,
        generation_mode="fallback",
        validation_passed=False,
        validation_issues=["模型不可用，已回退规则答案。"],
    )
    return reaction


def sanitize_student_answer(
    raw: dict[str, Any],
    *,
    student: dict[str, Any],
    action: dict[str, Any],
    topic: str,
    target_only: bool,
) -> tuple[dict[str, Any], list[str]]:
    issues: list[str] = []
    content = raw.get("content")
    content = content.strip() if isinstance(content, str) else ""
    # 模型偶尔会带“学生姓名：”前缀，时间线里已有说话人，去掉更自然
    student_name = str(student.get("name") or "").strip()
    if student_name and content.startswith(student_name):
        stripped = content[len(student_name):].lstrip()
        if stripped[:1] in (":", "："):
            content = stripped[1:].lstrip()
    if len(content) < 4:
        issues.append("回答内容为空或过短")
    if len(content) > 220:
        content = content[:220]
    lowered = content.lower()
    if any(
        marker.lower() in lowered
        for marker in ("作为ai", "作为一个ai", "人工智能助手", "语言模型", "我是ai")
    ):
        issues.append("出现出戏的 AI 自我指称")
    quality = raw.get("answerQuality") if raw.get("answerQuality") in ANSWER_QUALITIES else None
    if quality is None:
        quality = default_quality_for(student)
    reason = raw.get("reason")
    reason_text = (
        reason.strip()[:160] if isinstance(reason, str) and reason.strip() else "按行为蓝图回应"
    )
    reaction = make_reaction(
        student=student,
        action=action,
        content=content,
        quality=str(quality),
        reason=reason_text,
        target_only=target_only,
        generation_mode="llm",
        validation_passed=not issues,
        validation_issues=issues,
    )
    return reaction, issues


def _rule_observer_tips(reactions: list[dict[str, Any]]) -> list[str]:
    tips: list[str] = []
    flagged = next(
        (
            reaction
            for reaction in reactions
            if reaction.get("answerQuality") in ("misconception", "off_topic")
        ),
        None,
    )
    if flagged:
        tips.append(
            f"可以追问{flagged.get('studentName') or '该学生'}“你为什么这样想”，让误区外显后再澄清。"
        )
    if reactions and all(reaction.get("answerQuality") == "silent" for reaction in reactions):
        tips.append("本轮无人回应，建议把问题拆小，或先安排同桌讨论再点名。")
    return tips[:2]


def build_turn_graph(
    *,
    llm: ChatJsonClient,
    search: RagSearchFn | None = None,
    external_search: ExternalSearchFn | None = None,
):
    async def retrieve(state: TurnState) -> dict[str, Any]:
        started = time.perf_counter()
        summary = state.get("stateSummary") or {}
        action = state.get("action") or {}
        base_ids = [str(item) for item in (summary.get("knowledgeBaseIds") or []) if item]
        parts = [
            str(state.get("teacherText") or "").strip(),
            str(action.get("contentFocus") or "").strip(),
            " ".join(str(item) for item in (action.get("topicKeywords") or [])),
        ]
        query = " ".join(part for part in parts if part)[:200]
        hits: list[dict[str, Any]] = []
        external_hits: list[dict[str, Any]] = []
        warnings: list[str] = []
        if search is not None and base_ids and query:
            try:
                found = await search(query, base_ids, 3)
                hits = [
                    {
                        "documentName": str(item.get("documentName") or ""),
                        "headingPath": str(item.get("headingPath") or ""),
                        "snippet": str(item.get("snippet") or "")[:200],
                        "score": item.get("score"),
                    }
                    for item in found[:3]
                ]
            except Exception as exc:  # noqa: BLE001 - retrieval is best effort
                warnings.append(f"retrieval failed: {exc}")
        # 外部 MCP 教研资料：不依赖是否选择知识库，按本轮教学内容按需读取（失败不阻塞）。
        if external_search is not None and query:
            try:
                found_external = await external_search(query, 2)
                external_hits = [
                    {
                        "documentName": str(item.get("documentName") or ""),
                        "headingPath": str(item.get("headingPath") or ""),
                        "snippet": str(item.get("snippet") or "")[:200],
                        "score": item.get("score"),
                        "source": "mcp",
                        "server": item.get("server") or "filesystem",
                    }
                    for item in found_external[:2]
                ]
            except Exception as exc:  # noqa: BLE001 - external MCP is best effort
                warnings.append(f"external failed: {exc}")
        knowledge = [*hits, *external_hits]
        latency = round((time.perf_counter() - started) * 1000, 1)
        detail = (
            f"hits={len(knowledge)} external={len(external_hits)}"
            + (f" warnings={'; '.join(warnings)}" if warnings else "")
        )
        return {
            "knowledge": knowledge,
            "trace": [
                {"node": "retrieve", "ok": not warnings, "latencyMs": latency, "detail": detail}
            ],
        }

    async def orchestrate(state: TurnState) -> dict[str, Any]:
        started = time.perf_counter()
        summary = state.get("stateSummary") or {}
        students = [
            student
            for student in (summary.get("students") or [])
            if isinstance(student, dict) and student.get("id")
        ]
        target_student_id = state.get("targetStudentId")
        error: str | None = None
        try:
            raw = await llm.chat_json(
                resolve_prompt("orchestrator", ORCHESTRATOR_SYSTEM),
                build_orchestrator_prompt(dict(state)),
                max_tokens=500,
                temperature=0.2,
            )
            plan = sanitize_plan(raw, students=students, target_student_id=target_student_id)
            stopped_by = "completed"
        except LlmError as exc:
            plan = fallback_plan(
                students=students,
                target_student_id=target_student_id,
                action=state.get("action") or {},
            )
            stopped_by = "llm_unavailable"
            error = str(exc)
        latency = round((time.perf_counter() - started) * 1000, 1)
        plan.update(
            {
                "provider": getattr(llm, "provider", "unknown"),
                "model": getattr(llm, "model", ""),
                "stoppedBy": stopped_by,
                "toolCallCount": 0,
            }
        )
        detail = (
            f"responders={len(plan['responderIds'])} events={len(plan['events'])} "
            f"tips={len(plan['observerTips'])} stoppedBy={stopped_by}"
        )
        if error:
            detail += f" error={error[:80]}"
        return {
            "plan": plan,
            "trace": [
                {
                    "node": "orchestrate",
                    "ok": stopped_by == "completed",
                    "latencyMs": latency,
                    "detail": detail,
                }
            ],
        }

    async def student_actor(payload: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        student = payload.get("student") or {}
        action = payload.get("action") or {}
        summary = payload.get("stateSummary") or {}
        topic = str(summary.get("topic") or "")
        target_only = payload.get("targetStudentId") == student.get("id")
        try:
            raw = await llm.chat_json(
                resolve_prompt("student_actor", STUDENT_ACTOR_SYSTEM),
                build_student_prompt(payload),
                max_tokens=260,
                temperature=0.6,
            )
            reaction, issues = sanitize_student_answer(
                raw, student=student, action=action, topic=topic, target_only=target_only
            )
            if issues:
                fallback = fallback_student_answer(
                    student=student, action=action, topic=topic, target_only=target_only
                )
                fallback["validationIssues"] = issues
                reaction = fallback
            ok = not issues
            mode = "llm" if ok else "fallback"
        except LlmError as exc:
            reaction = fallback_student_answer(
                student=student,
                action=action,
                topic=topic,
                target_only=target_only,
            )
            reaction["validationIssues"] = [f"模型不可用：{str(exc)[:80]}"]
            ok = False
            mode = "fallback"
        latency = round((time.perf_counter() - started) * 1000, 1)
        return {
            "reactions": [reaction],
            "trace": [
                {
                    "node": "student_actor",
                    "ok": ok,
                    "latencyMs": latency,
                    "detail": f"{student.get('id')} mode={mode}",
                }
            ],
        }

    async def observer(state: TurnState) -> dict[str, Any]:
        plan = state.get("plan") or {}
        reactions = state.get("reactions") or []
        tips = [str(tip).strip() for tip in (plan.get("observerTips") or []) if str(tip).strip()]
        if not tips:
            tips = _rule_observer_tips(reactions)
        return {
            "observerTips": tips[:2],
            "trace": [
                {
                    "node": "observer",
                    "ok": True,
                    "latencyMs": 0.0,
                    "detail": f"tips={len(tips[:2])}",
                }
            ],
        }

    def route_responders(state: TurnState):
        plan = state.get("plan") or {}
        summary = state.get("stateSummary") or {}
        students = {
            str(student.get("id")): student
            for student in (summary.get("students") or [])
            if isinstance(student, dict) and student.get("id")
        }
        memory_by_type = state.get("studentMemories") or {}
        sends: list[Send] = []
        for student_id in plan.get("responderIds") or []:
            student = students.get(str(student_id))
            if student is None:
                continue
            sends.append(
                Send(
                    "student_actor",
                    {
                        "sessionId": state.get("sessionId"),
                        "teacherText": state.get("teacherText") or "",
                        "action": state.get("action") or {},
                        "stateSummary": summary,
                        "control": state.get("control") or {},
                        "targetStudentId": state.get("targetStudentId"),
                        "knowledge": state.get("knowledge") or [],
                        "studentMemories": memory_by_type.get(str(student.get("type")), []),
                        "student": student,
                    },
                )
            )
        if sends:
            return sends
        return "observer"

    builder = StateGraph(TurnState)
    builder.add_node("retrieve", retrieve)
    builder.add_node("orchestrate", orchestrate)
    builder.add_node("student_actor", student_actor)
    builder.add_node("observer", observer)
    builder.add_edge(START, "retrieve")
    builder.add_edge("retrieve", "orchestrate")
    builder.add_conditional_edges("orchestrate", route_responders, ["student_actor", "observer"])
    builder.add_edge("student_actor", "observer")
    builder.add_edge("observer", END)
    return builder.compile()
