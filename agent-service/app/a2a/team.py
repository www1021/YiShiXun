"""A2A 多智能体协同：编排 Agent 并行派发子任务给三个子智能体并聚合。

与单技能 `LessonReviewAgent` 不同，这里演示真正的 agent-to-agent 协作：
- 编排 Agent 收到问题后，按固定职责拆成三个子任务（学情 / 评审 / 资源）；
- 三个子智能体各自作为独立 A2A Task 执行（`asyncio.gather` 真并行），
  各自产出 artifact 与状态，BFF 可经 `tasks/get` 读到每个子任务进度；
- 编排 Agent 聚合三份结果，产出综合 artifact；
- 每个子智能体都有确定性回退：模型不可用时用规则 / 记忆 / 检索结果兜底，
  失败不会拖垮整轮协同。

子智能体是同一 Python Agent Service 内的 A2A Task，走与 `lesson_review` 相同的
JSON-RPC 契约；跨进程 / 跨框架的远程子智能体属于协议扩展，不在本 demo 范围。
"""

from __future__ import annotations

import asyncio
import copy
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from ..llm.ollama_chat import LlmError
from .agent import A2AProtocolError, TaskStore, _now_iso, _set_state

TEAM_SKILL_ID = "chat_team"
SUB_SKILL_IDS = ("student_analyst", "lesson_critic", "resource_scout")

SUB_AGENT_META: dict[str, dict[str, str]] = {
    "student_analyst": {
        "name": "学情分析子智能体",
        "role": "读取用户画像与长期记忆，判断学情与偏好约束",
    },
    "lesson_critic": {
        "name": "教研评审子智能体",
        "role": "从教学目标、活动、评价与可操作性四方面给出评审要点",
    },
    "resource_scout": {
        "name": "资源检索子智能体",
        "role": "检索知识库与用户记忆，给出可用的教学依据",
    },
}


class TeamDeps(Protocol):
    """编排所需的运行时依赖（由 main.py 注入，测试可 mock）。"""

    memory: Any
    rag: Any
    llm: Any
    external_search: Callable[[str, int], Awaitable[list[dict[str, Any]]]] | None


def build_team_agent_skills() -> list[dict[str, Any]]:
    """Agent Card 里追加的四个技能：编排 + 三个子智能体。"""
    skills = [
        {
            "id": TEAM_SKILL_ID,
            "name": "主对话教研协同",
            "description": (
                "把一个教学问题并行派给学情分析、教研评审、资源检索三个子智能体，"
                "聚合为带依据的综合分析，供主对话生成回答时参考。"
            ),
            "tags": ["多智能体", "并行协同", "主对话"],
            "inputModes": ["application/json", "text/plain"],
            "outputModes": ["application/json"],
        }
    ]
    for skill_id in SUB_SKILL_IDS:
        meta = SUB_AGENT_META[skill_id]
        skills.append(
            {
                "id": skill_id,
                "name": meta["name"],
                "description": meta["role"],
                "tags": ["子智能体", meta["name"]],
                "inputModes": ["application/json"],
                "outputModes": ["application/json"],
            }
        )
    return skills


def _extract_team_input(parts: list[dict[str, Any]]) -> tuple[str, str]:
    """从 message.parts 取 question 与 userId，兼容 data part 与 text part。"""
    question = ""
    user_id = "default"
    for part in parts:
        kind = str(part.get("kind") or "").lower()
        if kind == "data" and isinstance(part.get("data"), dict):
            data = part["data"]
            question = str(data.get("question") or data.get("text") or question)
            user_id = str(data.get("userId") or user_id)
        elif kind == "text" and part.get("text"):
            question = str(part["text"])
    question = question.strip()
    if not question:
        raise A2AProtocolError(-32602, "Invalid params: 缺少 question")
    return question[:1200], user_id


