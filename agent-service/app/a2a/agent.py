"""A2A 教研评审 Agent：Agent Card、输入解析、Task 生命周期与 Artifact。

协议约定（A2A v0.3 风格的最小实现）：
- 发现：`GET /.well-known/agent-card.json` 返回 Agent Card（能力、技能、传输方式）；
- 调用：`POST /a2a`，JSON-RPC 2.0，方法 `message/send` / `tasks/get` / `tasks/cancel`；
- 任务：`message/send` 返回 `kind="task"` 的 Task；`configuration.blocking=false` 时先返回
  `submitted`，后台执行并推进 `working → completed | failed`，可用 `tasks/get` 轮询；
- 产物：完成后 Task.artifacts 携带「教研评审报告」——`data` part 为结构化五维评审，
  `text` part 为可读 Markdown 报告；评审逻辑直接复用备课工作流的 critic（review_lesson_draft）。
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import time
import uuid
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any

from ..graphs.lesson_workflow import review_lesson_draft
from ..llm.ollama_chat import ChatJsonClient
from ..observability import observe_span

A2A_PROTOCOL_VERSION = "0.3.0"
SKILL_ID = "lesson_review"
AGENT_NAME = "YiShiXun 教研评审 Agent"
SUPPORTED_SKILLS = (SKILL_ID,)

_INVALID_PARAMS = -32602


class A2AProtocolError(Exception):
    """JSON-RPC / A2A 协议层错误，由 router 转成 JSON-RPC error 对象。"""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def build_agent_card(public_url: str) -> dict[str, Any]:
    base = public_url.rstrip("/")
    return {
        "protocolVersion": A2A_PROTOCOL_VERSION,
        "name": AGENT_NAME,
        "description": (
            "易师训的教研评审智能体：按目标对齐、学情适配、活动设计、评价闭环、可操作性"
            "五个维度评审教学设计，输出评分、主要问题与可执行的修改建议。"
        ),
        "url": f"{base}/a2a",
        "preferredTransport": "JSONRPC",
        "version": "0.1.0",
        "provider": {
            "organization": "YiShiXun",
            "url": "https://github.com/www1021/YiShiXun",
        },
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "stateTransitionHistory": True,
        },
        "defaultInputModes": ["application/json", "text/plain"],
        "defaultOutputModes": ["application/json", "text/plain"],
        "skills": [
            {
                "id": SKILL_ID,
                "name": "教学设计评审",
                "description": (
                    "对一份教案按五个维度打分（0-100），指出最值得改进的具体问题并给出修改建议；"
                    "模型不可用时自动回退规则评审并在结果中标注来源。"
                ),
                "tags": ["教案", "教研", "评审", "五维评分"],
                "examples": ["评审这份《分数的意义》教学设计"],
                "inputModes": ["application/json", "text/plain"],
                "outputModes": ["application/json", "text/plain"],
            }
        ],
    }


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _set_state(task: dict[str, Any], state: str, message: dict[str, Any] | None = None) -> None:
    now = _now_iso()
    status: dict[str, Any] = {"state": state, "timestamp": now}
    if message is not None:
        status["message"] = message
    task["status"] = status
    transitions = task["metadata"].setdefault("stateTransitions", [])
    transitions.append({"state": state, "timestamp": now})


def _try_json(text: str) -> Any:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    try:
        return json.loads(stripped)
    except (TypeError, ValueError):
        return None


def draft_from_text(text: str) -> dict[str, Any]:
    """纯文本教案 → 评审用 draft：按 Markdown 标题切章节，无标题时整体作为「教案全文」。"""
    lines = text.splitlines()
    title = "待评审教案"
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    loose: list[str] = []
    for raw_line in lines:
        stripped = raw_line.strip()
        if stripped.startswith("#"):
            level = len(stripped) - len(stripped.lstrip("#"))
            heading = stripped[level:].strip()
            if not heading:
                continue
            if level == 1 and current is None and not sections:
                title = heading[:80]
                continue
            current = {"heading": heading[:40], "bullets": []}
            sections.append(current)
        elif stripped:
            if current is None:
                loose.append(stripped[:240])
            else:
                current["bullets"].append(stripped[:240])
    if loose:
        sections.insert(0, {"heading": "教案全文", "bullets": loose[:20]})
    if not sections:
        return {
            "title": title,
            "sections": [{"heading": "教案全文", "body": text.strip()[:6000]}],
        }
    for section in sections:
        if not section.get("bullets"):
            section.pop("bullets", None)
            section["body"] = "（原文见消息正文）"
    return {"title": title, "sections": sections}


def normalize_review_draft(raw: dict[str, Any]) -> dict[str, Any]:
    """清洗待评审 draft：只做结构规整，不自动补齐缺失章节（缺失本身要被评审指出）。"""
    title = str(raw.get("title") or "").strip()[:80] or "待评审教案"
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
        if len(sections) >= 12:
            break
    if not sections:
        raise A2AProtocolError(
            _INVALID_PARAMS,
            "Invalid params: draft 需要包含非空的 sections（或改用 text part 传入教案正文）",
        )
    return {
        "title": title,
        "sections": sections,
        "sourceNote": str(raw.get("sourceNote") or "").strip()[:240],
    }


def extract_review_input(parts: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """从 A2A message.parts 中解析 (lessonInput, draft)。

    支持：
    - data part：`{"kind":"data","data":{"skill":"lesson_review","lessonInput":{...},"draft":{...}}}`
      （也接受直接以 `{title, sections}` 作为 data）；
    - text part：JSON 字符串（同上结构），或 Markdown / 纯文本教案。
    """
    payload: dict[str, Any] | None = None
    plain_texts: list[str] = []
    for part in parts:
        kind = str(part.get("kind") or part.get("type") or "").lower()
        if kind == "data" and isinstance(part.get("data"), dict):
            payload = part["data"]
            break
        if kind == "text":
            text = str(part.get("text") or "").strip()
            if text:
                plain_texts.append(text)
    if payload is None:
        for text in plain_texts:
            parsed = _try_json(text)
            if isinstance(parsed, dict) and any(
                key in parsed for key in ("draft", "lessonInput", "sections", "title")
            ):
                payload = parsed
                break
    if payload is None:
        if not plain_texts:
            raise A2AProtocolError(
                _INVALID_PARAMS,
                "Invalid params: message.parts 需要包含 text 或 data 内容",
            )
        return {}, draft_from_text("\n\n".join(plain_texts))

    skill = payload.get("skill")
    if skill is not None and str(skill) != SKILL_ID:
        raise A2AProtocolError(
            _INVALID_PARAMS,
            f"Invalid params: 不支持的 skill={skill}（可用：{', '.join(SUPPORTED_SKILLS)}）",
        )
    draft_raw = payload.get("draft")
    if draft_raw is None and ("sections" in payload or "title" in payload):
        draft_raw = payload
    if not isinstance(draft_raw, dict):
        raise A2AProtocolError(_INVALID_PARAMS, "Invalid params: 缺少待评审的 draft 对象")
    lesson_input = payload.get("lessonInput")
    if not isinstance(lesson_input, dict):
        lesson_input = {}
    return lesson_input, normalize_review_draft(draft_raw)


def format_review_report(
    draft: dict[str, Any], lesson_input: dict[str, Any], critique: dict[str, Any]
) -> str:
    title = str(draft.get("title") or "教学设计")
    source_label = "LLM 评审" if critique.get("source") == "llm" else "规则评审（模型不可用回退）"
    lines = [
        f"# 教研评审报告：{title}",
        "",
        f"- 综合得分：{critique.get('overallScore')}（{source_label}）",
    ]
    subject = str(lesson_input.get("subject") or "").strip()
    topic = str(lesson_input.get("topic") or "").strip()
    if subject or topic:
        lines.append(f"- 课题：{subject} {topic}".rstrip())
    lines += ["", "## 五维评分", "", "| 维度 | 得分 | 依据 |", "| --- | --- | --- |"]
    for dim in critique.get("dimensions") or []:
        comment = str(dim.get("comment") or "").replace("|", "/").replace("\n", " ")
        lines.append(f"| {dim.get('name')} | {dim.get('score')} | {comment} |")
    issues = [str(item) for item in critique.get("issues") or []]
    suggestions = [str(item) for item in critique.get("suggestions") or []]
    lines += ["", "## 主要问题", ""]
    lines += [f"{index}. {item}" for index, item in enumerate(issues, 1)] or ["- 无"]
    lines += ["", "## 修改建议", ""]
    lines += [f"{index}. {item}" for index, item in enumerate(suggestions, 1)] or ["- 无"]
    return "\n".join(lines)


class TaskStore:
    """内存 Task 存储：带 TTL 与容量上限，过期 / 超量自动清理（最小 demo 不落库）。"""

    def __init__(self, *, ttl_s: float = 3600.0, max_tasks: int = 200) -> None:
        self.ttl_s = ttl_s
        self.max_tasks = max_tasks
        self._tasks: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()

    def _prune(self, now: float) -> None:
        expired = [
            task_id
            for task_id, (created_at, _) in self._tasks.items()
            if now - created_at > self.ttl_s
        ]
        for task_id in expired:
            self._tasks.pop(task_id, None)

    def put(self, task: dict[str, Any]) -> None:
        now = time.monotonic()
        self._prune(now)
        self._tasks[task["id"]] = (now, task)
        self._tasks.move_to_end(task["id"])
        while len(self._tasks) > self.max_tasks:
            self._tasks.popitem(last=False)

    def get(self, task_id: str) -> dict[str, Any] | None:
        self._prune(time.monotonic())
        entry = self._tasks.get(task_id)
        if entry is None:
            return None
        return copy.deepcopy(entry[1])


class LessonReviewAgent:
    """教研评审 Agent：接收 A2A message/send，执行评审并产出 Task + Artifact。"""

    def __init__(
        self,
        *,
        llm: ChatJsonClient,
        store: TaskStore | None = None,
        provider: str = "unknown",
        model: str = "",
    ) -> None:
        self.llm = llm
        self.store = store or TaskStore()
        self.provider = provider
        self.model = model
        self._background: set[asyncio.Task[Any]] = set()

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return self.store.get(task_id)

    async def handle_message_send(self, params: dict[str, Any]) -> dict[str, Any]:
        message = params.get("message")
        if not isinstance(message, dict):
            raise A2AProtocolError(_INVALID_PARAMS, "Invalid params: 缺少 message 对象")
        raw_parts = message.get("parts")
        if not isinstance(raw_parts, list) or not raw_parts:
            raise A2AProtocolError(_INVALID_PARAMS, "Invalid params: message.parts 不能为空")
        parts: list[dict[str, Any]] = []
        for item in raw_parts:
            if not isinstance(item, dict):
                continue
            part = dict(item)
            part["kind"] = str(part.get("kind") or part.get("type") or "").lower()
            parts.append(part)
        lesson_input, draft = extract_review_input(parts)

        configuration = params.get("configuration")
        blocking = not (
            isinstance(configuration, dict) and configuration.get("blocking") is False
        )
        context_id = str(message.get("contextId") or f"ctx-{uuid.uuid4().hex[:12]}")
        user_message = {
            "role": "user",
            "messageId": str(message.get("messageId") or f"msg-{uuid.uuid4().hex[:12]}"),
            "contextId": context_id,
            "parts": parts,
        }
        now = _now_iso()
        task: dict[str, Any] = {
            "id": f"task-{uuid.uuid4().hex[:12]}",
            "contextId": context_id,
            "kind": "task",
            "status": {"state": "submitted", "timestamp": now},
            "history": [user_message],
            "artifacts": [],
            "metadata": {
                "skill": SKILL_ID,
                "stateTransitions": [{"state": "submitted", "timestamp": now}],
            },
        }
        self.store.put(task)
        if blocking:
            await self.execute(task, lesson_input, draft)
            return self.store.get(task["id"]) or task
        snapshot = copy.deepcopy(task)
        background = asyncio.create_task(self.execute(task, lesson_input, draft))
        self._background.add(background)
        background.add_done_callback(self._background.discard)
        return snapshot

    async def execute(
        self, task: dict[str, Any], lesson_input: dict[str, Any], draft: dict[str, Any]
    ) -> None:
        task_id = task["id"]
        started = time.perf_counter()
        _set_state(task, "working")
        try:
            async with observe_span(
                "a2a.lesson_review",
                input={
                    "title": draft.get("title"),
                    "sections": len(draft.get("sections") or []),
                },
                metadata={"taskId": task_id, "skill": SKILL_ID},
            ) as observation:
                critic_started = time.perf_counter()
                critique, ok, error = await review_lesson_draft(self.llm, draft, lesson_input)
                critic_ms = round((time.perf_counter() - critic_started) * 1000, 1)
                report_text = format_review_report(draft, lesson_input, critique)
                latency_ms = round((time.perf_counter() - started) * 1000, 1)
                artifact = {
                    "artifactId": f"artifact-{uuid.uuid4().hex[:12]}",
                    "name": "教研评审报告",
                    "description": "五维评分、主要问题与修改建议（data part 为结构化结果）",
                    "parts": [
                        {"kind": "data", "data": critique},
                        {"kind": "text", "text": report_text},
                    ],
                }
                score = critique.get("overallScore")
                fallback_note = "" if ok else "（模型不可用，已回退规则评审）"
                agent_message = {
                    "role": "agent",
                    "messageId": f"msg-{uuid.uuid4().hex[:12]}",
                    "contextId": task["contextId"],
                    "taskId": task_id,
                    "parts": [
                        {
                            "kind": "text",
                            "text": (
                                f"已完成教研评审：综合得分 {score}{fallback_note}，"
                                f"共 {len(critique.get('issues') or [])} 条问题、"
                                f"{len(critique.get('suggestions') or [])} 条建议。"
                            ),
                        }
                    ],
                    "metadata": {"skill": SKILL_ID, "source": critique.get("source")},
                }
                trace = [
                    {
                        "node": "a2a.receive",
                        "ok": True,
                        "latencyMs": 0.0,
                        "detail": f"message/send skill={SKILL_ID}",
                    },
                    {
                        "node": "critic",
                        "ok": ok,
                        "latencyMs": critic_ms,
                        "detail": (
                            f"overall={score} source={critique.get('source')} "
                            f"issues={len(critique.get('issues') or [])}"
                            + (f" error={error[:80]}" if error else "")
                        ),
                    },
                    {
                        "node": "a2a.artifact",
                        "ok": True,
                        "latencyMs": round((time.perf_counter() - started) * 1000 - critic_ms, 1),
                        "detail": "artifact=教研评审报告 parts=data+text",
                    },
                ]
                task["artifacts"] = [artifact]
                task["history"].append(agent_message)
                task["metadata"].update(
                    {
                        "skill": SKILL_ID,
                        "source": critique.get("source"),
                        "overallScore": score,
                        "provider": self.provider,
                        "model": self.model,
                        "latencyMs": latency_ms,
                        "trace": trace,
                    }
                )
                _set_state(task, "completed", message=agent_message)
                observation.update(
                    output={
                        "overallScore": score,
                        "source": critique.get("source"),
                        "latencyMs": latency_ms,
                    }
                )
        except Exception as exc:  # noqa: BLE001 - 任务失败要落到 Task 状态，而不是吞掉请求
            error_message = {
                "role": "agent",
                "messageId": f"msg-{uuid.uuid4().hex[:12]}",
                "contextId": task["contextId"],
                "taskId": task_id,
                "parts": [{"kind": "text", "text": f"教研评审失败：{str(exc)[:200]}"}],
            }
            task["metadata"].update(
                {
                    "skill": SKILL_ID,
                    "provider": self.provider,
                    "model": self.model,
                    "error": str(exc)[:200],
                    "latencyMs": round((time.perf_counter() - started) * 1000, 1),
                }
            )
            task["history"].append(error_message)
            _set_state(task, "failed", message=error_message)


def create_a2a_agent(settings: Any, *, llm: ChatJsonClient) -> LessonReviewAgent | None:
    if not getattr(settings, "agent_a2a_enabled", True):
        return None
    return LessonReviewAgent(
        llm=llm,
        store=TaskStore(ttl_s=float(getattr(settings, "agent_a2a_task_ttl_s", 3600.0))),
        provider=str(getattr(llm, "provider", "unknown")),
        model=str(getattr(llm, "model", "")),
    )
