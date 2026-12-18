"""Persistent LangGraph classroom thread (human-in-the-loop waiting for teacher input)."""

from __future__ import annotations

import asyncio
import operator
import time
import uuid
from typing import Annotated, Any, TypedDict

import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import START, StateGraph
from langgraph.types import Command, interrupt

from ..config import Settings
from ..identity import DEFAULT_USER_ID, student_type_namespace, user_namespace
from ..llm.ollama_chat import ChatJsonClient, LlmError, OllamaChatClient
from ..observability import observe_span, resolve_prompt
from ..memory.checkpoint import open_checkpointer
from ..memory.extract import memory_candidates_from_reactions
from ..memory.store import MemoryStore, MemoryStoreError
from ..rag.models import RagSearchRequest
from .classroom_turn import ExternalSearchFn, RagSearchFn, build_turn_graph
from ..agents.models import ClassroomControlRequest, ClassroomSessionRequest, ClassroomTurnRequest
from ..agents.prompts import SUMMARY_SYSTEM, build_summary_prompt

MAX_STEER_DIRECTIVES = 5
MAX_STEER_INSTRUCTION_LENGTH = 200
THREAD_RECURSION_LIMIT = 20
DEFAULT_CONTROL: dict[str, Any] = {"mode": "running", "directives": []}


class ClassroomAgentError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class ThreadState(TypedDict, total=False):
    sessionId: str
    userId: str
    control: dict[str, Any]
    turnCount: int
    pending: dict[str, Any]
    lastResult: dict[str, Any]
    sessionSummary: str
    summarizedTurnCount: int
    history: Annotated[list[dict[str, Any]], operator.add]


