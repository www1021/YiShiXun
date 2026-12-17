import os
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.mcp_client.client import McpClientError, NodeMcpClient, normalize_tool_result
from app.mcp_client.router import router


def test_normalize_tool_result_handles_text_json_and_errors():
    result = SimpleNamespace(
        content=[SimpleNamespace(type="text", text='{"sessions":[]}')],
        isError=False,
        structuredContent={"sessions": []},
    )
    normalized = normalize_tool_result(result)
    assert normalized["isError"] is False
    assert normalized["content"] == [{"type": "text", "text": '{"sessions":[]}'}]
    assert normalized["structuredContent"] == {"sessions": []}

    error = normalize_tool_result(
        SimpleNamespace(content=[], is_error=True, structured_content=None)
    )
    assert error["isError"] is True
    assert error["content"] == []


class StubMcpClient:
    def __init__(self):
        self.url = "http://stub/mcp"
        self.calls = []

    async def list_tools(self):
        return [{"name": "list_classroom_sessions", "description": "列出会话", "inputSchema": {}}]

    async def call_tool(self, name, arguments=None):
        self.calls.append((name, arguments))
        if name == "fail":
            raise McpClientError("boom")
        return {"isError": False, "content": [{"type": "text", "text": "{}"}], "structuredContent": None}


async def test_mcp_router_lists_and_calls_tools():
    app = FastAPI()
    stub = StubMcpClient()
    app.state.mcp = stub
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        tools_response = await client.get("/agent/mcp/tools")
        assert tools_response.status_code == 200
        body = tools_response.json()
        assert body["count"] == 1
        assert body["tools"][0]["name"] == "list_classroom_sessions"

        call_response = await client.post(
            "/agent/mcp/call",
            json={"name": "list_classroom_sessions", "arguments": {}},
        )
        assert call_response.status_code == 200
        assert call_response.json()["result"]["isError"] is False
        assert stub.calls == [("list_classroom_sessions", {})]

        failed = await client.post("/agent/mcp/call", json={"name": "fail", "arguments": {}})
        assert failed.status_code == 502

    app.state.mcp = None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        unavailable = await client.get("/agent/mcp/tools")
        assert unavailable.status_code == 503


@pytest.mark.skipif(
    os.environ.get("MCP_NODE_INTEGRATION") != "1",
    reason="set MCP_NODE_INTEGRATION=1 with Node server running on 8787 to run",
)
async def test_node_mcp_server_integration():
    client = NodeMcpClient("http://127.0.0.1:8787/mcp", timeout_s=10)
    tools = await client.list_tools()
    names = {tool["name"] for tool in tools}
    assert {"list_classroom_sessions", "search_knowledge", "control_classroom"} <= names
    result = await client.call_tool("list_classroom_sessions", {})
    assert result["isError"] is False
    assert any(item["type"] == "text" for item in result["content"])
