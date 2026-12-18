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
    kinds: list[str] | None = None
    track: bool = False


class MemoryExtractRequest(BaseModel):
    namespace: list[str]
    text: str
    kind: str = "note"
    maxItems: int = 5
    source: str = "extract"
    user: bool = False


class MemoryUpdateRequest(BaseModel):
    namespace: list[str]
    text: str | None = None
    kind: str | None = None
    metadata: dict[str, Any] | None = None


class MemorySettingsRequest(BaseModel):
    enabled: bool


class MemoryIngestRequest(BaseModel):
    text: str
    namespace: list[str] = Field(default_factory=lambda: ["user", "default"])
    source: str = "explicit"


class MemoryProfileRequest(BaseModel):
    content: str


class MemoryProfileRefreshRequest(BaseModel):
    force: bool = False