def normalize_control(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {"mode": "running", "directives": []}
    mode = "paused" if value.get("mode") == "paused" else "running"
    directives: list[dict[str, Any]] = []
    for item in value.get("directives") or []:
        if not isinstance(item, dict):
            continue
        instruction = item.get("instruction")
        if not isinstance(instruction, str) or not instruction.strip():
            continue
        directives.append(
            {
                "id": str(item.get("id") or f"steer_{uuid.uuid4().hex[:8]}"),
                "instruction": instruction.strip()[:MAX_STEER_INSTRUCTION_LENGTH],
                "createdAt": int(item.get("createdAt") or 0),
            }
        )
    control: dict[str, Any] = {"mode": mode, "directives": directives[:MAX_STEER_DIRECTIVES]}
    if mode == "paused" and value.get("pausedAt"):
        control["pausedAt"] = value["pausedAt"]
    return control


async def _load_student_memories(
    memory: MemoryStore | None,
    *,
    user_id: str,
    students: list[dict[str, Any]],
    query: str,
    top_k: int,
) -> dict[str, list[str]]:
    if memory is None or not query.strip():
        return {}
    result: dict[str, list[str]] = {}
    student_types = {
        str(student.get("type")).strip()
        for student in students
        if isinstance(student, dict) and student.get("type")
    }
    for student_type in sorted(student_types):
        namespaces: list[tuple[str, ...]] = [
            student_type_namespace(user_id, student_type)
        ]
        if user_id == DEFAULT_USER_ID:
            # 兼容旧数据：default 用户的早期记忆存在 ("student_type", <type>)
            namespaces.append(("student_type", student_type))
        notes: list[str] = []
        for namespace in namespaces:
            try:
                items = await memory.search(namespace, query=query, limit=top_k)
            except MemoryStoreError:
                continue
            for item in items:
                text = str(item["value"].get("text") or "").strip()
                if text and text not in notes:
                    notes.append(text)
        if notes:
            result[student_type] = notes[:top_k]
    return result


async def _remember_reactions(
    memory: MemoryStore | None,
    *,
    user_id: str,
    session_id: str,
    topic: str,
    reactions: list[dict[str, Any]],
) -> dict[str, int]:
    writes = {"stored": 0, "reinforced": 0, "failed": 0}
    if memory is None:
        return writes
    candidates = memory_candidates_from_reactions(
        session_id=session_id, topic=topic, reactions=reactions, user_id=user_id
    )
    for candidate in candidates:
        try:
            result = await memory.remember(
                candidate["namespace"],
                text=candidate["text"],
                kind=candidate["kind"],
                confidence=candidate["confidence"],
                source="classroom",
                metadata=candidate["metadata"],
            )
            if result.get("stored"):
                writes["stored"] += 1
            else:
                writes["reinforced"] += 1
        except MemoryStoreError:
            writes["failed"] += 1
    return writes


async def _summarize_session(
    llm: ChatJsonClient | None,
    previous_summary: str,
    history: list[dict[str, Any]],
    max_chars: int = 400,
) -> str | None:
    if llm is None:
        return None
    try:
        raw = await llm.chat_json(
            resolve_prompt("summary", SUMMARY_SYSTEM),
            build_summary_prompt(previous_summary, history),
            max_tokens=360,
            temperature=0.2,
        )
    except LlmError:
        return None
    summary = str(raw.get("summary") or "").strip()
    return summary[:max_chars] if len(summary) >= 8 else None


def _fallback_summary(previous_summary: str, history: list[dict[str, Any]], max_chars: int = 400) -> str:
    parts = [previous_summary] if previous_summary else []
    for entry in history[-4:]:
        text = str(entry.get("teacherText") or "").strip()
        reactions = str(entry.get("reactionSummary") or "").strip()
        if text:
            parts.append(f"第{entry.get('turn')}轮：{text[:40]}" + (f" → {reactions[:50]}" if reactions else ""))
    return "；".join(part for part in parts if part)[:max_chars]


def build_thread_graph(
    turn_graph,
    checkpointer: AsyncSqliteSaver,
    *,
    llm: ChatJsonClient | None = None,
    memory: MemoryStore | None = None,
    summarize_interval: int = 4,
    memory_top_k: int = 5,
):
    async def wait_for_teacher(state: ThreadState) -> dict[str, Any]:
        payload = interrupt(
            {
                "type": "awaiting_teacher",
                "sessionId": state.get("sessionId"),
                "turnCount": state.get("turnCount", 0),
            }
        )
        return {"pending": payload if isinstance(payload, dict) else {}}

    async def run_turn(state: ThreadState) -> dict[str, Any]:
        pending = state.get("pending") or {}
        session_id = str(state.get("sessionId") or pending.get("sessionId") or "")
        control = normalize_control(pending.get("control") or state.get("control"))
        state_summary = pending.get("state") or {}
        students = [
            student
            for student in (state_summary.get("students") or [])
            if isinstance(student, dict) and student.get("id")
        ]
        action = pending.get("action") or {}
        topic = str(state_summary.get("topic") or "")
        teacher_text = str(pending.get("teacherText") or "")
        user_id = str(pending.get("userId") or state.get("userId") or DEFAULT_USER_ID)
        memory_query = " ".join(
            part
            for part in [
                topic,
                str(action.get("contentFocus") or ""),
                " ".join(str(item) for item in (action.get("topicKeywords") or [])),
                teacher_text[:60],
            ]
            if part
        )[:120]
        student_memories = await _load_student_memories(
            memory, user_id=user_id, students=students, query=memory_query, top_k=memory_top_k
        )
        teacher_memories: list[str] = []
        user_profile = ""
        if memory is not None and memory_query:
            try:
                if await memory.is_enabled(user_id):
                    found = await memory.search(
                        user_namespace(user_id),
                        query=memory_query,
                        limit=4,
                        kinds=("preference", "fact", "note"),
                        track=True,
                    )
                    teacher_memories = [
                        str(item["value"].get("text") or "").strip()
                        for item in found
                        if item["value"].get("text")
                    ]
                    profile = await memory.get_profile(user_id)
                    user_profile = str(profile.get("content") or "") if profile else ""
            except MemoryStoreError:
                pass
        turn_input = {
            "sessionId": session_id,
            "turnId": f"turn_{uuid.uuid4().hex[:8]}",
            "teacherText": teacher_text,
            "action": action,
            "stateSummary": state_summary,
            "control": control,
            "targetStudentId": pending.get("targetStudentId"),
            "sessionSummary": state.get("sessionSummary") or "",
            "studentMemories": student_memories,
            "userMemories": teacher_memories,
            "userProfile": user_profile,
        }
        started = time.perf_counter()
        result = await turn_graph.ainvoke(turn_input)
        latency = round((time.perf_counter() - started) * 1000, 1)
        trace = list(result.get("trace") or [])
        plan = {**(result.get("plan") or {}), "trace": trace}
        reactions = list(result.get("reactions") or [])
        student_by_id = {
            str(student.get("id")): student
            for student in students
            if isinstance(student, dict) and student.get("id")
        }
        memory_refs: list[dict[str, Any]] = []
        for reaction in reactions:
            student_id = str(reaction.get("studentId") or "")
            student = student_by_id.get(student_id)
            if student is None:
                continue
            notes = student_memories.get(str(student.get("type") or ""), [])
            if not notes:
                continue
            memory_refs.append(
                {
                    "studentId": student_id,
                    "studentName": str(
                        student.get("name") or reaction.get("studentName") or ""
                    ),
                    "studentType": str(student.get("type") or ""),
                    "memories": notes[:3],
                }
            )
        memory_writes = await _remember_reactions(
            memory, user_id=user_id, session_id=session_id, topic=topic, reactions=reactions
        )
        turn_no = int(state.get("turnCount") or 0) + 1
        reaction_summary = "；".join(
            f"{reaction.get('studentName')}({reaction.get('answerQuality')}): "
            f"{str(reaction.get('content') or '')[:40]}"
            for reaction in reactions
        )[:200]
        history_entry = {
            "turn": turn_no,
            "teacherText": teacher_text[:120],
            "responderIds": list(plan.get("responderIds") or []),
            "reactionCount": len(reactions),
            "reactionSummary": reaction_summary,
            "latencyMs": latency,
        }
        previous_history = list(state.get("history") or [])
        all_history = [*previous_history, history_entry]
        summary = state.get("sessionSummary") or ""
        summarized_turn = int(state.get("summarizedTurnCount") or 0)
        if (
            summarize_interval > 0
            and turn_no % summarize_interval == 0
            and turn_no > summarized_turn
        ):
            summary = (
                await _summarize_session(llm, summary, all_history)
                or _fallback_summary(summary, all_history)
            )
            summarized_turn = turn_no
        last_result = {
            "status": "completed",
            "plan": plan,
            "reactions": reactions,
            "observerTips": list(result.get("observerTips") or []),
            "trace": trace,
            "latencyMs": latency,
            "memoryWrites": memory_writes,
            "memoryRefs": memory_refs,
            "userMemoryRefs": teacher_memories,
            "sessionSummary": summary,
        }
        return {
            "control": control,
            "turnCount": turn_no,
            "lastResult": last_result,
            "sessionSummary": summary,
            "summarizedTurnCount": summarized_turn,
            "history": [history_entry],
        }

    builder = StateGraph(ThreadState)
    builder.add_node("wait_for_teacher", wait_for_teacher)
    builder.add_node("run_turn", run_turn)
    builder.add_edge(START, "wait_for_teacher")
    builder.add_edge("wait_for_teacher", "run_turn")
    builder.add_edge("run_turn", "wait_for_teacher")
    return builder.compile(checkpointer=checkpointer)


class ClassroomAgentRuntime:
    def __init__(
        self,
        *,
        settings: Settings,
        llm: ChatJsonClient,
        search: RagSearchFn | None,
        checkpointer: AsyncSqliteSaver,
        connection: aiosqlite.Connection | None = None,
        memory: MemoryStore | None = None,
        external_search: ExternalSearchFn | None = None,
    ) -> None:
        self.settings = settings
        self.llm = llm
        self.search = search
        self.memory = memory
        self._connection = connection
        self._turn_graph = build_turn_graph(llm=llm, search=search, external_search=external_search)
        self._graph = build_thread_graph(
            self._turn_graph,
            checkpointer,
            llm=llm,
            memory=memory,
            summarize_interval=settings.agent_summary_turn_interval,
            memory_top_k=settings.agent_memory_top_k,
        )
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, session_id: str) -> asyncio.Lock:
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    @staticmethod
    def _config(session_id: str) -> dict[str, Any]:
        return {
            "configurable": {"thread_id": session_id},
            "recursion_limit": THREAD_RECURSION_LIMIT,
        }

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    async def _values(self, session_id: str) -> dict[str, Any]:
        snapshot = await self._graph.aget_state(self._config(session_id))
        return dict(snapshot.values or {})

    async def _ensure_thread(self, session_id: str, control: dict[str, Any] | None = None) -> None:
        if await self._values(session_id):
            return
        initial = {
            "sessionId": session_id,
            "control": normalize_control(control),
            "turnCount": 0,
        }
        await self._graph.ainvoke(initial, self._config(session_id))

    async def start_session(self, request: ClassroomSessionRequest) -> dict[str, Any]:
        session_id = request.sessionId.strip()
        if not session_id:
            raise ClassroomAgentError("sessionId is required", 400)
        async with self._lock(session_id):
            await self._ensure_thread(session_id, request.control)
            values = await self._values(session_id)
            return {
                "sessionId": session_id,
                "status": "waiting_for_teacher",
                "turnCount": int(values.get("turnCount") or 0),
                "control": normalize_control(values.get("control")),
            }

    async def run_turn(
        self, request: ClassroomTurnRequest, *, user_id: str = DEFAULT_USER_ID
    ) -> dict[str, Any]:
        session_id = request.sessionId.strip()
        if not session_id:
            raise ClassroomAgentError("sessionId is required", 400)
        async with self._lock(session_id):
            await self._ensure_thread(session_id, request.control)
            values = await self._values(session_id)
            stored_control = values.get("control")
            control = normalize_control(
                stored_control if stored_control is not None else request.control
            )
            if control["mode"] == "paused":
                return {
                    "sessionId": session_id,
                    "status": "paused",
                    "reason": "classroom_paused",
                    "plan": None,
                    "reactions": [],
                    "observerTips": [],
                    "trace": [],
                    "userMemoryRefs": [],
                    "turnCount": int(values.get("turnCount") or 0),
                    "latencyMs": 0.0,
                }
            async with observe_span(
                "classroom.turn",
                input={
                    "sessionId": session_id,
                    "teacherText": request.teacherText,
                    "action": request.action or {},
                    "targetStudentId": request.targetStudentId,
                },
                metadata={
                    "runtime": "langgraph",
                    "threadId": session_id,
                    "controlMode": control["mode"],
                },
            ) as observation:
                started = time.perf_counter()
                payload = {
                    "sessionId": session_id,
                    "userId": user_id,
                    "teacherText": request.teacherText,
                    "action": request.action or {},
                    "state": request.state or {},
                    "control": control,
                    "targetStudentId": request.targetStudentId,
                }
                await self._graph.ainvoke(Command(resume=payload), self._config(session_id))
                after = await self._values(session_id)
                last = after.get("lastResult") or {}
                result = {
                    "sessionId": session_id,
                    "status": last.get("status", "completed"),
                    "reason": None,
                    "plan": last.get("plan") or {},
                    "reactions": last.get("reactions") or [],
                    "observerTips": last.get("observerTips") or [],
                    "trace": last.get("trace") or [],
                    "memoryRefs": last.get("memoryRefs") or [],
                    "userMemoryRefs": last.get("userMemoryRefs") or [],
                    "turnCount": int(after.get("turnCount") or 0),
                    "latencyMs": round((time.perf_counter() - started) * 1000, 1),
                }
                observation.update(
                    output={
                        "status": result["status"],
                        "responderIds": (result["plan"] or {}).get("responderIds") or [],
                        "reactions": [
                            {
                                "studentName": reaction.get("studentName"),
                                "answerQuality": reaction.get("answerQuality"),
                                "generationMode": reaction.get("generationMode"),
                            }
                            for reaction in result["reactions"]
                        ],
                        "turnCount": result["turnCount"],
                        "latencyMs": result["latencyMs"],
                    }
                )
                return result

    async def control(self, request: ClassroomControlRequest) -> dict[str, Any]:
        session_id = request.sessionId.strip()
        if not session_id:
            raise ClassroomAgentError("sessionId is required", 400)
        async with self._lock(session_id):
            await self._ensure_thread(session_id)
            values = await self._values(session_id)
            control = normalize_control(values.get("control"))
            now = int(time.time() * 1000)
            if request.action == "pause":
                if control["mode"] != "paused":
                    control = {**control, "mode": "paused", "pausedAt": now}
            elif request.action == "resume":
                control = {"mode": "running", "directives": control.get("directives", [])}
            elif request.action == "steer":
                instruction = (request.instruction or "").strip()
                if not instruction:
                    raise ClassroomAgentError("调控指令不能为空。", 400)
                if len(instruction) > MAX_STEER_INSTRUCTION_LENGTH:
                    raise ClassroomAgentError(
                        f"调控指令不能超过 {MAX_STEER_INSTRUCTION_LENGTH} 字，请精简后再试。", 400
                    )
                directives = list(control.get("directives") or [])
                if len(directives) >= MAX_STEER_DIRECTIVES:
                    raise ClassroomAgentError(
                        f"最多保留 {MAX_STEER_DIRECTIVES} 条调控指令，请先清除部分指令或重置。", 400
                    )
                directives.append(
                    {
                        "id": f"steer_{uuid.uuid4().hex[:8]}",
                        "instruction": instruction,
                        "createdAt": now,
                    }
                )
                control = {**control, "directives": directives}
            elif request.action == "clear_steer":
                control = {**control, "directives": []}
            else:
                raise ClassroomAgentError("不支持的课堂控制操作。", 400)
            await self._graph.aupdate_state(self._config(session_id), {"control": control})
            return {
                "sessionId": session_id,
                "control": control,
                "turnCount": int(values.get("turnCount") or 0),
            }

    async def get_state(self, session_id: str) -> dict[str, Any]:
        values = await self._values(session_id)
        return {
            "sessionId": session_id,
            "control": normalize_control(values.get("control")),
            "turnCount": int(values.get("turnCount") or 0),
            "history": list(values.get("history") or []),
            "sessionSummary": values.get("sessionSummary") or "",
            "lastResult": values.get("lastResult") or None,
        }


