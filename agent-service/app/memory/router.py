from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request

from ..identity import namespace_owned_by, resolve_user_id, user_namespace
from .extract import (
    USER_MEMORY_KINDS,
    build_user_profile,
    extract_memory_candidates,
    infer_user_memory_kind,
    parse_remember_command,
    summarize_memories_deterministic,
)
from .models import (
    MemoryExtractRequest,
    MemoryIngestRequest,
    MemoryProfileRefreshRequest,
    MemoryProfileRequest,
    MemorySearchRequest,
    MemorySettingsRequest,
    MemoryUpdateRequest,
    RememberRequest,
)
from .store import MemoryStore, MemoryStoreError

router = APIRouter(prefix="/agent/memory", tags=["memory"])


def _memory(request: Request) -> MemoryStore:
    memory = getattr(request.app.state, "memory", None)
    if memory is None:
        raise HTTPException(status_code=503, detail="memory store is not configured")
    return memory


def _ensure_owned(namespace: list[str], user_id: str) -> None:
    """命名空间必须属于当前用户，防止跨用户读写/删除记忆。"""
    labels = [str(label).strip() for label in namespace]
    if not labels or any(not label for label in labels):
        raise HTTPException(status_code=400, detail="缺少记忆命名空间。")
    if labels[0] == "user" and len(labels) != 2:
        raise HTTPException(status_code=400, detail="用户记忆命名空间格式应为 user/<userId>。")
    if not namespace_owned_by(labels, user_id):
        raise HTTPException(status_code=403, detail="无权访问其他用户的记忆。")


async def _profile_payload(memory: MemoryStore, user_id: str) -> dict[str, Any]:
    enabled = await memory.is_enabled(user_id)
    profile = await memory.get_profile(user_id)
    if profile and profile.get("content"):
        return {"enabled": enabled, **profile, "exists": True}
    items = await memory.list_memories(user_namespace(user_id), limit=50)
    derived = summarize_memories_deterministic(items)
    return {
        "enabled": enabled,
        "content": derived,
        "source": "derived" if derived else "empty",
        "updatedAt": 0,
        "exists": False,
    }


@router.get("/settings")
async def get_settings(request: Request) -> dict[str, Any]:
    memory = _memory(request)
    return {"enabled": await memory.is_enabled(resolve_user_id(request))}


@router.put("/settings")
async def put_settings(request: Request, payload: MemorySettingsRequest) -> dict[str, Any]:
    memory = _memory(request)
    enabled = await memory.set_enabled(payload.enabled, resolve_user_id(request))
    return {"enabled": enabled}


@router.post("/remember")
async def remember(request: Request, payload: RememberRequest) -> dict[str, Any]:
    memory = _memory(request)
    _ensure_owned(payload.namespace, resolve_user_id(request))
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
    user_id = resolve_user_id(request)
    _ensure_owned(payload.namespace, user_id)
    try:
        items = await memory.search(
            payload.namespace,
            query=payload.query,
            limit=payload.limit,
            exact=payload.exact,
            kinds=payload.kinds,
            track=payload.track,
        )
        return {"items": items, "enabled": await memory.is_enabled(user_id)}
    except MemoryStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/ingest")
async def ingest(request: Request, payload: MemoryIngestRequest) -> dict[str, Any]:
    """解析并保存「记住…」显式指令（确定性解析，不调用 LLM）。"""
    memory = _memory(request)
    user_id = resolve_user_id(request)
    namespace = payload.namespace or list(user_namespace(user_id))
    _ensure_owned(namespace, user_id)
    enabled = await memory.is_enabled(user_id)
    parts = parse_remember_command(payload.text)
    if not parts:
        return {"explicit": False, "enabled": enabled, "saved": [], "stored": 0, "skipped": 0}
    if not enabled:
        return {
            "explicit": True,
            "enabled": False,
            "disabled": True,
            "saved": [],
            "stored": 0,
            "skipped": len(parts),
        }
    saved: list[dict[str, Any]] = []
    stored = 0
    skipped = 0
    try:
        for part in parts:
            kind = infer_user_memory_kind(part)
            result = await memory.remember(
                namespace,
                text=part,
                kind=kind,
                confidence=0.85,
                source=payload.source,
                metadata={"explicit": True},
            )
            if result.get("stored"):
                stored += 1
                saved.append(
                    {"key": result.get("key"), "text": part, "kind": kind, "duplicate": False}
                )
            elif result.get("reason") == "duplicate":
                saved.append(
                    {"key": result.get("key"), "text": part, "kind": kind, "duplicate": True}
                )
            else:
                skipped += 1
    except MemoryStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "explicit": True,
        "enabled": enabled,
        "saved": saved,
        "stored": stored,
        "skipped": skipped,
    }


