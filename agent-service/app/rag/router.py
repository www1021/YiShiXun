from typing import Any

from fastapi import APIRouter, HTTPException, Request

from .models import RagIngestFromNodeRequest, RagIngestRequest, RagSearchRequest
from .service import RagError, RagService

router = APIRouter(prefix="/rag", tags=["rag"])


def _service(request: Request) -> RagService:
    service = getattr(request.app.state, "rag", None)
    if service is None:
        raise HTTPException(status_code=503, detail="rag service is not initialized")
    return service


def _translate(error: RagError) -> HTTPException:
    return HTTPException(status_code=error.status_code, detail=str(error))


@router.post("/search")
async def search(payload: RagSearchRequest, request: Request) -> dict[str, Any]:
    try:
        return await _service(request).search(payload)
    except RagError as error:
        raise _translate(error) from error


@router.post("/ingest")
async def ingest(payload: RagIngestRequest, request: Request) -> dict[str, Any]:
    try:
        return await _service(request).ingest(payload)
    except RagError as error:
        raise _translate(error) from error


@router.post("/ingest-from-node")
async def ingest_from_node(payload: RagIngestFromNodeRequest, request: Request) -> dict[str, Any]:
    try:
        return await _service(request).ingest_from_node(payload)
    except RagError as error:
        raise _translate(error) from error


@router.post("/reindex")
async def reindex(request: Request) -> dict[str, Any]:
    try:
        return await _service(request).reindex_from_node()
    except RagError as error:
        raise _translate(error) from error


@router.delete("/documents/{document_id}")
async def delete_document(document_id: str, request: Request) -> dict[str, Any]:
    try:
        return await _service(request).delete_document(document_id)
    except RagError as error:
        raise _translate(error) from error


@router.get("/stats")
async def stats(request: Request) -> dict[str, Any]:
    try:
        return await _service(request).stats()
    except RagError as error:
        raise _translate(error) from error


@router.get("/documents")
async def list_documents(request: Request) -> dict[str, Any]:
    return {"documents": _service(request).db.list_documents()}
