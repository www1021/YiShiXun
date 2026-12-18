"""A2A（Agent-to-Agent）最小演示：把备课 critic 包装为「教研评审 Agent」。

对外暴露 Agent Card（`/.well-known/agent-card.json`）与 JSON-RPC 端点（`POST /a2a`），
支持 `message/send`、`tasks/get`、`tasks/cancel`，返回带状态流转的 Task 与 Artifact。
这是协议演示，不在产品主链路中；课堂 / 教案仍走内部工作流与 MCP 工具。
"""

from .agent import (
    A2A_PROTOCOL_VERSION,
    SKILL_ID,
    A2AProtocolError,
    LessonReviewAgent,
    TaskStore,
    build_agent_card,
    create_a2a_agent,
)
from .router import router

__all__ = [
    "A2A_PROTOCOL_VERSION",
    "SKILL_ID",
    "A2AProtocolError",
    "LessonReviewAgent",
    "TaskStore",
    "build_agent_card",
    "create_a2a_agent",
    "router",
]
