"""LangGraph checkpoint 存储：AsyncSqliteSaver + aiosqlite。

checkpoint、长期记忆 Store 与 RAG 索引元数据共用 `agent_runtime.db`（见 `Settings.runtime_db_path`），
通过 WAL + 短事务避免多连接写冲突。
"""

from __future__ import annotations

from pathlib import Path

import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver


async def open_checkpointer(db_path: Path) -> tuple[aiosqlite.Connection, AsyncSqliteSaver]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = await aiosqlite.connect(str(db_path))
    return connection, AsyncSqliteSaver(connection)


__all__ = ["open_checkpointer"]
