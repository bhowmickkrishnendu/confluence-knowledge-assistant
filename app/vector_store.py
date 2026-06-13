"""
app/vector_store.py
-------------------
Manages the ChromaDB vector store.

What it does:
  - Stores text chunks as embedding vectors on disk (persistent)
  - Provides semantic search: "find chunks most similar to this question"
  - Supports upsert (add new / update changed pages)
  - Supports delete by page_id (for pages removed from Confluence)

Why ChromaDB?
  - Runs fully locally  -  no cloud service needed
  - Persists to disk  -  survives server restarts
  - Fast enough for < 500 pages (tens of thousands of chunks)
  - No separate process required

Why sentence-transformers for embeddings?
  - Runs on CPU  -  no GPU needed
  - Free  -  no API calls, no cost
  - all-MiniLM-L6-v2 is a great balance: 384-dim, fast, accurate
"""

import os
import warnings
from typing import List, Dict, Any, Optional
import chromadb

# Monkeypatch chromadb telemetry capture to a no-op at import time so
# any telemetry calls made during module import or early client setup
# don't raise signature errors (some chromadb versions call capture() with
# unexpected args in certain environments).
try:
    if hasattr(chromadb, 'telemetry') and hasattr(chromadb.telemetry, 'capture'):
        def _noop_capture(*args, **kwargs):
            return None
        chromadb.telemetry.capture = _noop_capture
except Exception:
    pass

from chromadb.config import Settings as ChromaSettings
# Import SentenceTransformer lazily inside __init__ after configuring HF cache

from app.config import settings
from app.chunker import Chunk
from app.logger import logger

COLLECTION_NAME = "confluence_docs"