class TeamOrchestrator:
    """A2A 编排 Agent：把问题并行派给三个子智能体，聚合结果。"""

    def __init__(self, deps: TeamDeps, store: TaskStore | None = None) -> None:
        self.deps = deps
        self.store = store or TaskStore()
        self._background: set[asyncio.Task[Any]] = set()

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return self.store.get(task_id)

    async def handle_message_send(self, params: dict[str, Any]) -> dict[str, Any]:
        message = params.get("message")
        parts = message.get("parts") if isinstance(message, dict) else None
        if not isinstance(parts, list) or not parts:
            raise A2AProtocolError(-32602, "Invalid params: message.parts 不能为空")
        question, user_id = _extract_team_input(parts)
        configuration = params.get("configuration")
        blocking = not (
            isinstance(configuration, dict) and configuration.get("blocking") is False
        )
        context_id = str(
            (message.get("contextId") if isinstance(message, dict) else None)
            or f"ctx-{uuid.uuid4().hex[:12]}"
        )
        now = _now_iso()
        task: dict[str, Any] = {
            "id": f"task-{uuid.uuid4().hex[:12]}",
            "contextId": context_id,
            "kind": "task",
            "status": {"state": "submitted", "timestamp": now},
            "history": [
                {
                    "role": "user",
                    "messageId": f"msg-{uuid.uuid4().hex[:12]}",
                    "contextId": context_id,
                    "parts": copy.deepcopy(parts),
                }
            ],
            "artifacts": [],
            "metadata": {
                "skill": TEAM_SKILL_ID,
                "question": question,
                "userId": user_id,
                "subtasks": [
                    {
                        "id": f"sub-{skill_id}-{uuid.uuid4().hex[:8]}",
                        "skill": skill_id,
                        "name": SUB_AGENT_META[skill_id]["name"],
                        "state": "submitted",
                        "latencyMs": 0,
                        "summary": "",
                    }
                    for skill_id in SUB_SKILL_IDS
                ],
                "stateTransitions": [{"state": "submitted", "timestamp": now}],
                # 流式进展：每个子任务开始/完成时立即追加一条，BFF 轮询增量推送给前端，
                # 让 20-30s 的等待期变成可见的逐条文字（不改变总时长，只改善体感）。
                "streamLog": [],
            },
        }
        self.store.put(task)
        if blocking:
            await self.execute(task, question, user_id)
            return self.store.get(task["id"]) or task
        snapshot = copy.deepcopy(task)
        background = asyncio.create_task(self.execute(task, question, user_id))
        self._background.add(background)
        background.add_done_callback(self._background.discard)
        return snapshot

    async def execute(self, task: dict[str, Any], question: str, user_id: str) -> None:
        task_id = task["id"]
        started = time.perf_counter()
        _set_state(task, "working")
        subtasks = task["metadata"]["subtasks"]
        stream_log: list[dict[str, Any]] = task["metadata"]["streamLog"]
        trace: list[dict[str, Any]] = []

        def push_stream(skill_id: str, phase: str, text: str) -> None:
            stream_log.append(
                {
                    "skill": skill_id,
                    "name": SUB_AGENT_META.get(skill_id, {}).get("name", skill_id),
                    "phase": phase,
                    "text": text[:160],
                    "timestamp": _now_iso(),
                }
            )

        async def run_sub(sub: dict[str, Any]) -> None:
            sub_started = time.perf_counter()
            sub["state"] = "working"
            skill_id = str(sub["skill"])
            role = SUB_AGENT_META.get(skill_id, {}).get("role", "")
            push_stream(skill_id, "start", f"开始{role}")
            try:
                result = await self._run_sub_agent(skill_id, question, user_id)
                sub["state"] = "completed"
                sub["summary"] = str(result.get("summary") or "")[:240]
                sub["data"] = result
                ok = True
            except Exception as exc:  # noqa: BLE001 - 子任务失败不能拖垮整轮
                sub["state"] = "failed"
                sub["summary"] = f"子智能体失败：{str(exc)[:120]}"
                sub["data"] = {"error": str(exc)[:200]}
                ok = False
            push_stream(
                skill_id,
                "completed" if ok else "failed",
                sub["summary"] if ok else sub["summary"][:160],
            )
            latency_ms = round((time.perf_counter() - sub_started) * 1000, 1)
            sub["latencyMs"] = latency_ms
            trace.append(
                {
                    "node": f"subagent.{skill_id}",
                    "ok": ok,
                    "latencyMs": latency_ms,
                    "detail": sub["summary"][:120],
                }
            )

        try:
            await asyncio.gather(*(run_sub(sub) for sub in subtasks))
            merged = self._aggregate(question, subtasks)
            artifact = {
                "artifactId": f"artifact-{uuid.uuid4().hex[:12]}",
                "name": "多智能体协同分析",
                "description": "三个子智能体的并行结论与聚合摘要（data part 为结构化结果）",
                "parts": [
                    {"kind": "data", "data": merged},
                    {
                        "kind": "text",
                        "text": self._format_report(question, subtasks, merged),
                    },
                ],
            }
            task["artifacts"] = [artifact]
            task["metadata"].update(
                {
                    "skill": TEAM_SKILL_ID,
                    "trace": trace,
                    "latencyMs": round((time.perf_counter() - started) * 1000, 1),
                    "provider": getattr(self.deps.llm, "provider", "unknown"),
                    "model": getattr(self.deps.llm, "model", ""),
                }
            )
            message = {
                "role": "agent",
                "messageId": f"msg-{uuid.uuid4().hex[:12]}",
                "contextId": task["contextId"],
                "taskId": task_id,
                "parts": [{"kind": "text", "text": merged["summary"]}],
            }
            task["history"].append(message)
            _set_state(task, "completed", message=message)
        except Exception as exc:  # noqa: BLE001 - 编排层失败落到 Task 状态
            task["metadata"].update({"error": str(exc)[:200], "trace": trace})
            _set_state(task, "failed")

    async def _run_sub_agent(
        self, skill_id: str, question: str, user_id: str
    ) -> dict[str, Any]:
        if skill_id == "student_analyst":
            return await self._student_analyst(question, user_id)
        if skill_id == "lesson_critic":
            return await self._lesson_critic(question)
        if skill_id == "resource_scout":
            return await self._resource_scout(question, user_id)
        raise ValueError(f"未知子智能体技能：{skill_id}")

    async def _student_analyst(self, question: str, user_id: str) -> dict[str, Any]:
        memory = self.deps.memory
        profile = await memory.get_profile(user_id) or ""
        items = await memory.search(
            ("user", user_id), query=question, limit=4, track=True
        )
        facts = [str(item.get("value", {}).get("text") or "") for item in items]
        facts = [item for item in facts if item]
        try:
            raw = await self.deps.llm.chat_json(
                "你是学情分析助手。基于教师画像与长期记忆，用中文输出 JSON："
                '{"summary":"一句话学情判断","constraints":["课堂/活动约束"],"evidence":["依据"]}。'
                "只使用给定材料，不要编造。",
                f"问题：{question}\n教师画像：{profile or '（无）'}\n记忆条目：\n"
                + ("\n".join(f"- {item}" for item in facts) or "（无）"),
                max_tokens=320,
                temperature=0.1,
            )
            result = {
                "summary": str(raw.get("summary") or "已读取教师画像与长期记忆")[:240],
                "constraints": [str(x) for x in (raw.get("constraints") or [])][:5],
                "evidence": [str(x) for x in (raw.get("evidence") or [])][:5],
                "profile": profile[:400],
                "memoryItems": facts[:4],
                "source": "llm",
            }
        except LlmError as exc:
            result = {
                "summary": "已读取教师画像与长期记忆（模型不可用，回退确定性整理）",
                "constraints": facts[:4],
                "evidence": [profile[:200]] if profile else [],
                "profile": profile[:400],
                "memoryItems": facts[:4],
                "source": "fallback",
                "error": str(exc)[:120],
            }
        return result

    async def _lesson_critic(self, question: str) -> dict[str, Any]:
        try:
            raw = await self.deps.llm.chat_json(
                "你是教研评审助手。针对教学设计类问题，用中文输出 JSON："
                '{"summary":"一句话评审结论","dimensions":[{"name":"维度","issue":"具体问题",'
                '"suggestion":"可执行建议"}],"checkpoints":["检查点"]}。覆盖目标、活动、评价、可操作性四方面。',
                f"教学问题：{question}",
                max_tokens=520,
                temperature=0.1,
            )
            dimensions = []
            for item in raw.get("dimensions") or []:
                if isinstance(item, dict) and item.get("name"):
                    dimensions.append(
                        {
                            "name": str(item["name"])[:40],
                            "issue": str(item.get("issue") or "")[:200],
                            "suggestion": str(item.get("suggestion") or "")[:200],
                        }
                    )
            result = {
                "summary": str(raw.get("summary") or "已完成教研要点评审")[:240],
                "dimensions": dimensions[:5],
                "checkpoints": [str(x) for x in (raw.get("checkpoints") or [])][:5],
                "source": "llm",
            }
        except LlmError as exc:
            result = {
                "summary": "已按通用教研清单给出检查点（模型不可用，回退规则评审）",
                "dimensions": [
                    {"name": "目标对齐", "issue": "目标需可观察", "suggestion": "写成可评价的行为目标"},
                    {"name": "活动设计", "issue": "活动需服务目标", "suggestion": "每个活动标注对应目标"},
                    {"name": "评价闭环", "issue": "需有形成性评价", "suggestion": "为每个目标配一条评价证据"},
                    {"name": "可操作性", "issue": "需明确时间与材料", "suggestion": "给出环节时长与所需材料"},
                ],
                "checkpoints": ["目标可评价", "活动有产出", "评价有证据"],
                "source": "fallback",
                "error": str(exc)[:120],
            }
        return result

    async def _resource_scout(self, question: str, user_id: str) -> dict[str, Any]:
        citations: list[dict[str, Any]] = []
        try:
            result = await self.deps.rag.search(
                type("RagSearchRequest", (), {"query": question, "baseIds": None, "topK": 3})()
            )
            for item in result.get("citations") or []:
                citations.append(
                    {
                        "documentName": str(item.get("documentName") or "教研资料"),
                        "snippet": str(item.get("snippet") or "")[:180],
                        "source": "rag",
                    }
                )
        except Exception as exc:  # noqa: BLE001 - 检索失败不阻塞协同
            citations.append({"error": str(exc)[:120], "source": "rag"})
        if self.deps.external_search is not None:
            try:
                external = await self.deps.external_search(question, 2)
                for item in external:
                    citations.append(
                        {
                            "documentName": str(item.get("documentName") or "外部教研资料"),
                            "snippet": str(item.get("snippet") or "")[:180],
                            "source": "mcp",
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                citations.append({"error": str(exc)[:120], "source": "mcp"})
        memory_items = await self.deps.memory.search(
            ("user", user_id), query=question, limit=2
        )
        for item in memory_items:
            text = str(item.get("value", {}).get("text") or "")
            if text:
                citations.append({"documentName": "用户长期记忆", "snippet": text[:180], "source": "memory"})
        return {
            "summary": f"检索到 {len(citations)} 条可用依据" if citations else "未检索到额外依据，请基于通用教学法作答",
            "citations": citations[:6],
            "source": "retrieval",
        }

    @staticmethod
    def _aggregate(question: str, subtasks: list[dict[str, Any]]) -> dict[str, Any]:
        data = {str(sub["skill"]): sub.get("data") or {} for sub in subtasks}
        analyst = data.get("student_analyst") or {}
        critic = data.get("lesson_critic") or {}
        scout = data.get("resource_scout") or {}
        parts = [
            f"问题：{question}",
            "【学情】" + str(analyst.get("summary") or "—"),
            "【评审】" + str(critic.get("summary") or "—"),
            "【依据】" + str(scout.get("summary") or "—"),
        ]
        constraints = analyst.get("constraints") or []
        if constraints:
            parts.append("约束：" + "；".join(str(x) for x in constraints[:3]))
        for dimension in critic.get("dimensions") or []:
            suggestion = str(dimension.get("suggestion") or "")
            if suggestion:
                parts.append(f"- {dimension.get('name')}：{suggestion}")
        for citation in scout.get("citations") or []:
            if citation.get("snippet"):
                parts.append(
                    f"- 依据[{citation.get('source')}·{citation.get('documentName') or '资料'}]："
                    f"{citation['snippet']}"
                )
        summary = "\n".join(parts)
        return {
            "summary": summary[:2200],
            "subagents": data,
            "context": summary[:2200],
        }

    @staticmethod
    def _format_report(
        question: str, subtasks: list[dict[str, Any]], merged: dict[str, Any]
    ) -> str:
        lines = [f"# 多智能体协同分析：{question[:80]}", ""]
        for sub in subtasks:
            meta = SUB_AGENT_META[str(sub["skill"])]
            lines.append(
                f"## {meta['name']}（{sub['state']}，{sub.get('latencyMs', 0)}ms）"
            )
            lines.append(f"- 职责：{meta['role']}")
            lines.append(f"- 结论：{sub.get('summary') or '—'}")
            lines.append("")
        lines.append("## 聚合上下文")
        lines.append(str(merged.get("context") or "")[:1600])
        return "\n".join(lines)


def create_team_orchestrator(
    deps: TeamDeps, store: TaskStore | None = None
) -> TeamOrchestrator:
    return TeamOrchestrator(deps=deps, store=store)
