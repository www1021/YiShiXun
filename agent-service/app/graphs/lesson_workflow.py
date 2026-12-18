"""备课工作流子图：retrieve -> draft -> critic -> (revise -> critic)* -> finalize。

对应 JD「任务工作流编排 / 条件分支 / 回环」：
- retrieve：用 RAG 混合检索拉取课标/教材依据（可选，失败不阻塞）；
- draft：LLM 生成结构化教案（Markdown 章节），失败回退确定性模板；
- critic：六维/五维评分 + 问题 + 修改建议，失败回退规则评审；
- 条件边：总分低于阈值且修订轮次 < maxRevisions 时进入 revise，形成「生成→评审→修订→复评」闭环；
- trace 记录每个节点耗时与结果，便于 SSE 推进度与复盘。
"""

from __future__ import annotations

import operator
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph

from ..identity import DEFAULT_USER_ID, user_namespace
from ..llm.ollama_chat import ChatJsonClient, LlmError
from ..observability import resolve_prompt

if TYPE_CHECKING:
    from ..memory.store import MemoryStore

RagSearchFn = Callable[[str, list[str], int], Awaitable[list[dict[str, Any]]]]
ExternalSearchFn = Callable[[str, int], Awaitable[list[dict[str, Any]]]]
REQUIRED_HEADINGS = ("教学目标", "教学重难点", "学情分析", "教学过程", "评价设计", "作业设计")
CRITIC_DIMENSIONS = ("目标对齐", "学情适配", "活动设计", "评价闭环", "可操作性")

LESSON_DRAFT_SYSTEM = """你是资深教研员，请根据给定信息和知识库参考撰写一份可直接使用的教学设计（教案）。
要求：
1. 必须包含以下章节：教学目标、教学重难点、学情分析、教学过程、评价设计、作业设计；
2. 教学目标具体可测；教学过程写清环节、时间分配、教师活动与学生活动；
3. 若提供了知识库参考，必须引用其中的依据，不得编造课标条目；
4. 只输出 JSON：{"title":"课题名","sections":[{"heading":"章节名","body":"可选段落","bullets":["要点"]}],"sourceNote":"依据说明"}。"""

LESSON_CRITIC_SYSTEM = """你是严格的教学设计评审专家。请对教案按五个维度打分（0-100）：
目标对齐（是否对齐学情与课标）、学情适配（是否贴合学生基础）、活动设计（师生活动是否具体可操作）、
评价闭环（目标-活动-评价是否一致）、可操作性（时间分配与课堂落地性）。
评分要求：
1. 评分有区分度：优秀 85-95，合格 70-84，待改进 50-69，严重不足低于 50；除非教案明确达到优秀标准，否则不要给 85 分以上。
2. 每个维度的 comment 必须引用教案中的原文或具体环节作为依据；若该维度体现不足，要指出缺什么。
3. issues 列出最值得改进的具体问题（至少 1 条，确实没有则填 []），suggestions 给出可执行的修改建议。
只输出 JSON：{"overallScore":0-100,"dimensions":[{"name":"目标对齐","score":0,"comment":"一句话依据"}],
"issues":["具体问题"],"suggestions":["可执行修改建议"]}，禁止 Markdown 和额外解释。"""

LESSON_REVISE_SYSTEM = """你是教学设计修改专家。请根据评审意见修改教案，保留原有结构并逐条解决 issues，
只输出修改后的完整教案 JSON：{"title":"课题名","sections":[{"heading":"章节名","body":"可选段落","bullets":["要点"]}],"sourceNote":"依据说明"}。"""


class LessonState(TypedDict, total=False):
    input: dict[str, Any]
    userId: str
    mode: str
    knowledge: list[dict[str, Any]]
    memories: list[dict[str, Any]]
    userProfile: str
    draft: dict[str, Any]
    draftSource: str
    critique: dict[str, Any]
    critiques: Annotated[list[dict[str, Any]], operator.add]
    revisionCount: int
    maxRevisions: int
    qualityThreshold: float
    trace: Annotated[list[dict[str, Any]], operator.add]
    lastRevisionChanged: bool
    stoppedBy: str


def _clamp_score(value: Any, default: float = 0.0) -> float:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return default
    return round(max(0.0, min(100.0, score)), 1)


