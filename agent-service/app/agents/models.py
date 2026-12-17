from typing import Any, Literal

from pydantic import BaseModel, Field


class ClassroomSessionRequest(BaseModel):
    sessionId: str
    state: dict[str, Any] = Field(default_factory=dict)
    control: dict[str, Any] | None = None


class ClassroomTurnRequest(BaseModel):
    sessionId: str
    teacherText: str = ""
    action: dict[str, Any] = Field(default_factory=dict)
    state: dict[str, Any] = Field(default_factory=dict)
    control: dict[str, Any] | None = None
    targetStudentId: str | None = None


class ClassroomControlRequest(BaseModel):
    sessionId: str
    action: Literal["pause", "resume", "steer", "clear_steer"]
    instruction: str | None = None
