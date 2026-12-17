import importlib.metadata
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .agents.classroom_thread import create_classroom_runtime
from .agents.router import router as classroom_router
from .config import get_settings
from .llm.ollama_chat import OllamaChatClient
from .mcp_client.client import create_mcp_client
from .mcp_client.router import router as mcp_router
from .memory.router import router as memory_router
from .memory.store import MemoryStore
from .rag.router import router as rag_router
from .rag.service import create_rag_service
from .workflows.lesson_workflow import build_lesson_graph
from .workflows.router import router as lesson_router


def _rag_search_fn(rag_service, settings, *, max_hits: int):
    async def search(query: str, base_ids: list[str], top_k: int):
        from .rag.models import RagSearchRequest

        result = await rag_service.search(
            RagSearchRequest(query=query, baseIds=base_ids, topK=min(top_k, max_hits))
        )
        return [
            {
                "documentName": citation.get("documentName"),
                "headingPath": citation.get("headingPath"),
                "snippet": citation.get("snippet"),
                "score": citation.get("score"),
            }
            for citation in result.get("citations", [])
        ]

    return search


def _package_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    settings.agent_data_dir.mkdir(parents=True, exist_ok=True)
    app.state.settings = settings
    app.state.rag = create_rag_service(settings)
    app.state.memory = await MemoryStore.create(
        settings.agent_memory_db_path,
        min_confidence=settings.agent_memory_min_confidence,
        max_per_namespace=settings.agent_memory_max_per_namespace,
    )
    app.state.memory_llm = OllamaChatClient(
        base_url=settings.ollama_root,
        model=settings.ollama_model,
        timeout_s=settings.agent_classroom_llm_timeout_s,
    )
    app.state.classroom = await create_classroom_runtime(
        settings, rag_service=app.state.rag, memory=app.state.memory
    )
    app.state.mcp = create_mcp_client(settings)
    app.state.lesson_llm = app.state.memory_llm
    app.state.lesson_workflow = build_lesson_graph(
        llm=app.state.lesson_llm,
        search=_rag_search_fn(app.state.rag, settings, max_hits=5),
    )
    try:
        yield
    finally:
        await app.state.classroom.close()
        await app.state.memory.close()
        await app.state.rag.close()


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
        "rag": {
            "collection": settings.qdrant_collection,
            "embeddingModel": settings.agent_embedding_model,
            "embeddingDim": settings.agent_embedding_dim,
        },
    }