def fallback_draft(lesson_input: dict[str, Any]) -> dict[str, Any]:
    subject = str(lesson_input.get("subject") or "学科")
    grade = str(lesson_input.get("grade") or "年级")
    topic = str(lesson_input.get("topic") or "课题")
    duration = str(lesson_input.get("duration") or "1课时")
    profile = str(lesson_input.get("studentProfile") or "学生已具备本课基础，需要具体例子与追问支架。")
    context = str(lesson_input.get("textbookContext") or "").strip()
    return {
        "title": f"{subject}《{topic}》教学设计（{grade}，{duration}）",
        "sections": [
            {
                "heading": "教学目标",
                "bullets": [
                    f"1. 能用自己的话说明{topic}的核心含义，并举出至少一个例子。",
                    f"2. 能在教师追问下修正对{topic}的常见误解。",
                    f"3. 能在练习中运用{topic}解决简单问题。",
                ],
            },
            {
                "heading": "教学重难点",
                "bullets": [f"重点：理解{topic}的核心含义。", f"难点：把{topic}与具体情境建立联系。"],
            },
            {"heading": "学情分析", "body": profile},
            {
                "heading": "教学过程",
                "bullets": [
                    "1. 导入（约 5 分钟）：用生活情境引出课题，激活已有经验。",
                    f"2. 新授（约 15 分钟）：围绕{topic}提出核心问题，学生独立思考后同桌交流，再全班汇报。",
                    "3. 练习（约 10 分钟）：分层练习，教师巡视并收集典型错误。",
                    "4. 总结（约 5 分钟）：学生复述要点，教师板书结构化总结。",
                ],
            },
            {
                "heading": "评价设计",
                "bullets": [
                    "1. 课堂提问：能否准确说出核心含义。",
                    "2. 练习反馈：能否在情境中正确运用。",
                    "3. 同伴互评：能指出同伴回答中的依据与不足。",
                ],
            },
            {"heading": "作业设计", "bullets": ["1. 基础题：完成课后练习第 1-2 题。", "2. 拓展题：举一个生活中的例子说明本课要点。"]},
        ],
        "sourceNote": context or "模型不可用，已按通用教学设计模板回退生成。",
    }


def sanitize_draft(raw: Any, lesson_input: dict[str, Any]) -> dict[str, Any]:
    fallback = fallback_draft(lesson_input)
    if not isinstance(raw, dict):
        return fallback
    title = str(raw.get("title") or "").strip()[:80] or fallback["title"]
    sections: list[dict[str, Any]] = []
    for item in raw.get("sections") or []:
        if not isinstance(item, dict):
            continue
        heading = str(item.get("heading") or "").strip()[:40]
        if not heading:
            continue
        section: dict[str, Any] = {"heading": heading}
        body = str(item.get("body") or "").strip()
        if body:
            section["body"] = body[:1200]
        bullets = item.get("bullets")
        if isinstance(bullets, list):
            cleaned = [str(bullet).strip()[:240] for bullet in bullets if str(bullet).strip()]
            if cleaned:
                section["bullets"] = cleaned[:8]
        if "body" not in section and "bullets" not in section:
            continue
        sections.append(section)
        if len(sections) >= 8:
            break
    if len(sections) < 3:
        return fallback
    missing = [heading for heading in REQUIRED_HEADINGS if not any(s["heading"] == heading for s in sections)]
    if missing:
        for heading in missing:
            fallback_section = next(s for s in fallback["sections"] if s["heading"] == heading)
            sections.append(fallback_section)
    source_note = str(raw.get("sourceNote") or "").strip()[:240] or "由教案智能体生成。"
    return {"title": title, "sections": sections, "sourceNote": source_note}


def rule_critique(draft: dict[str, Any], lesson_input: dict[str, Any]) -> dict[str, Any]:
    sections = draft.get("sections") or []
    headings = {str(section.get("heading") or "") for section in sections}
    present = [heading for heading in REQUIRED_HEADINGS if heading in headings]
    coverage = len(present) / len(REQUIRED_HEADINGS)
    total_chars = sum(
        len(str(section.get("body") or "")) + sum(len(str(b)) for b in section.get("bullets") or [])
        for section in sections
    )
    base = 48 + coverage * 18 + min(10.0, total_chars / 250.0)
    overall = _clamp_score(base)
    issues = [f"缺少「{heading}」章节" for heading in REQUIRED_HEADINGS if heading not in headings]
    if total_chars < 200:
        issues.append("教案内容过于简略，教学活动不够具体")
    suggestions = [
        "为教学过程补充时间分配与师生活动细节",
        "把评价设计与教学目标逐条对齐",
    ][: max(1, len(issues))]
    dimensions = []
    for index, name in enumerate(CRITIC_DIMENSIONS):
        score = _clamp_score(overall - (index - 2) * 2)
        dimensions.append(
            {
                "name": name,
                "score": score,
                "comment": "按章节完整度与内容充实度由规则评审给出（模型不可用时的回退）。",
            }
        )
    return {
        "overallScore": overall,
        "dimensions": dimensions,
        "issues": issues[:5],
        "suggestions": suggestions[:5],
        "source": "rule",
    }


