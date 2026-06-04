"""
app/indexer.py
--------------
Manages the indexing lifecycle:
  - Full reindex: crawl all pages, embed, store
  - Incremental reindex: only process pages modified since last run
  - Index status tracking (timestamps, counts)

The scheduler (app/scheduler.py) calls these functions on a cron schedule.
You can also trigger them manually via the API.
"""

import json
import os
from datetime import datetime, timezone
from typing import Optional

from app.confluence_client import ConfluenceClient
from app.chunker import TextChunker
from app.vector_store import VectorStore
from app.logger import logger

STATE_FILE = "./data/index_state.json"


def _load_state() -> dict:
    """Load persisted indexing state from disk."""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "last_full_index":         None,
        "last_incremental_index":  None,
        "total_pages_indexed":     0,
        "total_chunks_indexed":    0,
        "status":                  "never_run",
        "last_error":              None,
    }


def _save_state(state: dict):
    """Persist indexing state to disk."""
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def get_index_status() -> dict:
    """Return current index state (for API /status endpoint)."""
    state = _load_state()
    # Add live chunk count from vector store
    try:
        # Prefer the shared vector store (set during app startup) to avoid
        # re-initialising the heavy SentenceTransformer model on every status call.
        try:
            from app import api as _api
            vs = getattr(_api, '_vector_store', None)
        except Exception:
            vs = None

        if vs is None:
            vs = VectorStore()

        state["live_chunk_count"] = vs.count()
    except Exception:
        state["live_chunk_count"] = -1
    return state


def run_full_index(vector_store: Optional[VectorStore] = None) -> dict:
    """
    Full reindex:
    1. Clear the existing vector store
    2. Crawl ALL pages from configured Confluence spaces
    3. Chunk and embed every page
    4. Persist to disk

    This is safe to run while the API is live  -  ChromaDB upsert is atomic.
    """
    state = _load_state()
    state["status"]     = "running_full"
    state["last_error"] = None
    _save_state(state)

    logger.info("=== Starting FULL reindex ===")
    start_time = datetime.now(timezone.utc)

    try:
        client  = ConfluenceClient()
        chunker = TextChunker()
        vs      = vector_store or VectorStore()

        # Verify connection before wiping the existing index
        if not client.test_connection():
            raise ConnectionError("Cannot connect to Confluence  -  aborting full reindex")

        vs.clear()

        pages_count  = 0
        chunks_count = 0

        for page in client.crawl():
            chunks = chunker.chunk_page(page)
            if chunks:
                vs.upsert_chunks(chunks)
                chunks_count += len(chunks)
                pages_count  += 1
                logger.info(
                    f"Indexed page [{pages_count}]: '{page.title}' "
                    f" ->  {len(chunks)} chunks"
                )

        duration = (datetime.now(timezone.utc) - start_time).seconds

        state.update({
            "last_full_index":      start_time.isoformat(),
            "total_pages_indexed":  pages_count,
            "total_chunks_indexed": chunks_count,
            "status":               "ok",
            "last_error":           None,
            "last_full_duration_s": duration,
        })
        _save_state(state)

        logger.info(
            f"=== Full reindex complete === "
            f"{pages_count} pages, {chunks_count} chunks, {duration}s"
        )
        return state

    except Exception as e:
        logger.error(f"Full reindex failed: {e}")
        state["status"]     = "error"
        state["last_error"] = str(e)
        _save_state(state)
        raise


def run_incremental_index(vector_store: Optional[VectorStore] = None) -> dict:
    """
    Incremental reindex:
    1. Read the timestamp of the last full or incremental index
    2. Ask Confluence for pages modified AFTER that timestamp
    3. Re-chunk and upsert only those pages

    Much faster than a full reindex for day-to-day updates.
    Falls back to full reindex if no previous run exists.
    """
    state = _load_state()

    # Determine since-when to look for changes
    since = state.get("last_incremental_index") or state.get("last_full_index")

    if not since:
        logger.warning("No previous index found  -  running full reindex instead")
        return run_full_index(vector_store=vector_store)

    state["status"] = "running_incremental"
    _save_state(state)

    logger.info(f"=== Starting INCREMENTAL reindex (since {since}) ===")
    start_time = datetime.now(timezone.utc)

    try:
        client  = ConfluenceClient()
        chunker = TextChunker()
        vs      = vector_store or VectorStore()

        pages_count  = 0
        chunks_count = 0

        for page in client.get_recently_modified(since_iso=since):
            # Delete old chunks for this page, then add new ones
            vs.delete_page(page.page_id)
            chunks = chunker.chunk_page(page)
            if chunks:
                vs.upsert_chunks(chunks)
                chunks_count += len(chunks)
                pages_count  += 1
                logger.info(f"Re-indexed modified page: '{page.title}'")

        duration = (datetime.now(timezone.utc) - start_time).seconds

        state.update({
            "last_incremental_index":      start_time.isoformat(),
            "total_pages_indexed":         state.get("total_pages_indexed", 0) + pages_count,
            "status":                      "ok",
            "last_incremental_pages":      pages_count,
            "last_incremental_chunks":     chunks_count,
            "last_incremental_duration_s": duration,
        })
        _save_state(state)

        logger.info(
            f"=== Incremental reindex complete === "
            f"{pages_count} pages updated, {chunks_count} chunks, {duration}s"
        )
        return state

    except Exception as e:
        logger.error(f"Incremental reindex failed: {e}")
        state["status"]     = "error"
        state["last_error"] = str(e)
        _save_state(state)
        raise


def index_single_page(page_id: str, vector_store: Optional[VectorStore] = None) -> dict:
    """
    Index or re-index a single page by ID.
    Useful for manual trigger after updating a specific page.
    """
    client  = ConfluenceClient()
    chunker = TextChunker()
    vs      = vector_store or VectorStore()

    page = client._fetch_page(page_id)
    if not page:
        raise ValueError(f"Page {page_id} not found in Confluence")

    vs.delete_page(page_id)
    chunks = chunker.chunk_page(page)
    if chunks:
        vs.upsert_chunks(chunks)

    logger.info(f"Indexed single page '{page.title}'  ->  {len(chunks)} chunks")
    return {
        "page_id":      page_id,
        "title":        page.title,
        "chunks_added": len(chunks),
    }
