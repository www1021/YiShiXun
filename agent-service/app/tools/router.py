"""本地工具 HTTP 接口：列出已注册工具并支持直接调用（便于调试与前端展示）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .registry import ToolError, ToolRegistry

router = APIRouter(prefix="/agent/tools", tags=["tools"])


class ToolCallRequest(BaseModel):
    name: str = Field(..., min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)


def _registry(request: Request) -> ToolRegistry:
    registry = getattr(request.app.state, "tools", None)
    if registry is None:
        raise HTTPException(status_code=503, detail="tool registry is not configured")
    return registry


@router.get("")
async def list_tools(request: Request) -> dict[str, Any]:
    return {"tools": _registry(request).list_tools()}


@router.post("/call")
async def call_tool(request: Request, payload: ToolCallRequest) -> dict[str, Any]:
    try:
        result = await _registry(request).call(payload.name, payload.arguments)
    except ToolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {"tool": payload.name, "result": result}