def sanitize_critique(raw: Any, draft: dict[str, Any], lesson_input: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return rule_critique(draft, lesson_input)
    dimensions: list[dict[str, Any]] = []
    for item in raw.get("dimensions") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:20]
        if not name:
            continue
        dimensions.append(
            {
                "name": name,
                "score": _clamp_score(item.get("score")),
                "comment": str(item.get("comment") or "").strip()[:160],
            }
        )
    if not dimensions:
        return rule_critique(draft, lesson_input)
    overall_raw = raw.get("overallScore")
    if overall_raw is None:
        overall = sum(float(item["score"]) for item in dimensions) / len(dimensions)
    else:
        overall = _clamp_score(overall_raw)
    issues = [str(item).strip()[:160] for item in raw.get("issues") or [] if str(item).strip()]
    suggestions = [
        str(item).strip()[:160] for item in raw.get("suggestions") or [] if str(item).strip()
    ]
    return {
        "overallScore": round(overall, 1),
        "dimensions": dimensions[:6],
        "issues": issues[:5],
        "suggestions": suggestions[:5],
        "source": "llm",
    }


_USER_MEMORY_KIND_LABELS = {"preference": "教学偏好", "fact": "个人信息", "note": "备注"}


def format_user_memory(
    memories: list[dict[str, Any]] | None,
    user_profile: str = "",
    *,
    for_critic: bool = False,
) -> str:
    """把用户画像与长期记忆格式化成提示词片段；两者都为空时返回空串。"""
    lines: list[str] = []
    profile = str(user_profile or "").strip()
    if profile:
        lines.append("用户画像：\n" + profile[:400])
    entries = [
        item
        for item in (memories or [])
        if isinstance(item, dict) and str(item.get("text") or "").strip()
    ]
    if entries:
        label = "教师长期偏好与要求" if for_critic else "相关长期记忆"
        rendered = []
        for item in entries[:6]:
            kind = str(item.get("kind") or "note")
            tag = _USER_MEMORY_KIND_LABELS.get(kind, "备注")
            rendered.append(f"- [{tag}] {str(item.get('text') or '').strip()[:120]}")
        lines.append(label + "：\n" + "\n".join(rendered))
    if not lines:
        return ""
    if for_critic:
        header = "教师画像与长期记忆（评审时请把教师偏好作为检查项；若教案明显违背请写入 issues）："
    else:
        header = "教师画像与长期记忆（请优先遵守教师偏好；若与本课学情冲突，以学情为准）："
    return header + "\n" + "\n".join(lines)


def build_critic_prompt(
    draft: dict[str, Any],
    lesson_input: dict[str, Any],
    memories: list[dict[str, Any]] | None = None,
    user_profile: str = "",
) -> str:
    memory_block = format_user_memory(memories, user_profile, for_critic=True)
    return (
        "教案（JSON）：\n"
        + _to_json(draft)
        + f"\n原始要求：学科={lesson_input.get('subject')}，年级={lesson_input.get('grade')}，"
        f"课题={lesson_input.get('topic')}，学情={str(lesson_input.get('studentProfile') or '')[:120]}\n"
        + (memory_block + "\n" if memory_block else "")
        + "请输出评审 JSON。"
    )


