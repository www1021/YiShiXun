from typing import Any

from fastapi import APIRouter, HTTPException, Request

from ..graphs.classroom_thread import ClassroomAgentError, ClassroomAgentRuntime
from ..identity import resolve_user_id
from .models import ClassroomControlRequest, ClassroomSessionRequest, ClassroomTurnRequest

router = APIRouter(prefix="/agent/classroom", tags=["classroom-agent"])


def _runtime(request: Request) -> ClassroomAgentRuntime:
    runtime = getattr(request.app.state, "classroom", None)
    if runtime is None:
        raise HTTPException(status_code=503, detail="classroom runtime is not initialized")
    return runtime


def _translate(error: ClassroomAgentError) -> HTTPException:
    return HTTPException(status_code=error.status_code, detail=str(error))


@router.post("/session")
async def start_session(payload: ClassroomSessionRequest, request: Request) -> dict[str, Any]:
    try:
        return await _runtime(request).start_session(payload)
    except ClassroomAgentError as error:
        raise _translate(error) from error


@router.post("/turn")
async def run_turn(payload: ClassroomTurnRequest, request: Request) -> dict[str, Any]:
    try:
        return await _runtime(request).run_turn(payload, user_id=resolve_user_id(request))
    except ClassroomAgentError as error:
        raise _translate(error) from error


@router.post("/control")
async def control(payload: ClassroomControlRequest, request: Request) -> dict[str, Any]:
    try:
        return await _runtime(request).control(payload)
    except ClassroomAgentError as error:
        raise _translate(error) from error


@router.get("/sessions/{session_id}/state")
async def get_state(session_id: str, request: Request) -> dict[str, Any]:
    try:
        return await _runtime(request).get_state(session_id)
    except ClassroomAgentError as error:
        raise _translate(error) from error
