"""Python MCP Client：多服务器（内置 Node /mcp + 可配置第三方），支持 Streamable HTTP 与 stdio。

解耦价值：工具注册与业务实现留在各 MCP Server，Python Agent 只是标准 MCP 客户端；
内置 Node 工具与任意第三方 MCP（如官方 filesystem）走同一套发现 / 调用 / 状态探测逻辑。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp import Client
from mcp.client.stdio import StdioServerParameters

from ..config import Settings

logger = logging.getLogger(__name__)

FILESYSTEM_SERVER_PACKAGE = "@modelcontextprotocol/server-filesystem@2.4.3"
FILESYSTEM_LOCAL_ENTRY = "node_modules/@modelcontextprotocol/server-filesystem/dist/index.js"


class McpClientError(RuntimeError):
    pass


def _describe_exception(exc: BaseException) -> str:
    """展开 ExceptionGroup，让连接失败等错误显示根因而不是 TaskGroup 包装。"""
    if isinstance(exc, BaseExceptionGroup):
        parts: list[str] = []
        for inner in exc.exceptions:
            text = _describe_exception(inner)
            if text and text not in parts:
                parts.append(text)
        return "; ".join(parts) or str(exc)
    return str(exc) or exc.__class__.__name__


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


@dataclass
class McpServerConfig:
    id: str
    name: str
    transport: str = "http"  # http（Streamable HTTP）| stdio
    url: str | None = None
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    description: str = ""
    builtin: bool = False
    enabled: bool = True
    timeout_s: float = 15.0
    target: str | None = None  # 展示用：URL 或挂载目录

    def public_dict(self) -> dict[str, Any]:
        fallback = self.url or " ".join(part for part in [self.command, *self.args] if part)
        return {
            "id": self.id,
            "name": self.name,
            "transport": self.transport,
            "description": self.description,
            "builtin": self.builtin,
            "enabled": self.enabled,
            "target": self.target or fallback,
        }


class McpServerClient:
    """单台 MCP 服务器的客户端：按配置选择 HTTP / stdio 传输，每次调用建立短连接。"""

    def __init__(self, config: McpServerConfig) -> None:
        self.config = config

    @property
    def url(self) -> str:
        return self.config.url or self.config.id

    def _transport(self) -> Any:
        config = self.config
        if config.transport == "stdio":
            if not config.command:
                raise McpClientError(f"MCP 服务器 {config.id} 缺少启动命令。")
            return StdioServerParameters(
                command=config.command,
                args=list(config.args),
                env=dict(config.env) or None,
                cwd=config.cwd,
            )
        if not config.url:
            raise McpClientError(f"MCP 服务器 {config.id} 缺少 URL。")
        return config.url

    @asynccontextmanager
    async def session(self) -> AsyncIterator[Any]:
        """复用同一条 MCP 连接连续调用多个工具（如先列目录再读文件），避免反复拉起子进程。"""
        try:
            async with Client(self._transport(), read_timeout_seconds=self.config.timeout_s) as client:
                yield client
        except McpClientError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalize SDK/transport errors
            raise McpClientError(
                f"MCP 服务器 {self.config.id} 不可用: {_describe_exception(exc)}"
            ) from exc

    async def list_tools(self) -> list[dict[str, Any]]:
        try:
            async with Client(self._transport(), read_timeout_seconds=self.config.timeout_s) as client:
                result = await client.list_tools()
        except McpClientError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalize SDK/transport errors
            raise McpClientError(
                f"MCP 服务器 {self.config.id} 不可用: {_describe_exception(exc)}"
            ) from exc
        return [normalize_tool(tool) for tool in (getattr(result, "tools", None) or [])]

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        tool_name = (name or "").strip()
        if not tool_name:
            raise McpClientError("工具名不能为空。")
        try:
            async with Client(self._transport(), read_timeout_seconds=self.config.timeout_s) as client:
                result = await client.call_tool(tool_name, arguments or {})
        except McpClientError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalize SDK/transport errors
            raise McpClientError(
                f"MCP 工具调用失败（{self.config.id}/{tool_name}）: {_describe_exception(exc)}"
            ) from exc
        return normalize_tool_result(result)


class NodeMcpClient(McpServerClient):
    """兼容旧接口：指向 Node /mcp 的 MCP 客户端。"""

    def __init__(self, url: str, timeout_s: float = 15.0) -> None:
        super().__init__(
            McpServerConfig(
                id="node",
                name="Node 业务工具",
                transport="http",
                url=url,
                description="YiShiXun 内置 MCP Server（/mcp）：课堂状态、时间线、调控、知识检索、运行记录与用量。",
                builtin=True,
                timeout_s=timeout_s,
            )
        )


class McpServerRegistry:
    """多台 MCP 服务器的统一入口：工具发现、调用路由与带缓存的状态探测。"""

    def __init__(self, servers: list[McpServerClient], *, status_ttl_s: float = 30.0) -> None:
        self._servers = {server.config.id: server for server in servers}
        self._status_ttl_s = status_ttl_s
        self._status_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._lock = asyncio.Lock()

    @property
    def default_id(self) -> str:
        if "node" in self._servers:
            return "node"
        return next(iter(self._servers), "node")

    def server_ids(self) -> list[str]:
        return list(self._servers)

    def get(self, server_id: str | None = None) -> McpServerClient:
        resolved = (server_id or "").strip() or self.default_id
        server = self._servers.get(resolved)
        if server is None:
            known = "、".join(self._servers) or "无"
            raise McpClientError(f"未知 MCP 服务器: {resolved}（可用：{known}）")
        return server

    def session(self, server_id: str | None = None) -> Any:
        """返回指定 MCP 服务器的连接上下文（async with registry.session(id) as client）。"""
        server = self.get(server_id)
        if not server.config.enabled:
            raise McpClientError(f"MCP 服务器 {server.config.id} 已禁用。")
        return server.session()

    def public_configs(self) -> list[dict[str, Any]]:
        return [server.config.public_dict() for server in self._servers.values()]

    async def list_tools(self, server_id: str | None = None) -> list[dict[str, Any]]:
        if (server_id or "").strip().lower() == "all":
            results = await asyncio.gather(
                *(self._list_one(server) for server in self._servers.values()),
                return_exceptions=True,
            )
            tools: list[dict[str, Any]] = []
            for server, result in zip(self._servers.values(), results, strict=True):
                if isinstance(result, BaseException):
                    continue
                tools.extend(
                    {**tool, "server": server.config.id, "serverName": server.config.name}
                    for tool in result
                )
            return tools
        server = self.get(server_id)
        return [
            {**tool, "server": server.config.id, "serverName": server.config.name}
            for tool in await self._list_one(server)
        ]

    async def _list_one(self, server: McpServerClient) -> list[dict[str, Any]]:
        if not server.config.enabled:
            raise McpClientError(f"MCP 服务器 {server.config.id} 已禁用。")
        return await server.list_tools()

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        server_id: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        server = self.get(server_id)
        if not server.config.enabled:
            raise McpClientError(f"MCP 服务器 {server.config.id} 已禁用。")
        result = await server.call_tool(name, arguments)
        return server.config.id, result

    async def servers_status(self, *, fresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not fresh and self._status_cache and self._status_cache[0] > now:
            return list(self._status_cache[1])
        async with self._lock:
            now = time.monotonic()
            if not fresh and self._status_cache and self._status_cache[0] > now:
                return list(self._status_cache[1])
            entries = await asyncio.gather(
                *(self._probe(server) for server in self._servers.values())
            )
            self._status_cache = (now + self._status_ttl_s, list(entries))
            return list(entries)

    async def _probe(self, server: McpServerClient) -> dict[str, Any]:
        base = server.config.public_dict()
        if not server.config.enabled:
            return {
                **base,
                "status": "disabled",
                "toolCount": 0,
                "tools": [],
                "error": None,
                "latencyMs": 0,
            }
        started = time.perf_counter()
        try:
            tools = await server.list_tools()
        except McpClientError as exc:
            return {
                **base,
                "status": "error",
                "toolCount": 0,
                "tools": [],
                "error": str(exc),
                "latencyMs": round((time.perf_counter() - started) * 1000),
            }
        return {
            **base,
            "status": "ok",
            "toolCount": len(tools),
            "tools": tools,
            "error": None,
            "latencyMs": round((time.perf_counter() - started) * 1000),
        }


def _repo_root() -> Path:
    # app/mcp_client/client.py -> 仓库根目录
    return Path(__file__).resolve().parents[3]


def _parse_external_servers(raw: str) -> list[McpServerConfig]:
    text = (raw or "").strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("AGENT_MCP_SERVERS 不是合法 JSON，已忽略：%s", exc)
        return []
    items = payload.get("servers") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        logger.warning("AGENT_MCP_SERVERS 需要是数组或 {\"servers\": [...]}，已忽略。")
        return []
    configs: list[McpServerConfig] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        server_id = str(item.get("id") or item.get("name") or f"external-{index + 1}").strip()
        transport = str(
            item.get("transport") or ("stdio" if item.get("command") else "http")
        ).strip().lower()
        if transport not in {"http", "stdio"}:
            logger.warning("MCP 服务器 %s 传输方式不支持：%s", server_id, transport)
            continue
        try:
            timeout_s = float(item.get("timeout_s") or 15.0)
        except (TypeError, ValueError):
            timeout_s = 15.0
        configs.append(
            McpServerConfig(
                id=server_id,
                name=str(item.get("name") or server_id),
                transport=transport,
                url=item.get("url"),
                command=item.get("command"),
                args=[str(arg) for arg in (item.get("args") or [])],
                env={str(key): str(value) for key, value in (item.get("env") or {}).items()},
                cwd=item.get("cwd"),
                description=str(item.get("description") or ""),
                builtin=False,
                enabled=bool(item.get("enabled", True)),
                timeout_s=timeout_s,
            )
        )
    return configs


def _filesystem_server(settings: Settings) -> McpServerConfig:
    directory = Path(settings.agent_mcp_filesystem_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    local_entry = _repo_root() / FILESYSTEM_LOCAL_ENTRY
    read_only_args = ["--read-only"] if settings.agent_mcp_filesystem_read_only else []
    if local_entry.exists():
        command = settings.agent_mcp_node_command or "node"
        args = [str(local_entry), *read_only_args, str(directory)]
    else:
        command = "npx"
        args = ["-y", FILESYSTEM_SERVER_PACKAGE, *read_only_args, str(directory)]
    return McpServerConfig(
        id="filesystem",
        name="本地教研资料（Filesystem MCP）",
        transport="stdio",
        command=command,
        args=args,
        description=(
            "第三方官方 Filesystem MCP Server（stdio，只读）：读取本地教研资料目录，"
            "如课标摘录、教材片段与教学建议。"
        ),
        builtin=False,
        timeout_s=settings.agent_mcp_timeout_s,
        target=str(directory),
    )


def create_mcp_registry(settings: Settings) -> McpServerRegistry:
    servers: list[McpServerClient] = [
        NodeMcpClient(settings.node_mcp_url, timeout_s=settings.agent_mcp_timeout_s)
    ]
    if settings.agent_mcp_filesystem_enabled:
        servers.append(McpServerClient(_filesystem_server(settings)))
    known_ids = {server.config.id for server in servers}
    for config in _parse_external_servers(settings.agent_mcp_servers):
        if config.id in known_ids:
            logger.warning("外部 MCP 服务器 id 重复，已跳过：%s", config.id)
            continue
        known_ids.add(config.id)
        servers.append(McpServerClient(config))
    return McpServerRegistry(servers)


def create_mcp_client(settings: Settings) -> NodeMcpClient:
    return NodeMcpClient(settings.node_mcp_url, timeout_s=settings.agent_mcp_timeout_s)
