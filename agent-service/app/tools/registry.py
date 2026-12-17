"""工具注册表：工具定义（Pydantic 入参）+ 统一调用入口。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError


class ToolError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class ToolSpec:
    name: str
    description: str
    input_model: type[BaseModel]
    handler: Callable[[Any], Awaitable[Any]]
    tags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_model.model_json_schema(),
            "tags": list(self.tags),
        }


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> ToolSpec:
        self._tools[spec.name] = spec
        return spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def list_tools(self) -> list[dict[str, Any]]:
        return [spec.to_dict() for spec in self._tools.values()]

    async def call(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        spec = self._tools.get(name)
        if spec is None:
            raise ToolError(f"未知工具: {name}", 404)
        try:
            payload = spec.input_model.model_validate(arguments or {})
        except ValidationError as exc:
            first = exc.errors()[0] if exc.errors() else {}
            raise ToolError(
                f"工具 {name} 入参校验失败: {first.get('loc')} {first.get('msg')}", 400
            ) from exc
        return await spec.handler(payload)


def create_default_registry(
    *,
    rag_service: Any | None = None,
    memory: Any | None = None,
    max_hits: int = 5,
) -> ToolRegistry:
    from .knowledge import build_rag_search_spec
    from .memory_tools import build_memory_search_spec

    registry = ToolRegistry()
    if rag_service is not None:
        registry.register(build_rag_search_spec(rag_service, max_hits=max_hits))
    if memory is not None:
        registry.register(build_memory_search_spec(memory))
    return registry
