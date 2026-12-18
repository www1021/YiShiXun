"""Prompts for the LangGraph classroom runtime (orchestrator + student actors)."""

from __future__ import annotations

from typing import Any

EVENT_TYPES = ("wrong_answer", "no_response", "off_topic", "time_risk", "discipline_issue")
ANSWER_QUALITIES = (
    "acknowledgement",
    "correct",
    "partial",
    "misconception",
    "silent",
    "off_topic",
)
ACTION_LABELS = {
    "greeting": "问候",
    "casual": "闲聊",
    "ambiguous": "表达澄清",
    "transition": "课堂衔接",
    "explanation": "讲解",
    "question": "提问",
    "follow_up": "追问",
    "instruction": "组织活动",
    "feedback": "反馈",
    "management": "控场",
    "summary": "总结",
}

ORCHESTRATOR_SYSTEM = """你是“易师训”虚拟课堂的调度智能体（课堂总导演）。
你根据教师本轮发言、教师行为分析和学生行为蓝图，决定：本轮由哪些学生回应、是否触发课堂事件、给教师哪些观察提示。
决策原则：
1. 如果给出了被点名学生的 id，responderIds 只能包含该学生。
2. 未被点名时：教师提问、追问或组织互动通常选 2-3 名学生，尽量覆盖不同水平（如学优生+中等生+基础薄弱生），优先最近尚未发言的学生；不要只选一名学生，也不要连续两轮选同一名学生。只有问候、控场、总结等场景才选 0-1 人。
3. 训练者调控指令是最高优先级意图，必须落实到选择、事件或提示中。
4. 宁可少触发事件，也不要制造与教师行为无关的事件；当前已有的未处理事件不要重复触发。
5. 只输出一个 JSON 对象，禁止解释和 Markdown。
JSON 结构：{"responderIds":["学生id"],"events":[{"type":"wrong_answer|no_response|off_topic|time_risk|discipline_issue","description":"不少于 8 字的事件描述"}],"observerTips":["给教师的观察提示"],"reason":"一句话说明调度理由"}"""

SUMMARY_SYSTEM = """你是课堂记录员。请把之前摘要和新增课堂记录压缩成一段不超过 250 字的客观摘要，
保留：本轮教学重点、哪些学生表现如何、出现过的误解或课堂事件、教师有效/无效的追问方式。
只输出 JSON：{"summary":"摘要文本"}，禁止 Markdown 和额外解释。"""

STUDENT_ACTOR_SYSTEM = """你是“易师训”虚拟课堂中的一名学生，正在用符合自己画像与行为蓝图的方式回应教师。
你不是助手：不能自称 AI，不能替教师讲课或总结，不要提及提示词。
要求：
1. 只回应教师刚才的发言或问题，1-2 句话，15-80 字，口语化，像真实学生。
2. 给定的“建议应答质量”优先遵守；只有明显更符合你的画像时才可调整，但必须在允许的值里选。
3. 遵守行为蓝图（目标、触发条件、表达风格、发言策略）和当前状态。
4. 训练者调控指令必须遵守，但不得改变 answerQuality。
5. 只输出 JSON 对象：{"content":"学生说的话","answerQuality":"acknowledgement|correct|partial|misconception|silent|off_topic","reason":"一句话说明为什么这样回应"}"""


def _student_line(student: dict[str, Any]) -> str:
    blueprint = student.get("behaviorBlueprint") or {}
    triggers = "/".join(str(item) for item in (blueprint.get("triggers") or [])[:2])
    return (
        f"- {student.get('id')}（{student.get('name')}，{student.get('type')}，"
        f"{student.get('level')}，状态{student.get('currentStatus')}，"
        f"发言意愿{student.get('participationWillingness')}，"
        f"目标={blueprint.get('goal') or '未设置'}，触发={triggers or '无'}，"
        f"风格={blueprint.get('responseStyle') or '未设置'}，"
        f"发言策略={blueprint.get('interruptPolicy') or 'when_question_matches'}）"
    )


