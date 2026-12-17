from typing import Any, Literal

from pydantic import BaseModel, Field


class LessonInput(BaseModel):
    subject: str
    grade: str = ""
    topic: str
    duration: str = "1课时"
    textbookContext: str = ""
    studentProfile: str = ""
    knowledgeBaseIds: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)


class LessonDraftRequest(BaseModel):
    input: LessonInput
    mode: Literal["generate", "refine"] = "generate"
    currentDraft: dict[str, Any] | None = None
    maxRevisions: int = Field(default=1, ge=0, le=3)
    qualityThreshold: float = Field(default=80.0, ge=0, le=100)
