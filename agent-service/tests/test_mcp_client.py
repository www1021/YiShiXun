import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.config import Settings
from app.mcp_client.client import (
    McpClientError,
    McpServerClient,
    McpServerConfig,
    McpServerRegistry,
    NodeMcpClient,
    create_mcp_registry,
    normalize_tool_result,
)
from app.mcp_client.router import router

REPO_ROOT = Path(__file__).resolve().parents[2]
FILESYSTEM_ENTRY = (
    REPO_ROOT
    / "node_modules/@modelcontextprotocol/server-filesystem/dist/index.js"
)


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

        servers_response = await client.get("/agent/mcp/servers")
        assert servers_response.status_code == 200
        assert servers_response.json()["servers"][0]["status"] == "ok"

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


class FakeServerClient(McpServerClient):
    def __init__(self, config: McpServerConfig, tools: list[dict], *, fail: bool = False):
        super().__init__(config)
        self._tools = tools
        self._fail = fail
        self.calls: list[tuple[str, dict | None]] = []
        self.list_count = 0

    async def list_tools(self):
        self.list_count += 1
        if self._fail:
            raise McpClientError("down")
        return list(self._tools)

    async def call_tool(self, name, arguments=None):
        self.calls.append((name, arguments))
        return {
            "isError": False,
            "content": [{"type": "text", "text": f"{self.config.id}:{name}"}],
            "structuredContent": None,
        }


async def test_registry_routes_tools_and_isolates_failed_server():
    node = FakeServerClient(
        McpServerConfig(id="node", name="Node 业务工具", transport="http", url="http://node/mcp"),
        [{"name": "list_classroom_sessions", "description": "列出会话", "inputSchema": {}}],
    )
    broken = FakeServerClient(
        McpServerConfig(id="filesystem", name="Filesystem", transport="stdio", command="node"),
        [],
        fail=True,
    )
    registry = McpServerRegistry([node, broken])

    statuses = await registry.servers_status()
    by_id = {item["id"]: item for item in statuses}
    assert by_id["node"]["status"] == "ok"
    assert by_id["node"]["toolCount"] == 1
    assert by_id["filesystem"]["status"] == "error"
    assert "down" in by_id["filesystem"]["error"]

    # all：失败服务器不影响成功服务器，且工具带来源标记
    all_tools = await registry.list_tools("all")
    assert [tool["name"] for tool in all_tools] == ["list_classroom_sessions"]
    assert all_tools[0]["server"] == "node"
    assert all_tools[0]["serverName"] == "Node 业务工具"

    with pytest.raises(McpClientError):
        await registry.list_tools("filesystem")
    with pytest.raises(McpClientError, match="未知 MCP 服务器"):
        await registry.call_tool("x", {}, server_id="unknown")

    # 默认路由到 node；显式 server 路由到对应服务器
    server_id, result = await registry.call_tool("list_classroom_sessions", {})
    assert server_id == "node"
    assert result["content"][0]["text"] == "node:list_classroom_sessions"
    server_id, _ = await registry.call_tool("read_file", {"path": "a.md"}, server_id="filesystem")
    assert server_id == "filesystem"
    assert broken.calls == [("read_file", {"path": "a.md"})]


async def test_registry_caches_server_status_until_fresh():
    server = FakeServerClient(
        McpServerConfig(id="node", name="Node", transport="http", url="http://node/mcp"),
        [{"name": "ping", "description": "", "inputSchema": {}}],
    )
    registry = McpServerRegistry([server], status_ttl_s=60)

    await registry.servers_status()
    await registry.servers_status()
    assert server.list_count == 1

    await registry.servers_status(fresh=True)
    assert server.list_count == 2


