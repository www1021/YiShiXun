"""记忆抽取：把对话文本或课堂学生反应转成可入库的候选记忆。"""

from __future__ import annotations

from typing import Any

from ..llm.ollama_chat import ChatJsonClient, LlmError

MEMORY_KINDS = ("preference", "performance", "strategy", "note")
MEMORY_EXTRACTOR_SYSTEM = (
    "你是长期记忆抽取器。请从给定文本中只抽取对后续教学或辅导有复用价值的稳定信息"
    "（教师偏好、学生表现规律、有效教学策略），忽略寒暄和一次性细节。"
    "只输出 JSON：{\"memories\":[{\"text\":\"不超过 80 字的中文记忆\",\"kind\":\"preference|performance|strategy|note\",\"confidence\":0.0}]}，"
    "最多 5 条；没有值得记住的内容就返回 {\"memories\":[]}。"
)

_MEMORY_PROMPT = "来源类型：{kind}\n原始文本：\n{text}\n请抽取值得长期记住的信息。"


def sanitize_memory_candidates(
    raw: dict[str, Any], *, max_items: int = 5
) -> list[dict[str, Any]]:
    items = raw.get("memories") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if len(text) < 6 or len(text) > 160 or text in seen:
            continue
        kind = item.get("kind") if item.get("kind") in MEMORY_KINDS else "note"
        try:
            confidence = float(item.get("confidence"))
        except (TypeError, ValueError):
            confidence = 0.0
        confidence = max(0.0, min(1.0, confidence))
        seen.add(text)
        result.append({"text": text, "kind": kind, "confidence": confidence})
        if len(result) >= max_items:
            break
    return result


async def extract_memory_candidates(
    llm: ChatJsonClient, *, text: str, kind: str = "note", max_items: int = 5
) -> list[dict[str, Any]]:
    content = text.strip()
    if len(content) < 8:
        return []
    try:
        raw = await llm.chat_json(
            MEMORY_EXTRACTOR_SYSTEM,
            _MEMORY_PROMPT.format(kind=kind, text=content[:2000]),
            max_tokens=500,
            temperature=0.1,
        )
    except LlmError:
        return []
    return sanitize_memory_candidates(raw, max_items=max_items)


_QUALITY_MEMORY: dict[str, tuple[str, float]] = {
    "correct": ("能正确回应", 0.7),
    "partial": ("只能部分作答", 0.65),
    "misconception": ("出现概念误区", 0.75),
    "silent": ("被提问时沉默未答", 0.6),
    "off_topic": ("走神或答非所问", 0.75),
}


def memory_candidates_from_reactions(
    *, session_id: str, topic: str, reactions: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """从一轮课堂学生反应中确定性抽取长期表现记忆（不调用 LLM，零 token 成本）。"""
    candidates: list[dict[str, Any]] = []
    for reaction in reactions:
        quality = str(reaction.get("answerQuality") or "")
        info = _QUALITY_MEMORY.get(quality)
        if info is None:
            continue
        label, confidence = info
        student_type = str(reaction.get("studentType") or "unknown")
        content = str(reaction.get("content") or "").strip().replace("\n", " ")[:50]
        if not content:
            continue
        candidates.append(
            {
                "namespace": ["student_type", student_type],
                "text": f"《{topic or '课堂'}》{label}：{content}",
                "kind": "performance",
                "confidence": confidence,
                "metadata": {
                    "sessionId": session_id,
                    "topic": topic,
                    "answerQuality": quality,
                    "studentType": student_type,
                },
            }
        )
    return candidates
