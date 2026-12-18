"""记忆抽取：把对话文本或课堂学生反应转成可入库的候选记忆。"""

from __future__ import annotations

import re
from typing import Any

from ..llm.ollama_chat import ChatJsonClient, LlmError

MEMORY_KINDS = ("preference", "fact", "performance", "strategy", "note")
USER_MEMORY_KINDS = ("preference", "fact", "note")
MEMORY_EXTRACTOR_SYSTEM = (
    "你是长期记忆抽取器。请从给定文本中只抽取对后续教学或辅导有复用价值的稳定信息"
    "（教师偏好、学生表现规律、有效教学策略），忽略寒暄和一次性细节。"
    "confidence 为 0 到 1 之间的小数，表示该信息稳定、值得长期记住的程度（例如 0.85）。"
    "只输出 JSON：{\"memories\":[{\"text\":\"不超过 80 字的中文记忆\",\"kind\":\"preference|fact|performance|strategy|note\",\"confidence\":0.85}]}，"
    "最多 5 条；没有值得记住的内容就返回 {\"memories\":[]}。"
)

USER_MEMORY_EXTRACTOR_SYSTEM = (
    "你是长期记忆抽取器。请从下面这段对话中，只抽取关于用户（一位师范生或教师）本人的、"
    "对后续对话、教案生成、虚拟课堂和说课训练有长期价值的稳定信息：\n"
    "- 身份与背景：任教学科、学段年级、正在准备的任务或考试等；\n"
    "- 教学偏好：偏好的导入方式、课堂活动数量、评价风格、提问/板书习惯、明确提过的要求；\n"
    "- 注意事项：用户明确纠正、强调或希望避免的做法。\n"
    "忽略寒暄、一次性任务细节、助手自己的回答内容和临时上下文；每条写成不依赖上下文也能看懂的短句"
    "（不超过 60 字，不加引号，不加“用户说”前缀），不要编造。\n"
    "confidence 为 0 到 1 之间的小数，表示该信息稳定、值得长期记住的程度（例如 0.85）。\n"
    "只输出 JSON：{\"memories\":[{\"text\":\"...\",\"kind\":\"preference|fact|note\",\"confidence\":0.85}]}，"
    "最多 3 条；没有值得记住的内容就返回 {\"memories\":[]}。"
)

_MEMORY_PROMPT = "来源类型：{kind}\n原始文本：\n{text}\n请抽取值得长期记住的信息。"
_USER_MEMORY_PROMPT = "对话内容：\n{text}\n请抽取关于用户本人的长期记忆。"

_REMEMBER_RE = re.compile(
    r"^\s*(?:请|麻烦)?\s*(?:你)?\s*(?:帮我|给我)?\s*(?:记住|记一下|记下|记牢)[:：,，\s]*(.+?)\s*$",
    re.S,
)
_SENSITIVE_RE = re.compile(r"密码|口令|验证码|身份证|银行卡|信用卡|住址|护照|手机号|微信号")
_QUESTION_TAIL_RE = re.compile(r"[?？]\s*$|[吗呢]\s*$")
_PREFERENCE_RE = re.compile(
    r"偏好|喜欢|习惯|希望|不喜欢|不要|要求|每次|每节课|尽量|避免|风格|擅长|不擅长|多给|都要"
)
_FACT_RE = re.compile(r"我是|我在|我教|所教|教的|任教|带的|年级|学科|师范生|实习|学生|班|学校|专业")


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
    llm: ChatJsonClient,
    *,
    text: str,
    kind: str = "note",
    max_items: int = 5,
    user: bool = False,
) -> list[dict[str, Any]]:
    content = text.strip()
    if len(content) < 8:
        return []
    if user:
        system = USER_MEMORY_EXTRACTOR_SYSTEM
        prompt = _USER_MEMORY_PROMPT.format(text=content[:2400])
    else:
        system = MEMORY_EXTRACTOR_SYSTEM
        prompt = _MEMORY_PROMPT.format(kind=kind, text=content[:2000])
    try:
        raw = await llm.chat_json(system, prompt, max_tokens=500, temperature=0.1)
    except LlmError:
        return []
    candidates = sanitize_memory_candidates(raw, max_items=max_items)
    if user:
        # 用户记忆只接受 preference / fact / note，避免模型把用户信息标成学生表现。
        for item in candidates:
            if item["kind"] not in USER_MEMORY_KINDS:
                item["kind"] = "note"
    return candidates


