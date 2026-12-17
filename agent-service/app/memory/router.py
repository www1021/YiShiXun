from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request

from .extract import extract_memory_candidates
from .models import MemoryExtractRequest, MemorySearchRequest, RememberRequest
from .store import MemoryStore, MemoryStoreError

router = APIRouter(prefix="/agent/memory", tags=["memory"])


def _memory(request: Request) -> MemoryStore:
    memory = getattr(request.app.state, "memory", None)
    if memory is None:
        raise HTTPException(status_code=503, detail="memory store is not configured")
    return memory


@router.post("/remember")
async def remember(request: Request, payload: RememberRequest) -> dict[str, Any]:
    memory = _memory(request)
    try:
        return await memory.remember(
            payload.namespace,
            text=payload.text,
            kind=payload.kind,
            confidence=payload.confidence,
            source=payload.source,
            metadata=payload.metadata,
        )
    except MemoryStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/search")
async def search(request: Request, payload: MemorySearchRequest) -> dict[str, Any]:
    memory = _memory(request)
    try:
        items = await memory.search(
            payload.namespace,
            query=payload.query,
            limit=payload.limit,
            exact=payload.exact,
        )
        return {"items": items}
    except MemoryStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/extract")
async def extract(request: Request, payload: MemoryExtractRequest) -> dict[str, Any]:
    memory = _memory(request)
    llm = request.app.state.memory_llm
    try:
        candidates = await extract_memory_candidates(
            llm, text=payload.text, kind=payload.kind, max_items=payload.maxItems
        )
        stored: list[dict[str, Any]] = []
        skipped = 0
        for candidate in candidates:
            result = await memory.remember(
                payload.namespace,
                text=candidate["text"],
                kind=candidate["kind"],
                confidence=candidate["confidence"],
                source=payload.source,
                metadata={"extractor": "llm"},
            )
            if result.get("stored"):
                stored.append(result)
            else:
                skipped += 1
        return {"candidates": len(candidates), "stored": stored, "skipped": skipped}
    except MemoryStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/items")
async def list_items(
    request: Request,
    namespace: Annotated[list[str], Query()],
    limit: int = 50,
    exact: bool = True,
) -> dict[str, Any]:
    memory = _memory(request)
    try:
        items = await memory.list_memories(namespace, limit=limit, exact=exact)
        return {"items": items}
    except MemoryStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/all")
async def list_all(request: Request, limit: int = 200) -> dict[str, Any]:
    memory = _memory(request)
    items = await memory.list_all(limit=limit)
    return {"items": items}


@router.get("/stats")
async def stats(request: Request) -> dict[str, Any]:
    memory = _memory(request)
    return await memory.stats()


@router.delete("/items/{key}")
async def delete_item(
    request: Request,
    key: str,
    namespace: Annotated[list[str], Query()],
) -> dict[str, Any]:
    memory = _memory(request)
    try:
        removed = await memory.delete(namespace, key)
        return {"deleted": removed, "key": key}
    except MemoryStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/namespaces")
async def clear_namespace(
    request: Request,
    namespace: Annotated[list[str], Query()],
    exact: bool = True,
) -> dict[str, Any]:
    memory = _memory(request)
    try:
        removed = await memory.clear_namespace(namespace, exact=exact)
        return {"removed": removed}
    except MemoryStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
