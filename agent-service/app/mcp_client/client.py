"""Python MCP Client：通过标准 MCP 协议（Streamable HTTP）调用 Node 侧 /mcp 工具。

解耦价值：工具注册与业务实现留在 Node MCP Server，Python Agent 只是 MCP 客户端；
以后换 LangGraph/别的 Agent 框架或换语言，工具层无需重写。
"""

from __future__ import annotations

from typing import Any

from mcp import Client

from ..config import Settings


class McpClientError(RuntimeError):
    pass


def normalize_tool_result(result: Any) -> dict[str, Any]:
    content: list[dict[str, Any]] = []
    for item in getattr(result, "content", None) or []:
        entry: dict[str, Any] = {"type": getattr(item, "type", "unknown")}
        text = getattr(item, "text", None)
        if text is not None:
            entry["text"] = text
        content.append(entry)
    is_error = getattr(result, "isError", None)
    if is_error is None:
        is_error = getattr(result, "is_error", False)
    structured = getattr(result, "structuredContent", None)
    if structured is None:
        structured = getattr(result, "structured_content", None)
    return {
        "isError": bool(is_error),
        "content": content,
        "structuredContent": structured,
    }


def normalize_tool(tool: Any) -> dict[str, Any]:
    return {
        "name": str(getattr(tool, "name", "")),
        "description": str(getattr(tool, "description", "") or ""),
        "inputSchema": getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None),
    }


class NodeMcpClient:
    def __init__(self, url: str, timeout_s: float = 15.0) -> None:
        self.url = url
        self.timeout_s = timeout_s

    async def list_tools(self) -> list[dict[str, Any]]:
        try:
            async with Client(self.url, read_timeout_seconds=self.timeout_s) as client:
                result = await client.list_tools()
        except Exception as exc:  # noqa: BLE001 - normalize SDK/transport errors
            raise McpClientError(f"MCP 服务器不可用: {exc}") from exc
        return [normalize_tool(tool) for tool in (getattr(result, "tools", None) or [])]

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        tool_name = (name or "").strip()
        if not tool_name:
            raise McpClientError("工具名不能为空。")
        try:
            async with Client(self.url, read_timeout_seconds=self.timeout_s) as client:
                result = await client.call_tool(tool_name, arguments or {})
        except Exception as exc:  # noqa: BLE001 - normalize SDK/transport errors
            raise McpClientError(f"MCP 工具调用失败: {exc}") from exc
        return normalize_tool_result(result)


def create_mcp_client(settings: Settings) -> NodeMcpClient:
    return NodeMcpClient(settings.node_mcp_url, timeout_s=settings.agent_mcp_timeout_s)
