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
import re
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

        # -- BM25 keyword index ------------------------------------------------
        # Built lazily in memory from the documents stored in ChromaDB, and
        # rebuilt whenever the corpus changes (upsert / delete / clear).
        # rank_bm25 is pure-Python; if it isn't installed we silently fall back
        # to vector-only search so the app still runs.
        self._bm25 = None
        self._bm25_dirty = True
        self._bm25_ids: List[str] = []
        self._bm25_docs: List[str] = []
        self._bm25_metas: List[Dict[str, Any]] = []
        try:
            from rank_bm25 import BM25Okapi  # noqa: F401
            self._bm25_available = True
        except Exception:
            self._bm25_available = False
            logger.warning(
                "rank_bm25 not installed - hybrid/keyword search disabled, "
                "falling back to vector-only search (pip install rank-bm25)"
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
        self._bm25_dirty = True   # corpus changed - keyword index needs rebuild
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
            self._bm25_dirty = True   # corpus changed - keyword index needs rebuild
        return len(ids)

    def clear(self) -> None:
        """Delete ALL chunks  -  used for full reindex."""
        self._client.delete_collection(COLLECTION_NAME)
        self._collection = self._client.get_or_create_collection(
            name=COLLECTION_NAME,
            metadata={"hnsw:space": "cosine"},
        )
        self._bm25 = None
        self._bm25_dirty = True
        logger.warning("Vector store cleared (full reindex)")

    # -- READ OPERATIONS -------------------------------------------------------

    def search(
        self,
        query: str,
        top_k: int = None,
        space_key: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Retrieve the most relevant chunks for a query.

        Uses hybrid search (vector + BM25 keyword, fused with RRF) when
        ``settings.hybrid_search_enabled`` is true and rank_bm25 is available;
        otherwise falls back to pure vector (semantic) search.

        Parameters
        ----------
        query     : user's question
        top_k     : number of results (default from config)
        space_key : optionally restrict to a single Confluence space

        Returns list of dicts with keys:
            text, score, page_id, title, url, space_key,
            last_modified, chunk_index, total_chunks
            (hybrid results also carry "keyword_match": bool)
        """
        k = top_k or settings.top_k_results
        if getattr(settings, "hybrid_search_enabled", True) and self._bm25_available:
            return self._hybrid_search(query, k, space_key)
        return self._vector_search(query, k, space_key)

    def _vector_search(
        self,
        query: str,
        k: int,
        space_key: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Pure semantic search: embed the query and find nearest vectors."""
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
            hits.append(self._meta_to_hit(doc, meta, round(1.0 - dist, 4)))

        return hits

    # -- KEYWORD / HYBRID SEARCH ----------------------------------------------

    @staticmethod
    def _tokenize(text: str) -> List[str]:
        """Lowercase word-token split used for BM25 indexing and querying."""
        return re.findall(r"\b\w+\b", (text or "").lower())

    @staticmethod
    def _meta_to_hit(doc: str, meta: Dict[str, Any], score: float) -> Dict[str, Any]:
        """Build the standard hit dict from a document + its metadata."""
        return {
            "text":          doc,
            "score":         score,
            "page_id":       meta.get("page_id", ""),
            "title":         meta.get("title", ""),
            "url":           meta.get("url", ""),
            "space_key":     meta.get("space_key", ""),
            "last_modified": meta.get("last_modified", ""),
            "chunk_index":   meta.get("chunk_index", 0),
            "total_chunks":  meta.get("total_chunks", 1),
        }

    def _ensure_bm25(self) -> None:
        """
        (Re)build the in-memory BM25 index from the documents in ChromaDB.
        No-op if rank_bm25 is unavailable or the index is already up to date.
        """
        if not self._bm25_available:
            return
        if not self._bm25_dirty and self._bm25 is not None:
            return

        from rank_bm25 import BM25Okapi

        data = self._collection.get(include=["documents", "metadatas"])
        self._bm25_ids   = data.get("ids", []) or []
        self._bm25_docs  = data.get("documents", []) or []
        self._bm25_metas = data.get("metadatas", []) or []

        tokenized = [self._tokenize(d) for d in self._bm25_docs]
        self._bm25 = BM25Okapi(tokenized) if tokenized else None
        self._bm25_dirty = False
        logger.info(f"BM25 keyword index built over {len(self._bm25_docs)} chunks")

    def keyword_search(
        self,
        query: str,
        top_k: int = None,
        space_key: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Pure BM25 keyword search (exposed mainly for debugging/inspection).
        The ``score`` here is the raw BM25 score, not a 0-1 similarity.
        """
        k = top_k or settings.top_k_results
        self._ensure_bm25()
        if not self._bm25:
            return []

        scores = self._bm25.get_scores(self._tokenize(query))
        idxs = [
            i for i in range(len(scores))
            if scores[i] > 0
            and (not space_key or self._bm25_metas[i].get("space_key") == space_key)
        ]
        idxs.sort(key=lambda i: scores[i], reverse=True)

        return [
            self._meta_to_hit(self._bm25_docs[i], self._bm25_metas[i], round(float(scores[i]), 4))
            for i in idxs[:k]
        ]

    def _hybrid_search(
        self,
        query: str,
        k: int,
        space_key: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Hybrid retrieval: gather candidates from both the vector index and the
        BM25 keyword index, then fuse their rankings with Reciprocal Rank
        Fusion (RRF):  fused_score = sum( 1 / (rrf_k + rank) )  over each list
        the chunk appears in. Returns the top-k fused chunks.
        """
        fetch_k = max(k, getattr(settings, "hybrid_fetch_k", 20))
        rrf_k   = getattr(settings, "hybrid_rrf_k", 60)

        # --- dense (vector) candidates ---------------------------------------
        qvec  = self._embedder.encode([query], normalize_embeddings=True).tolist()
        where = {"space_key": {"$eq": space_key}} if space_key else None
        vres  = self._collection.query(
            query_embeddings = qvec,
            n_results        = fetch_k,
            where            = where,
            include          = ["documents", "metadatas", "distances"],
        )
        v_ids   = vres.get("ids",       [[]])[0]
        v_docs  = vres.get("documents", [[]])[0]
        v_metas = vres.get("metadatas", [[]])[0]
        v_dists = vres.get("distances", [[]])[0]

        # chunk_id -> candidate record
        cand: Dict[str, Dict[str, Any]] = {}
        for rank, (cid, doc, meta, dist) in enumerate(zip(v_ids, v_docs, v_metas, v_dists)):
            cand[cid] = {
                "doc": doc, "meta": meta,
                "cosine": round(1.0 - dist, 4),
                "vec_rank": rank, "kw_rank": None,
            }

        # --- sparse (keyword) candidates -------------------------------------
        self._ensure_bm25()
        if self._bm25:
            scores = self._bm25.get_scores(self._tokenize(query))
            idxs = [
                i for i in range(len(scores))
                if scores[i] > 0
                and (not space_key or self._bm25_metas[i].get("space_key") == space_key)
            ]
            idxs.sort(key=lambda i: scores[i], reverse=True)
            for rank, i in enumerate(idxs[:fetch_k]):
                cid = self._bm25_ids[i]
                if cid in cand:
                    cand[cid]["kw_rank"] = rank
                else:
                    cand[cid] = {
                        "doc": self._bm25_docs[i], "meta": self._bm25_metas[i],
                        "cosine": None, "vec_rank": None, "kw_rank": rank,
                    }

        if not cand:
            return []

        # --- Reciprocal Rank Fusion ------------------------------------------
        for c in cand.values():
            fused = 0.0
            if c["vec_rank"] is not None:
                fused += 1.0 / (rrf_k + c["vec_rank"])
            if c["kw_rank"] is not None:
                fused += 1.0 / (rrf_k + c["kw_rank"])
            c["rrf"] = fused

        ordered = sorted(cand.items(), key=lambda kv: kv[1]["rrf"], reverse=True)[:k]

        # --- backfill cosine for keyword-only hits ---------------------------
        # So that every returned hit carries a real 0-1 similarity in "score"
        # (keeps relevance display and thresholding meaningful downstream).
        missing = [cid for cid, c in ordered if c["cosine"] is None]
        if missing:
            emb_res = self._collection.get(ids=missing, include=["embeddings"])
            emb_map = dict(zip(emb_res.get("ids", []), emb_res.get("embeddings", [])))
            q = qvec[0]
            for cid, c in ordered:
                if c["cosine"] is None and cid in emb_map:
                    e = emb_map[cid]
                    # both vectors are unit-normalised -> dot product == cosine
                    c["cosine"] = round(float(sum(a * b for a, b in zip(q, e))), 4)

        hits = []
        for cid, c in ordered:
            hit = self._meta_to_hit(c["doc"], c["meta"], c["cosine"] if c["cosine"] is not None else 0.0)
            hit["keyword_match"] = c["kw_rank"] is not None
            hits.append(hit)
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