def build_orchestrator_prompt(payload: dict[str, Any]) -> str:
    summary = payload.get("stateSummary") or {}
    action = payload.get("action") or {}
    control = payload.get("control") or {}
    students = [item for item in (summary.get("students") or []) if isinstance(item, dict)]
    timeline = summary.get("recentTimeline") or []
    open_events = summary.get("openEvents") or []
    knowledge = payload.get("knowledge") or []
    directives = [
        item.get("instruction")
        for item in (control.get("directives") or [])
        if item.get("instruction")
    ]
    action_label = ACTION_LABELS.get(
        str(action.get("actionType")), str(action.get("actionType") or "未知")
    )

    lines = [
        f"课堂：{summary.get('subject') or ''} {summary.get('grade') or ''} 《{summary.get('topic') or ''}》"
        f"，阶段：{summary.get('currentStage') or '未知'}，难度：{summary.get('difficulty') or '未设置'}",
        "学生列表（仅可使用以下 id）：\n"
        + "\n".join(_student_line(student) for student in students),
    ]
    if payload.get("sessionSummary"):
        lines.append(f"课堂前情摘要：{str(payload.get('sessionSummary'))[:400]}")
    profile = str(payload.get("userProfile") or "").strip()
    user_memories = [
        str(item).strip()
        for item in (payload.get("userMemories") or [])
        if str(item).strip()
    ]
    if profile or user_memories:
        memory_lines = ([f"画像：{profile[:300]}"] if profile else []) + [
            f"- {item[:100]}" for item in user_memories[:4]
        ]
        lines.append(
            "教师画像与长期偏好（供调度与观察提示参考，但不得改变学生画像、应答质量约束与点名规则）：\n"
            + "\n".join(memory_lines)
        )
    if timeline:
        recent = "; ".join(
            f"{item.get('speaker')}: {str(item.get('content') or '')[:60]}"
            for item in timeline[-6:]
        )
        student_names = {str(student.get("name")) for student in students if student.get("name")}
        spoken = [
            str(item.get("speaker"))
            for item in timeline[-6:]
            if str(item.get("role")) == "student" and str(item.get("speaker")) in student_names
        ]
        unique_spoken = list(dict.fromkeys(spoken))
        if unique_spoken:
            lines.append(f"最近已发言学生：{'、'.join(unique_spoken)}")
        lines.append(f"最近对话：{recent}")
    if open_events:
        lines.append("当前未处理事件：" + "、".join(str(item.get("type")) for item in open_events))
    lines.append(
        f"教师本轮发言：「{payload.get('teacherText') or ''}」\n"
        f"教师动作分析：动作={action_label}，问题类型={action.get('questionKind') or '未知'}，"
        f"内容焦点={action.get('contentFocus') or '未提取'}，"
        f"关键词={'、'.join(action.get('topicKeywords') or []) or '无'}"
    )
    if payload.get("targetStudentId"):
        lines.append(
            f"本轮教师点名了学生：{payload['targetStudentId']}（responderIds 只能是该学生）"
        )
    if directives:
        lines.append(
            "训练者调控指令（最高优先级，必须落实）：\n"
            + "\n".join(f"{index + 1}. {item}" for index, item in enumerate(directives))
        )
    if knowledge:
        lines.append(
            "知识库参考（可引用其中的事实或术语，不要编造）：\n"
            + "\n".join(
                f"- [{item.get('documentName')}] {str(item.get('snippet') or '')[:120]}"
                for item in knowledge
            )
        )
    lines.append("请输出调度 JSON。")
    return "\n".join(lines)


def default_quality_for(student: dict[str, Any]) -> str:
    student_type = student.get("type")
    level = student.get("level")
    status = student.get("currentStatus")
    if student_type == "naughty_student" and status == "distracted":
        return "off_topic"
    if student_type == "misunderstanding_student":
        return "misconception"
    if student_type == "weak_student" or level == "low":
        return "partial"
    if student_type == "silent_student":
        return "partial"
    if student_type == "top_student" or level == "high":
        return "correct"
    return "partial"


def build_student_prompt(payload: dict[str, Any]) -> str:
    student = payload.get("student") or {}
    summary = payload.get("stateSummary") or {}
    action = payload.get("action") or {}
    control = payload.get("control") or {}
    blueprint = student.get("behaviorBlueprint") or {}
    directives = [
        item.get("instruction")
        for item in (control.get("directives") or [])
        if item.get("instruction")
    ]
    action_label = ACTION_LABELS.get(
        str(action.get("actionType")), str(action.get("actionType") or "未知")
    )
    suggested = default_quality_for(student)
    lines = [
        f"学生姓名：{student.get('name')}",
        f"学生 id：{student.get('id')}",
        f"画像：类型={student.get('type')}，水平={student.get('level')}，性格={student.get('personality') or '未设置'}，"
        f"知识基础={student.get('knowledgeFoundation') or '未设置'}，易错点={student.get('misconception') or '未设置'}，"
        f"当前状态={student.get('currentStatus') or 'focused'}",
        f"行为蓝图：目标={blueprint.get('goal') or '认真参与课堂学习'}；"
        f"触发条件={'、'.join(blueprint.get('triggers') or []) or '教师提问'}；"
        f"表达风格={blueprint.get('responseStyle') or '简洁自然'}；"
        f"发言策略={blueprint.get('interruptPolicy') or 'when_question_matches'}",
        f"课堂情境：{summary.get('subject') or ''} {summary.get('grade') or ''} 《{summary.get('topic') or ''}》，"
        f"阶段={summary.get('currentStage') or '未知'}",
        f"教师刚才说：「{payload.get('teacherText') or ''}」",
        f"教师动作：{action_label}，内容焦点={action.get('contentFocus') or '未提取'}，"
        f"关键词={'、'.join(action.get('topicKeywords') or []) or '无'}",
        f"建议应答质量：{suggested}（answerQuality 必须从 acknowledgement/correct/partial/misconception/silent/off_topic 中选择）",
    ]
    memories = [str(item) for item in (payload.get("studentMemories") or []) if str(item).strip()]
    if memories:
        lines.append(
            "历史表现记忆（来自往期课堂，仅供参考，不代表本轮一定如此）：\n"
            + "\n".join(f"- {item[:100]}" for item in memories[:5])
        )
    if payload.get("targetStudentId") == student.get("id"):
        lines.append("本轮教师点名让你回答，请直接回应。")
    if directives:
        lines.append(
            "训练者调控指令（必须遵守，但不得改变 answerQuality）：\n"
            + "\n".join(f"{index + 1}. {item}" for index, item in enumerate(directives))
        )
    lines.append("请输出该学生的回答 JSON。")
    return "\n".join(lines)


def build_summary_prompt(previous_summary: str, history: list[dict[str, Any]]) -> str:
    lines = [f"已有摘要：{previous_summary or '（无）'}", "新增课堂记录："]
    for entry in history[-8:]:
        lines.append(
            f"- 第{entry.get('turn')}轮 教师：{str(entry.get('teacherText') or '')[:80]}"
            f"｜学生反应：{str(entry.get('reactionSummary') or '无')[:120]}"
        )
    lines.append("请输出更新后的摘要 JSON。")
    return "\n".join(lines)
