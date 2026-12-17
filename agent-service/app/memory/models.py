from typing import Any

from pydantic import BaseModel, Field


class RememberRequest(BaseModel):
    namespace: list[str]
    text: str
    kind: str = "note"
    confidence: float = 0.7
    source: str = "agent"
    metadata: dict[str, Any] = Field(default_factory=dict)


class MemorySearchRequest(BaseModel):
    namespace: list[str]
    query: str | None = None
    limit: int = 5
    exact: bool = True


class MemoryExtractRequest(BaseModel):
    namespace: list[str]
    text: str
    kind: str = "note"
    maxItems: int = 5
    source: str = "extract"
