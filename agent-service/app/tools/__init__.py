"""工具层：Pydantic 入参校验 + 统一注册表，供 LangGraph 节点与 HTTP 接口复用。

- `knowledge.py`：RAG 知识库检索工具；
- `memory_tools.py`：长期记忆检索工具；
- `router.py`：`GET /agent/tools` 与 `POST /agent/tools/call`；
- `mcp_client/` 负责远端 MCP 工具（Node `/mcp`），与本层本地工具互补。
"""

from .knowledge import RagSearchInput, RagSearchTool, build_rag_search_spec
from .memory_tools import MemorySearchInput, build_memory_search_spec
from .registry import ToolError, ToolRegistry, ToolSpec, create_default_registry

__all__ = [
    "MemorySearchInput",
    "RagSearchInput",
    "RagSearchTool",
    "ToolError",
    "ToolRegistry",
    "ToolSpec",
    "build_memory_search_spec",
    "build_rag_search_spec",
    "create_default_registry",
]