async def review_lesson_draft(
    llm: ChatJsonClient,
    draft: dict[str, Any],
    lesson_input: dict[str, Any],
    *,
    memories: list[dict[str, Any]] | None = None,
    user_profile: str = "",
) -> tuple[dict[str, Any], bool, str | None]:
    """评审一份教案：优先 LLM 五维评审，失败或格式不符时回退规则评审。

    备课工作流的 critic 节点与 A2A「教研评审 Agent」共用这一实现。
    返回 (critique, ok, error)，ok 表示是否由 LLM 完成了有效评审。
    """
    try:
        raw = await llm.chat_json(
            resolve_prompt("lesson_critic", LESSON_CRITIC_SYSTEM),
            build_critic_prompt(draft, lesson_input, memories, user_profile),
            max_tokens=700,
            temperature=0.1,
        )
        result = sanitize_critique(raw, draft, lesson_input)
        return result, result.get("source") == "llm", None
    except LlmError as exc:
        return rule_critique(draft, lesson_input), False, str(exc)


def _format_knowledge(knowledge: list[dict[str, Any]]) -> str:
    if not knowledge:
        return "（未检索到知识库参考，请基于通用教学法撰写，不要编造课标条文。）"
    lines: list[str] = []
    for item in knowledge:
        source_tag = "（外部 MCP 教研资料）" if item.get("source") == "mcp" else ""
        lines.append(
            f"- [{item.get('documentName') or '资料'}{source_tag}] "
            f"{str(item.get('headingPath') or '')} "
            f"{str(item.get('snippet') or '')[:160]}"
        )
    return "\n".join(lines)


def build_lesson_draft_prompt(
    lesson_input: dict[str, Any],
    knowledge: list[dict[str, Any]],
    previous_draft: dict[str, Any] | None = None,
    critique: dict[str, Any] | None = None,
    memories: list[dict[str, Any]] | None = None,
    user_profile: str = "",
) -> str:
    lines = [
        f"学科：{lesson_input.get('subject') or ''}，年级：{lesson_input.get('grade') or ''}，"
        f"课题：{lesson_input.get('topic') or ''}，课时：{lesson_input.get('duration') or '1课时'}",
        f"教材/课标依据：{lesson_input.get('textbookContext') or '无'}",
        f"学情：{lesson_input.get('studentProfile') or '无'}",
        "知识库参考：\n" + _format_knowledge(knowledge),
    ]
    memory_block = format_user_memory(memories, user_profile)
    if memory_block:
        lines.append(memory_block)
    if previous_draft is not None:
        lines.append(
            "需要修改的教案（JSON）：\n" + _to_json(previous_draft)
            + "\n评审意见（JSON）：\n" + _to_json(critique or {})
        )
    lines.append("请输出教案 JSON。")
    return "\n".join(lines)


def _to_json(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)[:3000]


