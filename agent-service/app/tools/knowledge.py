"""知识库检索工具：把 RAG Service 包装成 Pydantic 工具，供课堂 retrieve 节点与教案工作流复用。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from .registry import ToolSpec


class RagSearchInput(BaseModel):
    query: str = Field(..., min_length=1, description="检索问题")
    base_ids: list[str] = Field(default_factory=list, description="限定知识库 id，空表示全部")
    top_k: int = Field(default=5, ge=1, le=12, description="返回条数上限")


class RagSearchTool:
    def __init__(self, rag_service: Any, *, max_hits: int = 5) -> None:
        self.rag_service = rag_service
        self.max_hits = max(1, int(max_hits))

    async def __call__(self, payload: RagSearchInput) -> list[dict[str, Any]]:
        from ..rag.models import RagSearchRequest

        result = await self.rag_service.search(
            RagSearchRequest(
                query=payload.query,
                baseIds=payload.base_ids,
                topK=max(1, min(int(payload.top_k), self.max_hits)),
            )
        )
        return [
            {
                "documentName": citation.get("documentName"),
                "headingPath": citation.get("headingPath"),
                "snippet": citation.get("snippet"),
                "score": citation.get("score"),
            }
            for citation in (result.get("citations") or [])
        ]

    async def search(self, query: str, base_ids: list[str], top_k: int) -> list[dict[str, Any]]:
        """兼容 LangGraph 节点的 RagSearchFn 签名。"""
        return await self(
            RagSearchInput(
                query=query,
                base_ids=list(base_ids or []),
                top_k=max(1, min(int(top_k or self.max_hits), self.max_hits)),
            )
        )


def build_rag_search_spec(rag_service: Any, *, max_hits: int = 5) -> ToolSpec:
    tool = RagSearchTool(rag_service, max_hits=max_hits)
    return ToolSpec(
        name="rag_search",
        description="检索教师知识库（BM25 + bge-m3 向量 + RRF + MMR），返回引用片段。",
        input_model=RagSearchInput,
        handler=tool,
        tags=("rag", "retrieval"),
    )