class VectorStore:
    """
    Wraps ChromaDB with a simple interface:
      upsert_chunks(), delete_page(), search(), count(), clear()
    """

    def __init__(self):
        os.makedirs(settings.chroma_db_path, exist_ok=True)

        # Disable ChromaDB telemetry capture function (workaround for
        # incompatible telemetry backends that raise capture() signature errors).
        try:
            if hasattr(chromadb, 'telemetry') and hasattr(chromadb.telemetry, 'capture'):
                def _noop_capture(*args, **kwargs):
                    return None
                chromadb.telemetry.capture = _noop_capture
        except Exception:
            # Best-effort; if this fails, continue and let client init handle it
            pass

        # Persistent ChromaDB client  -  data survives restarts
        self._client = chromadb.PersistentClient(
            path=settings.chroma_db_path,
            settings=ChromaSettings(anonymized_telemetry=False),
        )

        self._collection = self._client.get_or_create_collection(
            name=COLLECTION_NAME,
            metadata={"hnsw:space": "cosine"},  # cosine similarity for text
        )

        # Configure HuggingFace / Transformers cache directories so models
        # can be loaded from a local cache (useful in air-gapped or restricted envs).
        model_cache = getattr(settings, 'model_cache_dir', './model_cache')
        abs_cache = os.path.abspath(model_cache)
        os.makedirs(abs_cache, exist_ok=True)
        os.environ.setdefault('HF_HOME', abs_cache)
        # sentence-transformers checks SENTENCE_TRANSFORMERS_HOME for its cache
        os.environ.setdefault('SENTENCE_TRANSFORMERS_HOME', abs_cache)

        # Suppress the specific FutureWarning emitted by transformers about
        # TRANSFORMERS_CACHE deprecation to keep startup logs clean.
        try:
            warnings.filterwarnings(
                'ignore',
                category=FutureWarning,
                module=r'transformers\.utils\.hub'
            )
        except Exception:
            pass

        # Normalise common model name variants (some envs strip hyphens)
        model_name = settings.embedding_model
        if model_name.lower().replace('-', '').replace('_', '') == 'allminilml6v2':
            model_name = 'all-MiniLM-L6-v2'

        logger.info(f"Loading embedding model: {model_name}")

        # Import here so HF cache env vars are set first
        try:
            from sentence_transformers import SentenceTransformer
            self._embedder = SentenceTransformer(model_name, cache_folder=abs_cache)
        except Exception as e:
            # If download fails (no internet / auth), try to load from local cache
            logger.warning(f"Failed to load model '{model_name}' from HuggingFace: {e}")
            # Look for a local cached folder under the HF_CACHE structure
            local_model_path = None
            try:
                for entry in os.listdir(abs_cache):
                    # entries like models--sentence-transformers--all-MiniLM-L6-v2
                    if 'sentence-transformers' in entry and model_name.replace('-', '') in entry:
                        candidate = os.path.join(abs_cache, entry)
                        if os.path.isdir(candidate):
                            local_model_path = candidate
                            break
            except Exception:
                local_model_path = None

            if local_model_path:
                logger.info(f"Attempting to load local model from {local_model_path}")
                from sentence_transformers import SentenceTransformer
                self._embedder = SentenceTransformer(local_model_path, cache_folder=abs_cache)
            else:
                # Re-raise with clearer guidance
                raise RuntimeError(
                    f"Unable to load embedding model '{model_name}'. "
                    "Ensure the model name is correct, or place a local cached model in '" + abs_cache + "'. "
                    "If using private HuggingFace repositories, set up HF auth token."
                )

        logger.info(f"Vector store ready - {self._collection.count()} chunks indexed")

    # -- WRITE OPERATIONS ------------------------------------------------------

    def upsert_chunks(self, chunks: List[Chunk]) -> int:
        """
        Add or update chunks in the vector store.
        'Upsert' = insert if new, replace if already exists (matched by chunk_id).
        Returns the number of chunks processed.
        """
        if not chunks:
            return 0

        # Batch embeddings for efficiency
        texts     = [c.text     for c in chunks]
        ids       = [c.chunk_id for c in chunks]
        metadatas = [c.to_metadata() for c in chunks]

        # SentenceTransformer.encode() returns numpy arrays; ChromaDB needs lists
        embeddings = self._embedder.encode(
            texts,
            batch_size=32,
            show_progress_bar=len(chunks) > 50,
            normalize_embeddings=True,   # unit vectors work better with cosine
        ).tolist()

        # ChromaDB has a maximum batch size limit (5461). We write in batches
        # of 2000 to remain well within safe limits.
        chroma_batch_size = 2000
        for i in range(0, len(chunks), chroma_batch_size):
            batch_ids = ids[i : i + chroma_batch_size]
            batch_embeddings = embeddings[i : i + chroma_batch_size]
            batch_texts = texts[i : i + chroma_batch_size]
            batch_metadatas = metadatas[i : i + chroma_batch_size]
            
            self._collection.upsert(
                ids        = batch_ids,
                embeddings = batch_embeddings,
                documents  = batch_texts,
                metadatas  = batch_metadatas,
            )
        logger.info(f"Upserted {len(chunks)} chunks into vector store")
        return len(chunks)

    def delete_page(self, page_id: str) -> int:
        """
        Delete all chunks belonging to a page.
        Called when a page is deleted from Confluence.
        """
        # Find all chunk IDs for this page
        results = self._collection.get(
            where={"page_id": {"$eq": page_id}},
            include=[],   # we only need IDs
        )
        ids = results.get("ids", [])
        if ids:
            # Delete in batches to avoid hitting SQLite variable limit constraints
            chroma_batch_size = 2000
            for i in range(0, len(ids), chroma_batch_size):
                self._collection.delete(ids=ids[i : i + chroma_batch_size])
            logger.info(f"Deleted {len(ids)} chunks for page {page_id}")
        return len(ids)

    def clear(self) -> None:
        """Delete ALL chunks  -  used for full reindex."""
        self._client.delete_collection(COLLECTION_NAME)
        self._collection = self._client.get_or_create_collection(
            name=COLLECTION_NAME,
            metadata={"hnsw:space": "cosine"},
        )
        logger.warning("Vector store cleared (full reindex)")

    # -- READ OPERATIONS -------------------------------------------------------

    def search(
        self,
        query: str,
        top_k: int = None,
        space_key: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Semantic search: find the most relevant chunks for a query.

        Parameters
        ----------
        query     : user's question (will be embedded)
        top_k     : number of results (default from config)
        space_key : optionally restrict to a single Confluence space

        Returns list of dicts with keys:
            text, score, page_id, title, url, space_key,
            last_modified, chunk_index, total_chunks
        """
        k = top_k or settings.top_k_results

        query_embedding = self._embedder.encode(
            [query],
            normalize_embeddings=True,
        ).tolist()

        where = {"space_key": {"$eq": space_key}} if space_key else None

        results = self._collection.query(
            query_embeddings = query_embedding,
            n_results        = k,
            where            = where,
            include          = ["documents", "metadatas", "distances"],
        )

        hits = []
        docs      = results.get("documents",  [[]])[0]
        metas     = results.get("metadatas",  [[]])[0]
        distances = results.get("distances",  [[]])[0]

        for doc, meta, dist in zip(docs, metas, distances):
            # ChromaDB cosine distance  ->  similarity score (1 = perfect match)
            score = round(1.0 - dist, 4)
            hits.append({
                "text":          doc,
                "score":         score,
                "page_id":       meta.get("page_id", ""),
                "title":         meta.get("title", ""),
                "url":           meta.get("url", ""),
                "space_key":     meta.get("space_key", ""),
                "last_modified": meta.get("last_modified", ""),
                "chunk_index":   meta.get("chunk_index", 0),
                "total_chunks":  meta.get("total_chunks", 1),
            })

        return hits

    def count(self) -> int:
        """Return total number of indexed chunks."""
        return self._collection.count()

    def list_indexed_pages(self) -> List[Dict[str, str]]:
        """Return list of unique pages currently indexed."""
        results = self._collection.get(include=["metadatas"])
        seen    = {}
        for meta in results.get("metadatas", []):
            pid = meta.get("page_id", "")
            if pid and pid not in seen:
                seen[pid] = {
                    "page_id":       pid,
                    "title":         meta.get("title", ""),
                    "space_key":     meta.get("space_key", ""),
                    "url":           meta.get("url", ""),
                    "last_modified": meta.get("last_modified", ""),
                }
        return list(seen.values())
