import json
import shutil
from pathlib import Path

import pytest

from app.config import Settings
from app.mcp_client.client import (
    McpClientError,
    McpServerClient,
    McpServerConfig,
    McpServerRegistry,
)
from app.mcp_client.knowledge import (
    McpKnowledgeSource,
    build_mcp_knowledge_source,
    collect_tree_paths,
)

FILESYSTEM_ENTRY = (
    Path(__file__).resolve().parents[2]
    / "node_modules/@modelcontextprotocol/server-filesystem/dist/index.js"
)

FILES = {
    "核心素养与教学建议.md": (
        "# 核心素养\n\n"
        "会用数学的眼光观察现实世界。\n\n"
        "## 分数的意义\n\n"
        "用 4 个苹果平均分给 2 人，每人得到 2 个；1 个苹果平均分给 2 人，每人得到半个。\n\n"
        "## 教学建议\n\n"
        "创设真实情境，让学生在问题解决中理解概念。"
    ),
    "无关笔记.txt": "# 会议记录\n\n下周检查多媒体设备。",
}


class _Text:
    def __init__(self, text: str) -> None:
        self.text = text


class _Result:
    def __init__(self, text: str = "", is_error: bool = False) -> None:
        self.content = [_Text(text)] if text else []
        self.isError = is_error


class FakeSessionClient:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = files
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name: str, arguments: dict):
        self.calls.append((name, arguments))
        if name == "directory_tree":
            return _Result(json.dumps([{"name": key, "type": "file"} for key in self.files]))
        if name == "read_text_file":
            file_name = Path(str(arguments.get("path") or "")).name
            if file_name in self.files:
                return _Result(self.files[file_name])
            return _Result("not found", is_error=True)
        if name == "list_allowed_directories":
            return _Result("Allowed directories:\n/tmp/root")
        return _Result("unsupported", is_error=True)


class FakeServer:
    def __init__(self, client=None, error: Exception | None = None) -> None:
        self.client = client
        self.error = error
        self.sessions = 0

    def session(self):
        server = self

        class _Session:
            async def __aenter__(self):
                server.sessions += 1
                if server.error is not None:
                    raise server.error
                return server.client

            async def __aexit__(self, *exc_info):
                return False

        return _Session()


class FakeRegistry:
    def __init__(self, server: FakeServer) -> None:
        self.server = server

    def server_ids(self) -> list[str]:
        return ["filesystem"]

    def get(self, server_id: str | None = None) -> FakeServer:
        if (server_id or "filesystem") != "filesystem":
            raise McpClientError(f"未知 MCP 服务器: {server_id}")
        return self.server


async def test_mcp_knowledge_source_reads_and_ranks_snippets():
    client = FakeSessionClient(FILES)
    source = McpKnowledgeSource(
        registry=FakeRegistry(FakeServer(client)),
        root="/tmp/root",
        cache_ttl_s=0,
    )

    hits = await source.search("分数的意义 平均分", top_k=3)
    assert len(hits) == 1
    hit = hits[0]
    assert hit["documentName"] == "核心素养与教学建议.md"
    assert hit["headingPath"] == "分数的意义"
    assert hit["source"] == "mcp"
    assert hit["server"] == "filesystem"
    assert "平均分" in hit["snippet"]
    assert 0 < hit["score"] <= 1
    assert client.calls[0][0] == "directory_tree"
    assert any(name == "read_text_file" for name, _ in client.calls)

    assert await source.search("量子力学", top_k=3) == []
    assert await source.search("", top_k=3) == []


async def test_mcp_knowledge_source_caches_documents_and_isolates_failures():
    client = FakeSessionClient(FILES)
    server = FakeServer(client)
    source = McpKnowledgeSource(
        registry=FakeRegistry(server), root="/tmp/root", cache_ttl_s=30
    )
    await source.search("分数的意义", top_k=2)
    await source.search("平均分", top_k=2)
    # 同一会话只拉一次目录与文件，后续检索复用缓存
    assert server.sessions == 1

    broken = McpKnowledgeSource(
        registry=FakeRegistry(FakeServer(error=McpClientError("filesystem down"))),
        root="/tmp/root",
        cache_ttl_s=0,
    )
    assert await broken.search("分数的意义", top_k=2) == []


def test_collect_tree_paths_filters_nested_text_files():
    tree = json.dumps(
        [
            {"name": "教研资料", "type": "directory", "children": [{"name": "课标.md", "type": "file"}]},
            {"name": "封面.png", "type": "file"},
            {"name": ".hidden.md", "type": "file"},
            {"name": "说明.txt", "type": "file"},
        ]
    )
    paths = collect_tree_paths(tree, "/root", limit=10)
    assert paths == ["/root/教研资料/课标.md", "/root/说明.txt"]


def test_build_mcp_knowledge_source_respects_settings(tmp_path):
    registry = FakeRegistry(FakeServer(FakeSessionClient({})))
    settings = Settings(
        agent_data_dir=tmp_path, agent_mcp_filesystem_dir=tmp_path / "docs"
    )
    source = build_mcp_knowledge_source(registry, settings)
    assert source is not None
    assert source.root == str((tmp_path / "docs").resolve())

    disabled = Settings(agent_data_dir=tmp_path, agent_mcp_knowledge_enabled=False)
    assert build_mcp_knowledge_source(registry, disabled) is None

    missing = Settings(agent_data_dir=tmp_path, agent_mcp_knowledge_server="other")
    assert build_mcp_knowledge_source(registry, missing) is None


@pytest.mark.skipif(
    not FILESYSTEM_ENTRY.exists() or shutil.which("node") is None,
    reason="需要 npm install 后的官方 @modelcontextprotocol/server-filesystem 与 node",
)
async def test_mcp_knowledge_source_over_real_filesystem_mcp(tmp_path):
    (tmp_path / "教研资料.md").write_text(
        "# 分数的意义\n\n"
        "用 4 个苹果平均分给 2 人，每人得到 2 个；1 个苹果平均分给 2 人，每人得到半个。\n",
        encoding="utf-8",
    )
    server = McpServerClient(
        McpServerConfig(
            id="filesystem",
            name="Filesystem",
            transport="stdio",
            command=shutil.which("node") or "node",
            args=[str(FILESYSTEM_ENTRY), "--read-only", str(tmp_path)],
            timeout_s=20,
        )
    )
    source = McpKnowledgeSource(
        registry=McpServerRegistry([server]),
        server_id="filesystem",
        root=str(tmp_path),
        cache_ttl_s=0,
    )
    hits = await source.search("分数的意义 平均分", top_k=2)
    assert len(hits) == 1
    assert hits[0]["documentName"] == "教研资料.md"
    assert hits[0]["headingPath"] == "分数的意义"
    assert "平均分" in hits[0]["snippet"]