def test_create_registry_includes_filesystem_and_external_servers(tmp_path):
    external = [
        {"id": "fetch", "name": "Fetch 网页抓取", "transport": "http", "url": "http://127.0.0.1:9999/mcp"},
        {"id": "local-tool", "command": "python", "args": ["-m", "demo_server"], "enabled": False},
    ]
    settings = Settings(
        _env_file=None,
        node_mcp_url="http://127.0.0.1:8787/mcp",
        agent_mcp_servers=json.dumps(external),
        agent_mcp_filesystem_dir=tmp_path,
    )
    registry = create_mcp_registry(settings)
    assert registry.server_ids() == ["node", "filesystem", "fetch", "local-tool"]

    configs = {item["id"]: item for item in registry.public_configs()}
    assert configs["node"]["builtin"] is True
    assert configs["filesystem"]["transport"] == "stdio"
    assert configs["filesystem"]["target"] == str(tmp_path.resolve())
    assert configs["fetch"]["transport"] == "http"
    assert configs["local-tool"]["transport"] == "stdio"
    assert configs["local-tool"]["enabled"] is False

    fs_client = registry.get("filesystem")
    assert "--read-only" in fs_client.config.args
    assert str(tmp_path.resolve()) in fs_client.config.args

    disabled = create_mcp_registry(
        Settings(
            _env_file=None,
            node_mcp_url="http://127.0.0.1:8787/mcp",
            agent_mcp_servers="not-json",
            agent_mcp_filesystem_enabled=False,
        )
    )
    assert disabled.server_ids() == ["node"]


async def test_mcp_router_supports_multiple_servers(tmp_path):
    registry = McpServerRegistry(
        [
            FakeServerClient(
                McpServerConfig(id="node", name="Node", transport="http", url="http://node/mcp"),
                [{"name": "list_classroom_sessions", "description": "", "inputSchema": {}}],
            ),
            FakeServerClient(
                McpServerConfig(
                    id="filesystem",
                    name="Filesystem",
                    transport="stdio",
                    command="node",
                    target=str(tmp_path),
                ),
                [{"name": "read_text_file", "description": "", "inputSchema": {}}],
            ),
        ]
    )
    app = FastAPI()
    app.state.mcp = registry
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        servers = await client.get("/agent/mcp/servers")
        assert [item["id"] for item in servers.json()["servers"]] == ["node", "filesystem"]

        fs_tools = await client.get("/agent/mcp/tools", params={"server": "filesystem"})
        assert fs_tools.json()["server"] == "filesystem"
        assert fs_tools.json()["tools"][0]["name"] == "read_text_file"

        all_tools = await client.get("/agent/mcp/tools", params={"server": "all"})
        assert all_tools.json()["count"] == 2

        call = await client.post(
            "/agent/mcp/call",
            json={"server": "filesystem", "name": "read_text_file", "arguments": {"path": "a.md"}},
        )
        assert call.status_code == 200
        assert call.json()["server"] == "filesystem"
        assert call.json()["result"]["content"][0]["text"] == "filesystem:read_text_file"

        unknown = await client.post(
            "/agent/mcp/call", json={"server": "nope", "name": "x", "arguments": {}}
        )
        assert unknown.status_code == 502


@pytest.mark.skipif(
    not FILESYSTEM_ENTRY.exists() or shutil.which("node") is None,
    reason="需要 npm install 后的官方 @modelcontextprotocol/server-filesystem 与 node",
)
async def test_filesystem_mcp_server_over_stdio(tmp_path):
    (tmp_path / "课标摘录.md").write_text("# 核心素养\n", encoding="utf-8")
    client = McpServerClient(
        McpServerConfig(
            id="filesystem",
            name="Filesystem",
            transport="stdio",
            command=shutil.which("node") or "node",
            args=[str(FILESYSTEM_ENTRY), "--read-only", str(tmp_path)],
            timeout_s=20,
        )
    )
    tools = await client.list_tools()
    names = {tool["name"] for tool in tools}
    assert {"list_directory", "read_text_file", "search_files"} <= names

    result = await client.call_tool("list_directory", {"path": str(tmp_path)})
    assert result["isError"] is False
    text = "".join(item.get("text", "") for item in result["content"])
    assert "课标摘录.md" in text

    if "write_file" in names:
        blocked = await client.call_tool(
            "write_file", {"path": str(tmp_path / "x.txt"), "content": "x"}
        )
        assert blocked["isError"] is True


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