async def create_classroom_runtime(
    settings: Settings,
    rag_service=None,
    memory: MemoryStore | None = None,
    search: RagSearchFn | None = None,
    external_search: ExternalSearchFn | None = None,
) -> ClassroomAgentRuntime:
    llm = OllamaChatClient(
        base_url=settings.ollama_root,
        model=settings.ollama_model,
        timeout_s=settings.agent_classroom_llm_timeout_s,
    )
    if search is None and rag_service is not None:

        async def search_rag(query: str, base_ids: list[str], top_k: int) -> list[dict[str, Any]]:
            result = await rag_service.search(
                RagSearchRequest(query=query, baseIds=base_ids, topK=top_k)
            )
            return [
                {
                    "documentName": citation.get("documentName"),
                    "headingPath": citation.get("headingPath"),
                    "snippet": citation.get("snippet"),
                    "score": citation.get("score"),
                }
                for citation in result.get("citations", [])
            ]

        search = search_rag

    settings.agent_data_dir.mkdir(parents=True, exist_ok=True)
    connection, checkpointer = await open_checkpointer(settings.runtime_db_path)
    return ClassroomAgentRuntime(
        settings=settings,
        llm=llm,
        search=search,
        checkpointer=checkpointer,
        connection=connection,
        memory=memory,
        external_search=external_search,
    )
