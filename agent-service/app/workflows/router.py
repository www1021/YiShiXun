from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from ..graphs.lesson_workflow import build_initial_state
from ..identity import resolve_user_id
from ..observability import observe_span
from .models import LessonDraftRequest

router = APIRouter(prefix="/agent/lesson", tags=["lesson-workflow"])

_LIST_FIELDS = ("trace", "critiques")


def _graph(request: Request):
    graph = getattr(request.app.state, "lesson_workflow", None)
    if graph is None:
        raise HTTPException(status_code=503, detail="lesson workflow is not configured")
    return graph


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _initial(payload: LessonDraftRequest, user_id: str) -> dict[str, Any]:
    if payload.mode == "refine" and not isinstance(payload.currentDraft, dict):
        raise HTTPException(status_code=422, detail="refine 模式需要提供 currentDraft")
    return build_initial_state(
        payload.input.model_dump(),
        max_revisions=payload.maxRevisions,
        quality_threshold=payload.qualityThreshold,
        mode=payload.mode,
        current_draft=payload.currentDraft,
        user_id=user_id,
    )


def _merge_update(merged: dict[str, Any], update: dict[str, Any]) -> None:
    for key, value in update.items():
        if key in _LIST_FIELDS and isinstance(value, list):
            merged[key] = [*list(merged.get(key) or []), *value]
        else:
            merged[key] = value


def _step_payload(node: str, update: dict[str, Any], merged: dict[str, Any]) -> dict[str, Any]:
    """把节点输出压缩成进度事件，供 BFF 转成面向用户的可解释进度。"""
    payload: dict[str, Any] = {"node": node, "keys": sorted(update.keys())}
    trace_entries = update.get("trace")
    if isinstance(trace_entries, list) and trace_entries and isinstance(trace_entries[-1], dict):
        last = trace_entries[-1]
        if "ok" in last:
            payload["ok"] = last.get("ok")
        if isinstance(last.get("latencyMs"), (int, float)):
            payload["latencyMs"] = last.get("latencyMs")
        if last.get("detail"):
            payload["detail"] = str(last.get("detail"))[:200]
    if node == "retrieve":
        knowledge = merged.get("knowledge") or []
        payload["hits"] = len(knowledge)
        payload["externalHits"] = sum(
            1 for item in knowledge if isinstance(item, dict) and item.get("source") == "mcp"
        )
        payload["memories"] = len(merged.get("memories") or [])
    elif node == "draft":
        payload["sections"] = len((update.get("draft") or {}).get("sections") or [])
    elif node == "critic":
        critique = update.get("critique") or {}
        payload["round"] = critique.get("round")
        payload["score"] = critique.get("overallScore")
        payload["issues"] = len(critique.get("issues") or [])
        payload["suggestions"] = len(critique.get("suggestions") or [])
    elif node == "revise":
        payload["round"] = update.get("revisionCount")
        if "lastRevisionChanged" in update:
            payload["changed"] = bool(update.get("lastRevisionChanged"))
    elif node == "finalize":
        critique = merged.get("critique") or {}
        payload["score"] = critique.get("overallScore")
        payload["revisionCount"] = int(merged.get("revisionCount") or 0)
        payload["stoppedBy"] = merged.get("stoppedBy") or update.get("stoppedBy")
    return payload


@router.post("/draft")
async def lesson_draft(request: Request, payload: LessonDraftRequest) -> dict[str, Any]:
    graph = _graph(request)
    llm = getattr(request.app.state, "lesson_llm", None)
    async with observe_span(
        "lesson.workflow",
        input=payload.input.model_dump(),
        metadata={
            "maxRevisions": payload.maxRevisions,
            "qualityThreshold": payload.qualityThreshold,
        },
    ) as observation:
        started = time.perf_counter()
        result = await graph.ainvoke(_initial(payload, resolve_user_id(request)))
        latency = round((time.perf_counter() - started) * 1000, 1)
        response = {
            "mode": result.get("mode") or "generate",
            "draft": result.get("draft") or {},
            "draftSource": result.get("draftSource") or "unknown",
            "critique": result.get("critique") or {},
            "critiques": result.get("critiques") or [],
            "knowledge": result.get("knowledge") or [],
            "memories": result.get("memories") or [],
            "userProfile": result.get("userProfile") or "",
            "revisionCount": int(result.get("revisionCount") or 0),
            "stoppedBy": result.get("stoppedBy") or "completed",
            "trace": result.get("trace") or [],
            "provider": getattr(llm, "provider", "unknown"),
            "model": getattr(llm, "model", ""),
            "latencyMs": latency,
        }
        observation.update(
            output={
                "draftSource": response["draftSource"],
                "criticScore": (response["critique"] or {}).get("overallScore"),
                "revisionCount": response["revisionCount"],
                "stoppedBy": response["stoppedBy"],
                "latencyMs": latency,
                "nodes": [step.get("node") for step in response["trace"]],
            }
        )
        return response


@router.post("/draft/stream")
async def lesson_draft_stream(request: Request, payload: LessonDraftRequest) -> StreamingResponse:
    graph = _graph(request)
    llm = getattr(request.app.state, "lesson_llm", None)
    initial = _initial(payload, resolve_user_id(request))

    async def event_stream() -> AsyncIterator[str]:
        merged = dict(initial)
        started = time.perf_counter()
        async with observe_span(
            "lesson.workflow.stream",
            input=payload.input.model_dump(),
            metadata={
                "maxRevisions": payload.maxRevisions,
                "qualityThreshold": payload.qualityThreshold,
            },
        ) as observation:
            try:
                async for chunk in graph.astream(initial, stream_mode="updates"):
                    if not isinstance(chunk, dict):
                        continue
                    for node, update in chunk.items():
                        if not isinstance(update, dict):
                            continue
                        _merge_update(merged, update)
                        yield _sse("step", _step_payload(node, update, merged))
                final = {
                    "mode": merged.get("mode") or "generate",
                    "draft": merged.get("draft") or {},
                    "draftSource": merged.get("draftSource") or "unknown",
                    "critique": merged.get("critique") or {},
                    "critiques": merged.get("critiques") or [],
                    "knowledge": merged.get("knowledge") or [],
                    "memories": merged.get("memories") or [],
                    "userProfile": merged.get("userProfile") or "",
                    "revisionCount": int(merged.get("revisionCount") or 0),
                    "stoppedBy": merged.get("stoppedBy") or "completed",
                    "trace": merged.get("trace") or [],
                    "provider": getattr(llm, "provider", "unknown"),
                    "model": getattr(llm, "model", ""),
                    "latencyMs": round((time.perf_counter() - started) * 1000, 1),
                }
                observation.update(
                    output={
                        "draftSource": final["draftSource"],
                        "criticScore": (final["critique"] or {}).get("overallScore"),
                        "revisionCount": final["revisionCount"],
                        "stoppedBy": final["stoppedBy"],
                        "latencyMs": final["latencyMs"],
                        "nodes": [step.get("node") for step in final["trace"]],
                    }
                )
                yield _sse("done", final)
            except Exception as exc:  # noqa: BLE001 - surface as SSE error event
                observation.update(level="ERROR", status_message=str(exc)[:300])
                yield _sse("error", {"message": str(exc)})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"cache-control": "no-cache", "x-accel-buffering": "no"},
    )
