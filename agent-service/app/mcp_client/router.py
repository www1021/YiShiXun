from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .client import McpClientError, NodeMcpClient

router = APIRouter(prefix="/agent/mcp", tags=["mcp-client"])


class McpCallRequest(BaseModel):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


def _client(request: Request) -> NodeMcpClient:
    client = getattr(request.app.state, "mcp", None)
    if client is None:
        raise HTTPException(status_code=503, detail="MCP client is not configured")
    return client


@router.get("/tools")
async def list_tools(request: Request) -> dict[str, Any]:
    client = _client(request)
    try:
        tools = await client.list_tools()
    except McpClientError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"url": client.url, "count": len(tools), "tools": tools}


@router.post("/call")
async def call_tool(request: Request, payload: McpCallRequest) -> dict[str, Any]:
    client = _client(request)
    try:
        result = await client.call_tool(payload.name, payload.arguments)
    except McpClientError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"name": payload.name, "result": result}