@router.post("/extract")
async def extract(request: Request, payload: MemoryExtractRequest) -> dict[str, Any]:
    memory = _memory(request)
    user_id = resolve_user_id(request)
    _ensure_owned(payload.namespace, user_id)
    if not await memory.is_enabled(user_id):
        return {"candidates": 0, "stored": [], "skipped": 0, "disabled": True}
    llm = request.app.state.memory_llm
    try:
        candidates = await extract_memory_candidates(
            llm,
            text=payload.text,
            kind=payload.kind,
            max_items=payload.maxItems,
            user=payload.user,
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


@router.get("/profile")
async def get_profile(request: Request) -> dict[str, Any]:
    memory = _memory(request)
    return await _profile_payload(memory, resolve_user_id(request))


@router.put("/profile")
async def put_profile(request: Request, payload: MemoryProfileRequest) -> dict[str, Any]:
    memory = _memory(request)
    user_id = resolve_user_id(request)
    await memory.set_profile(payload.content, source="manual", user_id=user_id)
    return await _profile_payload(memory, user_id)


@router.post("/profile/refresh")
async def refresh_profile(
    request: Request, payload: MemoryProfileRefreshRequest | None = None
) -> dict[str, Any]:
    memory = _memory(request)
    user_id = resolve_user_id(request)
    current = await memory.get_profile(user_id)
    force = bool(payload.force) if payload is not None else False
    if current and current.get("source") == "manual" and not force:
        return await _profile_payload(memory, user_id)
    items = await memory.list_memories(user_namespace(user_id), limit=50)
    user_items = [
        item
        for item in items
        if str(item["value"].get("kind") or "note") in USER_MEMORY_KINDS
    ]
    if not user_items:
        if current and current.get("source") != "manual":
            await memory.set_profile("", source="auto", user_id=user_id)
        return await _profile_payload(memory, user_id)
    llm = getattr(request.app.state, "memory_llm", None)
    result = await build_user_profile(llm, user_items)
    if result.get("content"):
        await memory.set_profile(
            str(result["content"]), source=str(result.get("source") or "auto"), user_id=user_id
        )
    return await _profile_payload(memory, user_id)


@router.patch("/items/{key}")
async def update_item(request: Request, key: str, payload: MemoryUpdateRequest) -> dict[str, Any]:
    memory = _memory(request)
    _ensure_owned(payload.namespace, resolve_user_id(request))
    try:
        item = await memory.update(
            payload.namespace,
            key,
            text=payload.text,
            kind=payload.kind,
            metadata=payload.metadata,
        )
    except MemoryStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if item is None:
        raise HTTPException(status_code=404, detail="记忆不存在")
    return {"updated": True, "item": item}


@router.get("/items")
async def list_items(
    request: Request,
    namespace: Annotated[list[str], Query()],
    limit: int = 50,
    exact: bool = True,
) -> dict[str, Any]:
    memory = _memory(request)
    _ensure_owned(namespace, resolve_user_id(request))
    try:
        items = await memory.list_memories(namespace, limit=limit, exact=exact)
        return {"items": items}
    except MemoryStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/all")
async def list_all(request: Request, limit: int = 200) -> dict[str, Any]:
    memory = _memory(request)
    items = await memory.list_all(limit=limit, user_id=resolve_user_id(request))
    return {"items": items}


@router.get("/stats")
async def stats(request: Request) -> dict[str, Any]:
    memory = _memory(request)
    return await memory.stats(user_id=resolve_user_id(request))


@router.delete("/items/{key}")
async def delete_item(
    request: Request,
    key: str,
    namespace: Annotated[list[str], Query()],
) -> dict[str, Any]:
    memory = _memory(request)
    _ensure_owned(namespace, resolve_user_id(request))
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
    _ensure_owned(namespace, resolve_user_id(request))
    try:
        removed = await memory.clear_namespace(namespace, exact=exact)
        return {"removed": removed}
    except MemoryStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
