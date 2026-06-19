"""
app/api.py
----------
All FastAPI route definitions.

Public:
  GET  /health                     ->  liveness probe (no auth)
  POST /auth/login                 ->  exchange email+password for a token

Authenticated (Bearer token required when AUTH_ENABLED=true):
  GET  /status                     ->  index stats + scheduler info
  POST /search                     ->  main RAG query (conversation-aware)
  POST /feedback                   ->  thumbs up/down + optional correction
  GET  /conversations              ->  list the caller's conversations
  GET  /conversations/{id}         ->  full message history of a conversation
  GET  /analytics/summary          ->  totals + success rate
  GET  /analytics/top-topics       ->  most-searched questions
  GET  /analytics/failed-searches  ->  questions that returned no answer
  GET  /analytics/missing-knowledge->  topics never successfully answered
  POST /index/full                 ->  trigger full reindex (admin)
  POST /index/incremental          ->  trigger incremental reindex (admin)
  POST /index/page/{page_id}       ->  reindex a single page (admin)
  GET  /index/pages                ->  list all indexed pages
  DELETE /index/page/{page_id}     ->  remove a page from the index
"""

from fastapi import APIRouter, HTTPException, BackgroundTasks, Query, Depends
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any, Literal
import threading

from app.config import settings
from app.logger import logger
from app.auth import get_current_user, login as auth_login
from app import store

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

class LoginRequest(BaseModel):
    email:    str = Field(..., description="Supabase user email")
    password: str = Field(..., min_length=1, description="Supabase user password")

class SearchRequest(BaseModel):
    question:  str         = Field(..., min_length=3, max_length=1000,
                                   description="The user's question in natural language")
    top_k:     Optional[int]   = Field(None, ge=1, le=20,
                                       description="Max source chunks to retrieve (default from config)")
    space_key: Optional[str]   = Field(None,
                                       description="Restrict search to one Confluence space key")
    min_score: Optional[float] = Field(None, ge=0.0, le=1.0,
                                       description="Minimum relevance score threshold (0 - 1)")
    conversation_id: Optional[str] = Field(None,
                                       description="Continue an existing conversation (omit to start a new one)")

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
    conversation_id:    Optional[str] = None
    message_id:         Optional[str] = None

class FeedbackRequest(BaseModel):
    message_id: str                       = Field(..., description="ID of the assistant message being rated")
    rating:     Literal["up", "down"]     = Field(..., description="Thumbs up or down")
    correction: Optional[str]             = Field(None, max_length=5000,
                                                  description="Optional corrected/expected answer")

class IndexStatusResponse(BaseModel):
    index:        dict
    scheduler:    dict
    vector_store: dict


# -- PUBLIC ROUTES -------------------------------------------------------------

@router.get("/health", tags=["Health"])
def health():
    """Liveness probe  -  returns 200 if the server is running. No auth."""
    return {"status": "ok"}


@router.post("/auth/login", tags=["Auth"])
def login(req: LoginRequest):
    """
    Log in with a Supabase email + password and receive an access token.
    Use the returned `access_token` as `Authorization: Bearer <token>` on all
    other endpoints. There is no public sign-up - users are provisioned in the
    Supabase dashboard.
    """
    return auth_login(req.email, req.password)


# -- SEARCH --------------------------------------------------------------------

