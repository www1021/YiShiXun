"""A2A 协议路由：Agent Card 发现 + JSON-RPC 2.0 端点（`POST /a2a`）。

最小演示支持的方法：
- `message/send`：发送教案评审消息，返回 Task（blocking 默认 true；false 时后台执行可轮询）；
- `tasks/get`：按任务 id 查询状态、历史与产物；
- `tasks/cancel`：最小 demo 不支持取消运行中的任务，返回 TaskNotCancelable 错误。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from .agent import A2AProtocolError, LessonReviewAgent, build_agent_card
from .team import (
    SUB_SKILL_IDS,
    TEAM_SKILL_ID,
    TeamOrchestrator,
    build_team_agent_skills,
)

router = APIRouter(tags=["a2a"])

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
TASK_NOT_FOUND = -32001
TASK_NOT_CANCELABLE = -32002


def _agent(request: Request) -> LessonReviewAgent:
    settings = getattr(request.app.state, "settings", None)
    if settings is not None and not getattr(settings, "agent_a2a_enabled", True):
        raise HTTPException(status_code=404, detail="A2A endpoint is disabled")
    agent = getattr(request.app.state, "a2a", None)
    if agent is None:
        raise HTTPException(status_code=503, detail="A2A agent is not configured")
    return agent


def _team(request: Request) -> TeamOrchestrator | None:
    agent = getattr(request.app.state, "a2a_team", None)
    return agent if isinstance(agent, TeamOrchestrator) else None


def _message_skill(params: dict[str, Any]) -> str:
    message = params.get("message")
    parts = message.get("parts") if isinstance(message, dict) else None
    if not isinstance(parts, list):
        return ""
    for part in parts:
        if isinstance(part, dict) and str(part.get("kind") or "").lower() == "data":
            data = part.get("data")
            if isinstance(data, dict) and data.get("skill"):
                return str(data["skill"])
    return ""


@router.get("/.well-known/agent-card.json")
async def agent_card(request: Request) -> dict[str, Any]:
    _agent(request)
    settings = getattr(request.app.state, "settings", None)
    configured = str(getattr(settings, "agent_a2a_public_url", "") or "").strip().rstrip("/")
    public_url = configured or str(request.base_url).rstrip("/")
    card = build_agent_card(public_url)
    if _team(request) is not None:
        card["skills"] = list(card.get("skills") or []) + build_team_agent_skills()
        card["description"] += (
            " 同时提供主对话多智能体协同：学情分析、教研评审、资源检索三个子智能体并行工作并聚合。"
        )
    return card


def _rpc_result(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _rpc_error(request_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _task_id_from(params: dict[str, Any]) -> str:
    return str(params.get("id") or params.get("taskId") or "").strip()


@router.post("/a2a")
async def a2a_rpc(request: Request) -> dict[str, Any]:
    agent = _agent(request)
    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        return _rpc_error(None, PARSE_ERROR, "Parse error: 请求体不是合法 JSON")
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        request_id = payload.get("id") if isinstance(payload, dict) else None
        return _rpc_error(request_id, INVALID_REQUEST, "Invalid Request: 需要 JSON-RPC 2.0 对象")
    request_id = payload.get("id")
    method = str(payload.get("method") or "")
    params = payload.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _rpc_error(request_id, INVALID_PARAMS, "Invalid params: params 必须是对象")

    try:
        if method == "message/send":
            skill = _message_skill(params)
            team = _team(request)
            if team is not None and skill in (TEAM_SKILL_ID, *SUB_SKILL_IDS):
                task = await team.handle_message_send(params)
            else:
                task = await agent.handle_message_send(params)
            return _rpc_result(request_id, task)
        if method == "tasks/get":
            task_id = _task_id_from(params)
            if not task_id:
                return _rpc_error(request_id, INVALID_PARAMS, "Invalid params: 缺少任务 id")
            task = agent.get_task(task_id)
            team = _team(request)
            if task is None and team is not None:
                task = team.get_task(task_id)
            if task is None:
                return _rpc_error(
                    request_id, TASK_NOT_FOUND, "Task not found", {"taskId": task_id}
                )
            return _rpc_result(request_id, task)
        if method == "tasks/cancel":
            task_id = _task_id_from(params)
            task = agent.get_task(task_id) if task_id else None
            if task is None:
                return _rpc_error(
                    request_id, TASK_NOT_FOUND, "Task not found", {"taskId": task_id}
                )
            return _rpc_error(
                request_id,
                TASK_NOT_CANCELABLE,
                "Task cannot be canceled: 最小 demo 不支持取消运行中的任务",
                {"taskId": task_id, "state": (task.get("status") or {}).get("state")},
            )
        return _rpc_error(request_id, METHOD_NOT_FOUND, f"Method not found: {method}")
    except A2AProtocolError as exc:
        return _rpc_error(request_id, exc.code, exc.message, exc.data)
    except Exception as exc:  # noqa: BLE001 - JSON-RPC 内部错误统一返回 error 对象
        return _rpc_error(request_id, INTERNAL_ERROR, f"Internal error: {exc}")
