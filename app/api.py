"""
app/api.py
----------
All FastAPI route definitions.

Endpoints:
  GET  /health                     ->  liveness probe
  GET  /status                     ->  index stats + scheduler info
  POST /search                     ->  main RAG query (your UI will call this)
  POST /index/full                 ->  trigger full reindex (admin)
  POST /index/incremental          ->  trigger incremental reindex (admin)
  POST /index/page/{page_id}       ->  reindex a single page (admin)
  GET  /index/pages                ->  list all indexed pages
  DELETE /index/page/{page_id}     ->  remove a page from the index
"""

from fastapi import APIRouter, HTTPException, BackgroundTasks, Query
from pydantic import BaseModel, Field
from typing import Optional, List
import threading

from app.logger import logger

router = APIRouter()

# -- Shared state (set during app startup in main.py) -------------------------
_rag_engine   = None
_vector_store = None
_index_lock   = threading.Lock()   # prevent concurrent reindexes


def set_shared_state(rag_engine, vector_store):
    global _rag_engine, _vector_store
    _rag_engine   = rag_engine
    _vector_store = vector_store


# -- REQUEST / RESPONSE MODELS -------------------------------------------------

class SearchRequest(BaseModel):
    question:  str         = Field(..., min_length=3, max_length=1000,
                                   description="The user's question in natural language")
    top_k:     Optional[int]   = Field(None, ge=1, le=20,
                                       description="Max source chunks to retrieve (default from config)")
    space_key: Optional[str]   = Field(None,
                                       description="Restrict search to one Confluence space key")
    min_score: Optional[float] = Field(None, ge=0.0, le=1.0,
                                       description="Minimum relevance score threshold (0 - 1)")

class SourceReference(BaseModel):
    title:     str
    url:       str
    space_key: str
    score:     float

class SearchResponse(BaseModel):
    answer:             str
    sources:            List[SourceReference]
    chunks_used:        int
    total_chunks_found: int

class IndexStatusResponse(BaseModel):
    index:     dict
    scheduler: dict
    vector_store: dict


# -- ROUTES --------------------------------------------------------------------

@router.get("/health", tags=["Health"])
def health():
    """Liveness probe  -  returns 200 if the server is running."""
    return {"status": "ok"}


@router.get("/status", response_model=IndexStatusResponse, tags=["Status"])
def status():
    """
    Returns the current state of:
    - The index (last run time, page/chunk counts, errors)
    - The scheduler (next run time, cron expression)
    - The vector store (live chunk count)
    """
    from app.indexer import get_index_status
    from app.scheduler import get_scheduler_status

    vs_count = _vector_store.count() if _vector_store else -1

    return {
        "index":        get_index_status(),
        "scheduler":    get_scheduler_status(),
        "vector_store": {"live_chunk_count": vs_count},
    }


@router.post("/search", response_model=SearchResponse, tags=["Search"])
def search(req: SearchRequest):
    """
    Main endpoint: ask a question, get a grounded answer from Confluence docs.

    The answer cites which Confluence pages it used, with direct URLs.
    """
    if _rag_engine is None:
        raise HTTPException(
            status_code=503,
            detail="RAG engine not initialised. Run /index/full first."
        )

    if _vector_store.count() == 0:
        raise HTTPException(
            status_code=503,
            detail="No documents indexed yet. POST to /index/full to start indexing."
        )

    try:
        result = _rag_engine.query(
            question  = req.question,
            top_k     = req.top_k,
            space_key = req.space_key,
            min_score = req.min_score,
        )
    except Exception as e:
        logger.error(f"Search error: {e}")
        raise HTTPException(status_code=500, detail=f"Search failed: {str(e)}")

    return SearchResponse(
        answer             = result["answer"],
        sources            = [SourceReference(**s) for s in result["sources"]],
        chunks_used        = result["chunks_used"],
        total_chunks_found = result["total_chunks_found"],
    )


@router.post("/index/full", tags=["Admin - Indexing"])
def trigger_full_index(background_tasks: BackgroundTasks):
    """
    Trigger a full reindex of all Confluence spaces.
    Runs in the background  -  returns immediately.
    Use GET /status to monitor progress.

    WARNING: Clears the existing index before re-crawling.
    """
    if not _index_lock.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail="An indexing job is already running. Check /status for progress."
        )

    def _run():
        from app.indexer import run_full_index
        try:
            run_full_index(vector_store=_vector_store)
        finally:
            _index_lock.release()

    background_tasks.add_task(_run)
    return {"message": "Full reindex started in background. Poll GET /status for progress."}


@router.post("/index/incremental", tags=["Admin - Indexing"])
def trigger_incremental_index(background_tasks: BackgroundTasks):
    """
    Trigger an incremental reindex  -  only pages modified since last run.
    Much faster than a full reindex. Safe to run anytime.
    """
    if not _index_lock.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail="An indexing job is already running."
        )

    def _run():
        from app.indexer import run_incremental_index
        try:
            run_incremental_index(vector_store=_vector_store)
        finally:
            _index_lock.release()

    background_tasks.add_task(_run)
    return {"message": "Incremental reindex started in background. Poll GET /status."}


@router.post("/index/page/{page_id}", tags=["Admin - Indexing"])
def reindex_single_page(page_id: str):
    """
    Re-index a single Confluence page by its page ID.
    Use this immediately after editing an important page.
    """
    from app.indexer import index_single_page
    try:
        result = index_single_page(page_id, vector_store=_vector_store)
        return result
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"Single page reindex error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/index/pages", tags=["Admin - Indexing"])
def list_indexed_pages(
    space_key: Optional[str] = Query(None, description="Filter by space key")
):
    """
    List all Confluence pages currently in the index.
    Optionally filter by space key.
    """
    if _vector_store is None:
        raise HTTPException(status_code=503, detail="Vector store not ready.")

    pages = _vector_store.list_indexed_pages()
    if space_key:
        pages = [p for p in pages if p.get("space_key") == space_key]

    return {
        "total": len(pages),
        "pages": sorted(pages, key=lambda p: p.get("title", ""))
    }


@router.delete("/index/page/{page_id}", tags=["Admin - Indexing"])
def remove_page_from_index(page_id: str):
    """
    Remove a page from the index (e.g., if it was deleted from Confluence).
    Does NOT delete the page from Confluence itself.
    """
    if _vector_store is None:
        raise HTTPException(status_code=503, detail="Vector store not ready.")

    deleted = _vector_store.delete_page(page_id)
    return {"page_id": page_id, "chunks_deleted": deleted}
