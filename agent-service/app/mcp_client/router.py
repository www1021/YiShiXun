from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from .client import McpClientError, McpServerRegistry, NodeMcpClient

router = APIRouter(prefix="/agent/mcp", tags=["mcp-client"])


class McpCallRequest(BaseModel):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    server: str | None = None


def _client(request: Request) -> Any:
    client = getattr(request.app.state, "mcp", None)
    if client is None:
        raise HTTPException(status_code=503, detail="MCP client is not configured")
    return client


@router.get("/servers")
async def list_servers(request: Request, fresh: bool = Query(default=False)) -> dict[str, Any]:
    client = _client(request)
    if not isinstance(client, McpServerRegistry):
        tools = await _safe_list_tools(client)
        return {
            "servers": [
                {
                    "id": "node",
                    "name": "Node 业务工具",
                    "transport": "http",
                    "description": "",
                    "builtin": True,
                    "enabled": True,
                    "target": getattr(client, "url", ""),
                    "status": "ok",
                    "toolCount": len(tools),
                    "tools": tools,
                    "error": None,
                    "latencyMs": 0,
                }
            ]
        }
    return {"servers": await client.servers_status(fresh=fresh)}


async def _safe_list_tools(client: Any) -> list[dict[str, Any]]:
    try:
        return await client.list_tools()
    except McpClientError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/tools")
async def list_tools(
    request: Request,
    server: str | None = Query(default=None),
) -> dict[str, Any]:
    client = _client(request)
    if isinstance(client, McpServerRegistry):
        try:
            tools = await client.list_tools(server)
        except McpClientError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        requested = (server or "").strip() or client.default_id
        if requested.lower() == "all":
            return {"url": "all", "server": "all", "count": len(tools), "tools": tools}
        resolved = client.get(requested).config.id
        return {
            "url": client.get(resolved).url,
            "server": resolved,
            "count": len(tools),
            "tools": tools,
        }
    tools = await _safe_list_tools(client)
    return {"url": getattr(client, "url", ""), "count": len(tools), "tools": tools}


@router.post("/call")
async def call_tool(request: Request, payload: McpCallRequest) -> dict[str, Any]:
    client = _client(request)
    if isinstance(client, McpServerRegistry):
        try:
            server_id, result = await client.call_tool(
                payload.name, payload.arguments, server_id=payload.server
            )
        except McpClientError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"server": server_id, "name": payload.name, "result": result}
    try:
        result = await client.call_tool(payload.name, payload.arguments)
    except McpClientError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"name": payload.name, "result": result}


# 兼容旧导入：部分调用方直接从 router 导入 client 类型
__all__ = ["NodeMcpClient", "router"]