def infer_user_memory_kind(text: str) -> str:
    content = text.strip()
    if _PREFERENCE_RE.search(content):
        return "preference"
    if _FACT_RE.search(content):
        return "fact"
    return "note"


def parse_remember_command(text: str, *, max_items: int = 4) -> list[str]:
    """解析「记住… / 请记住… / 帮我记一下…」显式指令，返回待写入的记忆短句（确定性，零 LLM）。"""
    match = _REMEMBER_RE.match(text.strip())
    if not match:
        return []
    content = match.group(1).strip().strip("。；;，, ")
    if not content or _QUESTION_TAIL_RE.search(content):
        return []
    if _SENSITIVE_RE.search(content):
        return []
    parts: list[str] = []
    for raw_part in re.split(r"[；;。\n]+", content):
        part = raw_part.strip().strip("，,、 ")
        part = re.sub(r"^(?:还有|并且|而且|以及|另外)[，,\s]*", "", part)
        if len(part) < 4 or part in parts:
            continue
        parts.append(part[:120])
        if len(parts) >= max_items:
            break
    return parts


def summarize_memories_deterministic(items: list[dict[str, Any]]) -> str:
    """不调用 LLM 的画像兜底：按类型把用户记忆合并成几条 Markdown 列表。"""
    groups: dict[str, list[str]] = {"preference": [], "fact": [], "note": []}
    for item in items:
        value = item.get("value") if isinstance(item.get("value"), dict) else item
        text = str((value or {}).get("text") or "").strip()
        if not text:
            continue
        kind = str((value or {}).get("kind") or "note")
        bucket = kind if kind in groups else "note"
        if text not in groups[bucket]:
            groups[bucket].append(text)
    labels = (("preference", "教学偏好"), ("fact", "个人情况"), ("note", "备注"))
    lines: list[str] = []
    for key, label in labels:
        values = groups[key][:3]
        if not values:
            continue
        joined = "；".join(values)
        lines.append(f"- {label}：{joined[:140]}")
    return "\n".join(lines)[:400]


USER_PROFILE_SYSTEM = (
    "你是用户画像整理器。请根据给定的长期记忆条目，整理一份简洁、稳定的用户画像，"
    "供 AI 助手在后续对话、教案生成、虚拟课堂和说课训练中参考。\n"
    "要求：\n"
    "1. 只使用给定记忆中的信息，不要编造；\n"
    "2. 输出 2-4 条 Markdown 列表项，覆盖身份/学段学科（如有）、教学偏好、注意事项；\n"
    "3. 每条不超过 40 字，总字数不超过 220 字；\n"
    "4. 只输出 JSON：{\"content\":\"- ...\\n- ...\"}，不要额外解释。"
)


async def build_user_profile(
    llm: ChatJsonClient | None, items: list[dict[str, Any]]
) -> dict[str, Any]:
    """根据用户记忆生成画像摘要：优先 LLM 整理，失败或为空时回退确定性摘要。"""
    fallback = summarize_memories_deterministic(items)
    if not fallback:
        return {"content": "", "source": "empty"}
    if llm is None:
        return {"content": fallback, "source": "fallback"}
    lines = []
    for item in items[:30]:
        value = item.get("value") if isinstance(item.get("value"), dict) else item
        text = str((value or {}).get("text") or "").strip()
        kind = str((value or {}).get("kind") or "note")
        if text:
            lines.append(f"- [{kind}] {text[:120]}")
    if not lines:
        return {"content": "", "source": "empty"}
    try:
        raw = await llm.chat_json(
            USER_PROFILE_SYSTEM,
            "长期记忆条目：\n" + "\n".join(lines),
            max_tokens=400,
            temperature=0.2,
        )
    except LlmError:
        return {"content": fallback, "source": "fallback"}
    content = str((raw or {}).get("content") or "").strip()[:600]
    if len(content) < 4:
        return {"content": fallback, "source": "fallback"}
    return {"content": content, "source": "llm"}


_QUALITY_MEMORY: dict[str, tuple[str, float]] = {
    "correct": ("能正确回应", 0.7),
    "partial": ("只能部分作答", 0.65),
    "misconception": ("出现概念误区", 0.75),
    "silent": ("被提问时沉默未答", 0.6),
    "off_topic": ("走神或答非所问", 0.75),
}


def memory_candidates_from_reactions(
    *,
    session_id: str,
    topic: str,
    reactions: list[dict[str, Any]],
    user_id: str = "default",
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
                "namespace": ["student_type", user_id, student_type],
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