@router.post("/search", response_model=SearchResponse, tags=["Search"])
def search(req: SearchRequest, user: Dict[str, Any] = Depends(get_current_user)):
    """
    Main endpoint: ask a question, get a grounded answer from Confluence docs.

    Conversation-aware: pass `conversation_id` to continue a thread (prior turns
    are used as context). The response returns the conversation_id and the
    assistant message_id (use the latter with POST /feedback).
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

    # Conversation memory: pull recent turns for context on follow-ups.
    history = store.get_recent_messages(
        req.conversation_id, settings.conversation_history_turns
    ) if req.conversation_id else []

    try:
        result = _rag_engine.query(
            question  = req.question,
            top_k     = req.top_k,
            space_key = req.space_key,
            min_score = req.min_score,
            history   = history,
        )
    except Exception as e:
        logger.error(f"Search error: {e}")
        raise HTTPException(status_code=500, detail=f"Search failed: {str(e)}")

    # Persist conversation + analytics (best-effort; no-ops without Supabase).
    conversation_id = req.conversation_id or store.create_conversation(
        user.get("user_id"), title=req.question
    )
    store.add_message(conversation_id, "user", req.question)
    message_id = store.add_message(
        conversation_id, "assistant", result["answer"], sources=result["sources"]
    )

    answered  = result["chunks_used"] > 0
    top_score = max((s["score"] for s in result["sources"]), default=0.0)
    store.log_query(
        user_id            = user.get("user_id"),
        question           = req.question,
        answered           = answered,
        chunks_used        = result["chunks_used"],
        total_chunks_found = result["total_chunks_found"],
        top_score          = top_score,
        space_key          = req.space_key,
        conversation_id    = conversation_id,
    )

    return SearchResponse(
        answer             = result["answer"],
        sources            = [SourceReference(**s) for s in result["sources"]],
        chunks_used        = result["chunks_used"],
        total_chunks_found = result["total_chunks_found"],
        conversation_id    = conversation_id,
        message_id         = message_id,
    )


# -- FEEDBACK ------------------------------------------------------------------

@router.post("/feedback", tags=["Feedback"])
def submit_feedback(req: FeedbackRequest, user: Dict[str, Any] = Depends(get_current_user)):
    """
    Record a thumbs up/down for an assistant answer, with an optional correction.
    Corrections are stored for future retrieval-tuning (not yet used live).
    """
    if not settings.supabase_configured:
        raise HTTPException(
            status_code=503,
            detail="Feedback storage is not configured (Supabase not set up)."
        )
    feedback_id = store.add_feedback(
        message_id = req.message_id,
        user_id    = user.get("user_id"),
        rating     = req.rating,
        correction = req.correction,
    )
    if feedback_id is None:
        raise HTTPException(status_code=500, detail="Could not record feedback.")
    return {"id": feedback_id, "status": "recorded"}


# -- CONVERSATIONS -------------------------------------------------------------

@router.get("/conversations", tags=["Conversations"])
def list_conversations(
    limit: int = Query(50, ge=1, le=200),
    user: Dict[str, Any] = Depends(get_current_user),
):
    """List the caller's conversations, most recent first."""
    convos = store.list_conversations(user.get("user_id"), limit=limit)
    return {"total": len(convos), "conversations": convos}


@router.get("/conversations/{conversation_id}", tags=["Conversations"])
def get_conversation(
    conversation_id: str,
    user: Dict[str, Any] = Depends(get_current_user),
):
    """Return the full message history of a conversation (chronological)."""
    return store.get_conversation(conversation_id, user_id=user.get("user_id"))


# -- ANALYTICS -----------------------------------------------------------------

@router.get("/analytics/summary", tags=["Analytics"])
def analytics_summary(
    days: int = Query(30, ge=1, le=365),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    """Overall query totals and success rate over the window."""
    return store.analytics_summary(days)


@router.get("/analytics/top-topics", tags=["Analytics"])
def analytics_top_topics(
    days:  int = Query(30, ge=1, le=365),
    limit: int = Query(20, ge=1, le=100),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    """Most-searched questions (with answered/failed tallies)."""
    return {"window_days": days, "topics": store.top_questions(days, limit)}


@router.get("/analytics/failed-searches", tags=["Analytics"])
def analytics_failed_searches(
    days:  int = Query(30, ge=1, le=365),
    limit: int = Query(20, ge=1, le=100),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    """Questions that most often returned no answer."""
    return {"window_days": days, "failed_searches": store.failed_searches(days, limit)}


@router.get("/analytics/missing-knowledge", tags=["Analytics"])
def analytics_missing_knowledge(
    days:  int = Query(30, ge=1, le=365),
    limit: int = Query(20, ge=1, le=100),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    """Topics asked about but never successfully answered (knowledge gaps)."""
    return {"window_days": days, "missing_knowledge": store.missing_knowledge(days, limit)}


# -- STATUS --------------------------------------------------------------------

@router.get("/status", response_model=IndexStatusResponse, tags=["Status"])
def status(_user: Dict[str, Any] = Depends(get_current_user)):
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


# -- ADMIN: INDEXING -----------------------------------------------------------

@router.post("/index/full", tags=["Admin - Indexing"])
def trigger_full_index(
    background_tasks: BackgroundTasks,
    _user: Dict[str, Any] = Depends(get_current_user),
):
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
def trigger_incremental_index(
    background_tasks: BackgroundTasks,
    _user: Dict[str, Any] = Depends(get_current_user),
):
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
def reindex_single_page(
    page_id: str,
    _user: Dict[str, Any] = Depends(get_current_user),
):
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
    space_key: Optional[str] = Query(None, description="Filter by space key"),
    _user: Dict[str, Any] = Depends(get_current_user),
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
def remove_page_from_index(
    page_id: str,
    _user: Dict[str, Any] = Depends(get_current_user),
):
    """
    Remove a page from the index (e.g., if it was deleted from Confluence).
    Does NOT delete the page from Confluence itself.
    """
    if _vector_store is None:
        raise HTTPException(status_code=503, detail="Vector store not ready.")

    deleted = _vector_store.delete_page(page_id)
    return {"page_id": page_id, "chunks_deleted": deleted}
