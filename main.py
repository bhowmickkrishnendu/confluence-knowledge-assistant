"""
main.py
-------
FastAPI application entry point.

Startup sequence:
  1. Load config from .env
  2. Initialise VectorStore (loads ChromaDB from disk if it exists)
  3. Initialise RAGEngine (loads Gemini client)
  4. Start background scheduler (incremental reindex on cron)
  5. Register all API routes
  6. Serve with uvicorn

Run:
    uvicorn main:app --host 0.0.0.0 --port 8000
    uvicorn main:app --host 0.0.0.0 --port 8000 --reload   # dev mode
"""

# --- SQLite compatibility patch (MUST BE FIRST) ---
# Some Linux hosts ship an old sqlite3 that can break ChromaDB.
# Use bundled pysqlite3 when available, otherwise fall back to stdlib sqlite3.
import sys
try:
    import pysqlite3  # type: ignore
    sys.modules["sqlite3"] = pysqlite3
except ModuleNotFoundError:
    pass
# --------------------------------------------------

import os
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# Ensure HF_HOME is set early so transformers / sentence-transformers
# will pick up the configured model cache directory before they are imported.
model_cache = os.environ.get('MODEL_CACHE_DIR')
if not model_cache and os.path.exists('.env'):
    try:
        with open('.env', 'r', encoding='utf-8') as f:
            for ln in f:
                if ln.strip().startswith('MODEL_CACHE_DIR='):
                    model_cache = ln.split('=', 1)[1].strip().strip('"').strip("'")
                    break
    except Exception:
        model_cache = None

if not model_cache:
    model_cache = './model_cache'

os.environ.setdefault('HF_HOME', os.path.abspath(model_cache))

from app.config import settings
from app.logger import logger
from app.vector_store import VectorStore   # now safe
from app.rag_engine import RAGEngine
from app.api import router, set_shared_state
from app.scheduler import start_scheduler, stop_scheduler

#
# -- LIFESPAN (startup / shutdown) -------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Code here runs ONCE when the server starts (before any requests).
    The `yield` marks the boundary  -  code after runs on shutdown.
    """
    logger.info("=" * 60)
    logger.info("  Confluence RAG API starting up")
    logger.info(f"  Spaces: {settings.confluence_space_keys}")
    logger.info(f"  Reindex cron: {settings.reindex_cron} UTC")
    logger.info("=" * 60)

    # Ensure data and logs directories exist
    os.makedirs("./data", exist_ok=True)
    os.makedirs("./logs", exist_ok=True)

    # Auth / persistence configuration sanity checks
    if settings.supabase_configured:
        logger.info("Supabase configured - auth, conversation memory, feedback and analytics enabled")
    else:
        logger.warning(
            "Supabase NOT configured - login, conversation memory, feedback and "
            "analytics are disabled (search still works)"
        )
    if settings.auth_enabled and not settings.supabase_jwt_secret and not settings.supabase_url:
        logger.error(
            "AUTH_ENABLED is true but neither SUPABASE_JWT_SECRET nor SUPABASE_URL is set - "
            "protected endpoints will reject all requests. Set SUPABASE_JWT_SECRET, "
            "SUPABASE_URL, or AUTH_ENABLED=false."
        )

    # Initialise vector store (loads existing index from disk)
    vs = VectorStore()
    logger.info(f"Vector store loaded - {vs.count()} chunks currently indexed")

    # Initialise RAG engine
    rag = RAGEngine(vector_store=vs)

    # Pass shared state to API layer
    set_shared_state(rag_engine=rag, vector_store=vs)

    # Start background reindex scheduler
    start_scheduler()

    if vs.count() == 0:
        logger.warning(
            "Vector store is empty. "
            "POST to /index/full to crawl and index your Confluence spaces."
        )

    yield  # <- server is running and serving requests here

    # -- SHUTDOWN -------------------------------------------------------------
    logger.info("Shutting down - stopping scheduler")
    stop_scheduler()
    logger.info("Confluence RAG API stopped")


# -- CREATE APP --------------------------------------------------------------

app = FastAPI(
    title       = "Confluence RAG API",
    description = (
        "Ask questions about your internal ITES documentation. "
        "Answers are grounded in Confluence pages with direct source URLs."
    ),
    version     = "1.0.0",
    lifespan    = lifespan,
    docs_url    = "/docs",       # Swagger UI
    redoc_url   = "/redoc",      # ReDoc UI
)

# Allow all origins - restrict this in production to your UI's domain
app.add_middleware(
    CORSMiddleware,
    allow_origins     = ["*"],
    allow_credentials = True,
    allow_methods     = ["*"],
    allow_headers     = ["*"],
)

# Register routes
app.include_router(router)

logger.info("FastAPI app created - routes registered")
