"""长期记忆检索工具：按学生类型命名空间召回往期表现记忆。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from ..identity import DEFAULT_USER_ID, student_type_namespace
from .registry import ToolSpec


class MemorySearchInput(BaseModel):
    student_type: str = Field(..., min_length=1, description="学生类型命名空间，如 weak_student")
    query: str = Field(..., min_length=1, description="检索问题 / 课堂上下文")
    limit: int = Field(default=5, ge=1, le=20, description="返回条数上限")
    user_id: str = Field(default=DEFAULT_USER_ID, min_length=1, description="记忆所属用户")


def build_memory_search_spec(memory: Any) -> ToolSpec:
    async def handler(payload: MemorySearchInput) -> list[dict[str, Any]]:
        items = await memory.search(
            student_type_namespace(payload.user_id, payload.student_type),
            query=payload.query,
            limit=payload.limit,
        )
        return [
            {
                "text": item.get("value", {}).get("text"),
                "kind": item.get("value", {}).get("kind"),
                "confidence": item.get("value", {}).get("confidence"),
                "score": item.get("score"),
            }
            for item in items
        ]

    return ToolSpec(
        name="memory_search",
        description="按学生类型召回长期记忆（往期课堂表现），返回文本、置信度与相关度。",
        input_model=MemorySearchInput,
        handler=handler,
        tags=("memory",),
    )