def build_lesson_graph(
    *,
    llm: ChatJsonClient,
    search: RagSearchFn | None = None,
    external_search: ExternalSearchFn | None = None,
    memory: "MemoryStore | None" = None,
    memory_top_k: int = 4,
):
    async def retrieve(state: LessonState) -> dict[str, Any]:
        started = time.perf_counter()
        lesson_input = state.get("input") or {}
        base_ids = [str(item) for item in (lesson_input.get("knowledgeBaseIds") or []) if item]
        query = " ".join(
            part
            for part in [
                str(lesson_input.get("subject") or ""),
                str(lesson_input.get("grade") or ""),
                str(lesson_input.get("topic") or ""),
                str(lesson_input.get("textbookContext") or "")[:100],
            ]
            if part
        )[:160]
        hits: list[dict[str, Any]] = []
        external_hits: list[dict[str, Any]] = []
        warnings: list[str] = []
        if search is not None and base_ids and query:
            try:
                found = await search(query, base_ids, 5)
                hits = [
                    {
                        "documentName": str(item.get("documentName") or ""),
                        "headingPath": str(item.get("headingPath") or ""),
                        "snippet": str(item.get("snippet") or "")[:200],
                        "score": item.get("score"),
                    }
                    for item in found[:5]
                ]
            except Exception as exc:  # noqa: BLE001 - retrieval is best effort
                warnings.append(f"retrieval failed: {exc}")
        # 外部 MCP 教研资料：不依赖是否选择知识库，按课题/教材依据按需读取（失败不阻塞）。
        if external_search is not None and query:
            try:
                found_external = await external_search(query, 3)
                external_hits = [
                    {
                        "documentName": str(item.get("documentName") or ""),
                        "headingPath": str(item.get("headingPath") or ""),
                        "snippet": str(item.get("snippet") or "")[:200],
                        "score": item.get("score"),
                        "source": "mcp",
                        "server": item.get("server") or "filesystem",
                    }
                    for item in found_external[:3]
                ]
            except Exception as exc:  # noqa: BLE001 - external MCP is best effort
                warnings.append(f"external failed: {exc}")
        # 用户画像与长期记忆（教师偏好 / 个人信息 / 备注）：按 userId 隔离，关闭记忆或失败时不注入。
        memories: list[dict[str, Any]] = []
        user_profile = ""
        if memory is not None and query:
            user_id = str(state.get("userId") or DEFAULT_USER_ID)
            try:
                if await memory.is_enabled(user_id):
                    found_memories = await memory.search(
                        user_namespace(user_id),
                        query=query,
                        limit=memory_top_k,
                        kinds=("preference", "fact", "note"),
                        track=True,
                    )
                    memories = [
                        {
                            "key": item["key"],
                            "text": str(item["value"].get("text") or ""),
                            "kind": str(item["value"].get("kind") or "note"),
                        }
                        for item in found_memories
                        if item["value"].get("text")
                    ]
                    profile = await memory.get_profile(user_id)
                    user_profile = str(profile.get("content") or "") if profile else ""
            except Exception as exc:  # noqa: BLE001 - memory is best effort
                warnings.append(f"memory failed: {exc}")
        knowledge = [*hits, *external_hits]
        latency = round((time.perf_counter() - started) * 1000, 1)
        return {
            "knowledge": knowledge,
            "memories": memories,
            "userProfile": user_profile,
            "trace": [
                {
                    "node": "retrieve",
                    "ok": not warnings,
                    "latencyMs": latency,
                    "detail": f"hits={len(knowledge)} external={len(external_hits)} memories={len(memories)}"
                    + (f" warnings={'; '.join(warnings)}" if warnings else ""),
                }
            ],
        }

    async def draft(state: LessonState) -> dict[str, Any]:
        started = time.perf_counter()
        lesson_input = state.get("input") or {}
        knowledge = state.get("knowledge") or []
        ok = True
        error: str | None = None
        try:
            raw = await llm.chat_json(
                resolve_prompt("lesson_draft", LESSON_DRAFT_SYSTEM),
                build_lesson_draft_prompt(
                    lesson_input,
                    knowledge,
                    memories=state.get("memories") or [],
                    user_profile=state.get("userProfile") or "",
                ),
                max_tokens=1400,
                temperature=0.3,
            )
            result = sanitize_draft(raw, lesson_input)
            source = "llm"
        except LlmError as exc:
            result = fallback_draft(lesson_input)
            source = "fallback"
            ok = False
            error = str(exc)
        latency = round((time.perf_counter() - started) * 1000, 1)
        detail = f"source={source} sections={len(result['sections'])}"
        if error:
            detail += f" error={error[:80]}"
        return {
            "draft": result,
            "draftSource": source,
            "trace": [{"node": "draft", "ok": ok, "latencyMs": latency, "detail": detail}],
        }

    async def critic(state: LessonState) -> dict[str, Any]:
        started = time.perf_counter()
        draft_value = state.get("draft") or {}
        lesson_input = state.get("input") or {}
        ok = True
        error: str | None = None
        critique_result, ok, error = await review_lesson_draft(
            llm,
            draft_value,
            lesson_input,
            memories=state.get("memories") or [],
            user_profile=state.get("userProfile") or "",
        )
        latency = round((time.perf_counter() - started) * 1000, 1)
        detail = (
            f"overall={critique_result.get('overallScore')} source={critique_result.get('source')} "
            f"issues={len(critique_result.get('issues') or [])}"
        )
        if error:
            detail += f" error={error[:80]}"
        round_no = len(state.get("critiques") or []) + 1
        return {
            "critique": {**critique_result, "round": round_no},
            "critiques": [{**critique_result, "round": round_no}],
            "trace": [{"node": "critic", "ok": ok, "latencyMs": latency, "detail": detail}],
        }

    async def revise(state: LessonState) -> dict[str, Any]:
        started = time.perf_counter()
        lesson_input = state.get("input") or {}
        knowledge = state.get("knowledge") or []
        draft_value = state.get("draft") or {}
        critique_value = state.get("critique") or {}
        round_no = int(state.get("revisionCount") or 0) + 1
        max_revisions = int(state.get("maxRevisions") or 0)
        ok = True
        error: str | None = None
        try:
            raw = await llm.chat_json(
                resolve_prompt("lesson_revise", LESSON_REVISE_SYSTEM),
                build_lesson_draft_prompt(
                    lesson_input,
                    knowledge,
                    previous_draft=draft_value,
                    critique=critique_value,
                    memories=state.get("memories") or [],
                    user_profile=state.get("userProfile") or "",
                ),
                max_tokens=1400,
                temperature=0.2,
            )
            revised = sanitize_draft(raw, lesson_input)
            changed = revised != draft_value
        except LlmError as exc:
            revised = draft_value
            changed = False
            ok = False
            error = str(exc)
            round_no = max_revisions
        latency = round((time.perf_counter() - started) * 1000, 1)
        detail = f"round={round_no} changed={changed}"
        if error:
            detail += f" error={error[:80]}"
        return {
            "draft": revised,
            "draftSource": "llm" if ok else (state.get("draftSource") or "current"),
            "revisionCount": round_no,
            "lastRevisionChanged": changed,
            "trace": [{"node": "revise", "ok": ok, "latencyMs": latency, "detail": detail}],
        }

    def route_after_retrieve(state: LessonState) -> str:
        # 优化模式：先评审现有教案，再进入「按意见修订 → 复评」；生成模式：先写初稿。
        return "critic" if state.get("mode") == "refine" else "draft"

    def route_after_critic(state: LessonState) -> str:
        critique_value = state.get("critique") or {}
        score = float(critique_value.get("overallScore") or 0)
        threshold = float(state.get("qualityThreshold") or 80)
        revisions = int(state.get("revisionCount") or 0)
        max_revisions = int(state.get("maxRevisions") or 0)
        issues = critique_value.get("issues") or []
        if state.get("mode") == "refine" and revisions == 0 and (score < threshold or issues):
            # 用户主动点了「优化」：只要评审未达标或指出了具体问题，就至少修订一轮；
            # 原稿已达标且没有可改进问题时不再空转。
            return "revise"
        if score < threshold and revisions < max_revisions:
            return "revise"
        return "done"

    async def finalize(state: LessonState) -> dict[str, Any]:
        critique_value = state.get("critique") or {}
        score = float(critique_value.get("overallScore") or 0)
        threshold = float(state.get("qualityThreshold") or 80)
        revisions = int(state.get("revisionCount") or 0)
        max_revisions = int(state.get("maxRevisions") or 0)
        if score >= threshold:
            stopped = "quality_met"
        elif revisions >= max_revisions:
            stopped = "max_revisions"
        else:
            stopped = "completed"
        return {"stoppedBy": stopped}

    builder = StateGraph(LessonState)
    builder.add_node("retrieve", retrieve)
    builder.add_node("draft", draft)
    builder.add_node("critic", critic)
    builder.add_node("revise", revise)
    builder.add_node("finalize", finalize)
    builder.add_edge(START, "retrieve")
    builder.add_conditional_edges("retrieve", route_after_retrieve, {"critic": "critic", "draft": "draft"})
    builder.add_edge("draft", "critic")
    builder.add_conditional_edges("critic", route_after_critic, {"revise": "revise", "done": "finalize"})
    builder.add_edge("revise", "critic")
    builder.add_edge("finalize", END)
    return builder.compile()


def build_initial_state(
    lesson_input: dict[str, Any],
    *,
    max_revisions: int = 1,
    quality_threshold: float = 80.0,
    mode: str = "generate",
    current_draft: dict[str, Any] | None = None,
    user_id: str = DEFAULT_USER_ID,
) -> dict[str, Any]:
    normalized_mode = "refine" if mode == "refine" and isinstance(current_draft, dict) else "generate"
    revisions = max(0, min(3, int(max_revisions)))
    if normalized_mode == "refine":
        revisions = max(1, revisions)
    draft = sanitize_draft(current_draft, lesson_input) if normalized_mode == "refine" else {}
    return {
        "input": lesson_input,
        "userId": user_id,
        "mode": normalized_mode,
        "maxRevisions": revisions,
        "qualityThreshold": max(0.0, min(100.0, float(quality_threshold))),
        "revisionCount": 0,
        "knowledge": [],
        "critiques": [],
        "trace": [],
        "draft": draft,
        "draftSource": "current" if normalized_mode == "refine" else "unknown",
        "stoppedBy": "completed",
    }
