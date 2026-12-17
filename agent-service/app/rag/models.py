from typing import Any

from pydantic import BaseModel, Field


class RagIngestRequest(BaseModel):
    baseId: str
    baseName: str = ""
    documentId: str
    documentName: str = ""
    text: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    force: bool = False


class RagIngestFromNodeRequest(BaseModel):
    documentId: str
    force: bool = False


class RagSearchRequest(BaseModel):
    query: str = ""
    baseIds: list[str] | None = None
    topK: int | None = None
    minScore: float | None = None
