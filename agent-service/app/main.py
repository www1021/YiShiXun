import importlib.metadata
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .a2a import create_a2a_agent, create_team_orchestrator
from .a2a import router as a2a_router
from .agents.router import router as classroom_router
from .config import get_settings
from .graphs.classroom_thread import create_classroom_runtime
from .graphs.lesson_workflow import build_lesson_graph
from .llm.ollama_chat import OllamaChatClient
from .mcp_client.client import create_mcp_registry
from .mcp_client.knowledge import build_mcp_knowledge_source
from .mcp_client.router import router as mcp_router
from .memory.router import router as memory_router
from .memory.store import MemoryStore
from .observability import (
    init_observability,
    is_observability_enabled,
    shutdown_observability,
)
from .rag.router import router as rag_router
from .rag.service import create_rag_service
from .tools import create_default_registry
from .tools.router import router as tools_router
from .workflows.router import router as lesson_router


def _package_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    settings.agent_data_dir.mkdir(parents=True, exist_ok=True)
    init_observability(settings)
    app.state.settings = settings
    app.state.rag = create_rag_service(settings)
    app.state.memory = await MemoryStore.create(
        settings.agent_memory_db_path,
        min_confidence=settings.agent_memory_min_confidence,
        max_per_namespace=settings.agent_memory_max_per_namespace,
        embedder=app.state.rag.embedder if settings.agent_memory_vector_enabled else None,
        vector_weight=settings.agent_memory_vector_weight,
        min_vector_score=settings.agent_memory_min_vector_score,
    )
    app.state.tools = create_default_registry(
        rag_service=app.state.rag,
        memory=app.state.memory,
        max_hits=5,
    )
    rag_search_tool = app.state.tools.get("rag_search").handler
    app.state.memory_llm = OllamaChatClient(
        base_url=settings.ollama_root,
        model=settings.ollama_model,
        timeout_s=settings.agent_classroom_llm_timeout_s,
    )
    app.state.mcp = create_mcp_registry(settings)
    app.state.external_knowledge = build_mcp_knowledge_source(app.state.mcp, settings)
    external_search = (
        app.state.external_knowledge.search if app.state.external_knowledge is not None else None
    )
    app.state.classroom = await create_classroom_runtime(
        settings,
        memory=app.state.memory,
        search=rag_search_tool.search,
        external_search=external_search,
    )
    app.state.lesson_llm = OllamaChatClient(
        base_url=settings.ollama_root,
        model=settings.ollama_model,
        timeout_s=settings.agent_lesson_llm_timeout_s,
    )
    app.state.lesson_workflow = build_lesson_graph(
        llm=app.state.lesson_llm,
        search=rag_search_tool.search,
        external_search=external_search,
        memory=app.state.memory,
        memory_top_k=settings.agent_memory_user_top_k,
    )
    app.state.a2a = create_a2a_agent(settings, llm=app.state.lesson_llm)
    if getattr(settings, "agent_a2a_enabled", True):
        from types import SimpleNamespace

        app.state.a2a_team = create_team_orchestrator(
            SimpleNamespace(
                memory=app.state.memory,
                rag=app.state.rag,
                llm=app.state.memory_llm,
                external_search=external_search,
            ),
            store=app.state.a2a.store if app.state.a2a is not None else None,
        )
    else:
        app.state.a2a_team = None
    try:
        yield
    finally:
        await app.state.classroom.close()
        await app.state.memory.close()
        await app.state.rag.close()
        shutdown_observability()


app = FastAPI(
    title="YiShiXun Agent Service",
    version=get_settings().service_version,
    lifespan=lifespan,
)
app.include_router(rag_router)
app.include_router(classroom_router)
app.include_router(memory_router)
app.include_router(lesson_router)
app.include_router(mcp_router)
app.include_router(a2a_router)
app.include_router(tools_router)


@app.get("/health")
async def health() -> dict[str, object]:
    settings = get_settings()
    db_path = settings.runtime_db_path
    db_ok = True
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db_path) as conn:
            conn.execute("select 1")
    except sqlite3.Error:
        db_ok = False
    return {
        "ok": db_ok,
        "service": settings.service_name,
        "version": settings.service_version,
        "langgraph": _package_version("langgraph"),
        "runtimeDb": str(db_path),
        "memoryDb": str(settings.agent_memory_db_path),
        "ragDb": str(settings.rag_db_path),
        "qdrantMode": (settings.qdrant_mode or "server").strip().lower(),
        "observability": {"langfuse": is_observability_enabled()},
        "rag": {
            "collection": settings.qdrant_collection,
            "embeddingModel": settings.agent_embedding_model,
            "embeddingDim": settings.agent_embedding_dim,
        },
        "memory": {
            "vectorEnabled": settings.agent_memory_vector_enabled,
            "vectorModel": (
                settings.agent_embedding_model if settings.agent_memory_vector_enabled else None
            ),
            "minVectorScore": settings.agent_memory_min_vector_score,
            "vectorWeight": settings.agent_memory_vector_weight,
            "autoExtract": settings.agent_memory_auto_extract_enabled,
            "userTopK": settings.agent_memory_user_top_k,
        },
        "a2a": {
            "enabled": settings.agent_a2a_enabled,
            "endpoint": "/a2a",
            "agentCard": "/.well-known/agent-card.json",
            "skill": "lesson_review",
        },
    }
