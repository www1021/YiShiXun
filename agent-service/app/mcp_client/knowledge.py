"""外部 MCP 教研资料检索：把 Filesystem 等第三方 MCP 中的文档接入课堂/教案 retrieve 节点。

设计取舍：
- 只读、按需：每次检索通过 MCP 协议读取目录树与候选文本文件，不复制、不改写教师资料；
- 零 LLM 成本：按中文关键词重叠从文件段落里挑最相关片段（复用 RAG 的中文分词）；
- 失败隔离：MCP 不可用 / 超时 / 目录为空时返回空列表，不影响课堂与教案主流程；
- 结果带 source="mcp" 与 server 字段，供上层标注「外部 MCP 资料」并写进运行轨迹与引用。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import Settings
from ..rag.db import keywords

logger = logging.getLogger(__name__)

TEXT_EXTENSIONS = {".md", ".markdown", ".txt", ".json", ".csv", ".yaml", ".yml"}
_SPACE_RE = re.compile(r"\s+")


def _result_text(result: Any) -> str:
    """兼容 mcp SDK CallToolResult 对象与测试里的 dict 形态。"""
    content = getattr(result, "content", None)
    if content is None and isinstance(result, dict):
        content = result.get("content")
    parts: list[str] = []
    for item in content or []:
        text = getattr(item, "text", None)
        if text is None and isinstance(item, dict):
            text = item.get("text")
        if text:
            parts.append(str(text))
    return "\n".join(parts).strip()


def _result_is_error(result: Any) -> bool:
    value = getattr(result, "isError", None)
    if value is None:
        value = getattr(result, "is_error", None)
    if value is None and isinstance(result, dict):
        value = result.get("isError", False)
    return bool(value)


def collect_tree_paths(tree_text: str, root: str, *, limit: int) -> list[str]:
    """从 Filesystem MCP 的 directory_tree 结果里收集可读文本文件路径。"""
    try:
        tree = json.loads(tree_text)
    except ValueError:
        return []
    paths: list[str] = []

    def walk(node: Any, prefix: str) -> None:
        if len(paths) >= limit:
            return
        if isinstance(node, list):
            for child in node:
                walk(child, prefix)
            return
        if not isinstance(node, dict):
            return
        name = str(node.get("name") or "").strip()
        if not name:
            return
        relative = f"{prefix}/{name}" if prefix else name
        if node.get("type") == "directory":
            for child in node.get("children") or []:
                walk(child, relative)
        elif node.get("type") == "file":
            if name.startswith(".") or Path(name).suffix.lower() not in TEXT_EXTENSIONS:
                return
            paths.append(str(Path(root) / relative))

    walk(tree, "")
    return paths


def split_blocks(text: str) -> list[tuple[str, str]]:
    """按标题与空行把文档拆成 (heading, 段落) 列表。"""
    blocks: list[tuple[str, str]] = []
    heading = ""
    buffer: list[str] = []

    def flush() -> None:
        if buffer:
            body = "\n".join(buffer).strip()
            if body:
                blocks.append((heading, body))
            buffer.clear()

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            flush()
            continue
        if line.startswith("#"):
            flush()
            heading = line.lstrip("#").strip() or heading
            continue
        buffer.append(line)
        if len(buffer) >= 6:
            flush()
    flush()
    return blocks


@dataclass
class McpKnowledgeSource:
    registry: Any
    server_id: str = "filesystem"
    root: str | None = None
    max_files: int = 12
    max_chars_per_file: int = 4000
    snippet_chars: int = 200
    cache_ttl_s: float = 30.0
    _cache: tuple[float, list[dict[str, str]]] | None = field(default=None, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    async def search(self, query: str, top_k: int = 3) -> list[dict[str, Any]]:
        text = (query or "").strip()
        if not text or top_k <= 0:
            return []
        query_keywords = set(keywords(text))
        if not query_keywords:
            return []
        documents = await self._documents()
        if not documents:
            return []
        results: list[dict[str, Any]] = []
        for document in documents:
            hit = self._best_snippet(document, query_keywords)
            if hit is not None:
                results.append(hit)
        results.sort(key=lambda item: (-item["score"], item["documentName"]))
        return results[:top_k]

    def _best_snippet(
        self, document: dict[str, str], query_keywords: set[str]
    ) -> dict[str, Any] | None:
        name = document["name"]
        name_keywords = set(keywords(name))
        best: tuple[float, str, str] | None = None
        for heading, block in split_blocks(document["text"]):
            block_keywords = set(keywords(f"{heading} {block}"))
            overlap = query_keywords & block_keywords
            if not overlap:
                continue
            score = 0.85 * len(overlap) / len(query_keywords)
            if query_keywords & name_keywords:
                score += 0.15
            elif overlap & name_keywords:
                score += 0.08
            score = round(min(1.0, score), 4)
            snippet = self._snippet(block, overlap)
            if best is None or score > best[0]:
                best = (score, heading or name, snippet)
        if best is None:
            return None
        score, heading_path, snippet = best
        return {
            "documentName": name,
            "headingPath": heading_path,
            "snippet": snippet,
            "score": score,
            "source": "mcp",
            "server": self.server_id,
        }

    def _snippet(self, block: str, overlap: set[str]) -> str:
        compact = _SPACE_RE.sub(" ", block).strip()
        if len(compact) <= self.snippet_chars:
            return compact
        start = 0
        for keyword in overlap:
            position = compact.find(keyword)
            if position >= 0:
                start = max(0, position - 40)
                break
        return compact[start : start + self.snippet_chars].strip()

    async def _documents(self) -> list[dict[str, str]]:
        now = time.monotonic()
        if self._cache is not None and self._cache[0] > now:
            return self._cache[1]
        async with self._lock:
            now = time.monotonic()
            if self._cache is not None and self._cache[0] > now:
                return self._cache[1]
            documents = await self._load_documents()
            if self.cache_ttl_s > 0:
                self._cache = (now + self.cache_ttl_s, documents)
            return documents

    async def _load_documents(self) -> list[dict[str, str]]:
        try:
            server = self.registry.get(self.server_id)
            async with server.session() as client:
                root = self.root or await self._discover_root(client)
                if not root:
                    return []
                tree_result = await client.call_tool("directory_tree", {"path": root})
                if _result_is_error(tree_result):
                    logger.warning("外部 MCP 资料目录读取失败：%s", _result_text(tree_result)[:120])
                    return []
                paths = collect_tree_paths(_result_text(tree_result), root, limit=self.max_files)
                documents: list[dict[str, str]] = []
                for path in paths:
                    result = await client.call_tool(
                        "read_text_file", {"path": path, "head": 400}
                    )
                    if _result_is_error(result):
                        continue
                    text = _result_text(result)[: self.max_chars_per_file]
                    if text.strip():
                        documents.append({"name": Path(path).name, "path": path, "text": text})
                return documents
        except Exception as exc:  # noqa: BLE001 - external MCP is best effort
            logger.warning("外部 MCP 资料检索不可用（%s）：%s", self.server_id, exc)
            return []

    @staticmethod
    async def _discover_root(client: Any) -> str | None:
        try:
            result = await client.call_tool("list_allowed_directories", {})
        except Exception:  # noqa: BLE001 - server may not expose this tool
            return None
        if _result_is_error(result):
            return None
        for line in _result_text(result).splitlines():
            candidate = line.strip()
            if candidate.startswith("/") or (len(candidate) > 2 and candidate[1] == ":"):
                return candidate
        return None


def build_mcp_knowledge_source(registry: Any, settings: Settings) -> McpKnowledgeSource | None:
    """按配置构建外部 MCP 教研资料来源；未启用或服务器未注册时返回 None。"""
    if not settings.agent_mcp_knowledge_enabled:
        return None
    server_id = (settings.agent_mcp_knowledge_server or "").strip() or "filesystem"
    server_ids = registry.server_ids() if hasattr(registry, "server_ids") else []
    if server_ids and server_id not in server_ids:
        logger.warning("外部 MCP 知识服务器未注册，已跳过：%s", server_id)
        return None
    root: str | None = None
    if server_id == "filesystem":
        root = str(Path(settings.agent_mcp_filesystem_dir).expanduser().resolve())
    return McpKnowledgeSource(
        registry=registry,
        server_id=server_id,
        root=root,
        max_files=settings.agent_mcp_knowledge_max_files,
        cache_ttl_s=settings.agent_mcp_knowledge_cache_ttl_s,
    )
