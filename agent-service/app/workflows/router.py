from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from ..graphs.lesson_workflow import build_initial_state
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


def _initial(payload: LessonDraftRequest) -> dict[str, Any]:
    return build_initial_state(
        payload.input.model_dump(),
        max_revisions=payload.maxRevisions,
        quality_threshold=payload.qualityThreshold,
    )


def _merge_update(merged: dict[str, Any], update: dict[str, Any]) -> None:
    for key, value in update.items():
        if key in _LIST_FIELDS and isinstance(value, list):
            merged[key] = [*list(merged.get(key) or []), *value]
        else:
            merged[key] = value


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
        result = await graph.ainvoke(_initial(payload))
        latency = round((time.perf_counter() - started) * 1000, 1)
        response = {
            "draft": result.get("draft") or {},
            "draftSource": result.get("draftSource") or "unknown",
            "critique": result.get("critique") or {},
            "critiques": result.get("critiques") or [],
            "knowledge": result.get("knowledge") or [],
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
    initial = _initial(payload)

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
                        yield _sse("step", {"node": node, "keys": sorted(update.keys())})
                final = {
                    "draft": merged.get("draft") or {},
                    "draftSource": merged.get("draftSource") or "unknown",
                    "critique": merged.get("critique") or {},
                    "critiques": merged.get("critiques") or [],
                    "knowledge": merged.get("knowledge") or [],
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
