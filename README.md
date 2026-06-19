# Confluence RAG API

Ask questions about your internal ITES documentation.
Answers are grounded in live Confluence pages, with direct source URLs.

Python compatibility: 3.11 to 3.14.

---

## What It Does

- Crawls your Confluence spaces via REST API
- Breaks pages into overlapping text chunks
- Embeds chunks locally using `all-MiniLM-L6-v2` (no API cost)
- Stores vectors in ChromaDB on disk (survives restarts)
- **Hybrid search** — combines vector (semantic) search with BM25 keyword search, fused via Reciprocal Rank Fusion (RRF), so both meaning-based and exact-term queries are well served
- When a user asks a question: finds the most relevant chunks, sends them to Gemini, returns a grounded answer + Confluence URLs
- Automatically re-indexes new/updated pages on a nightly cron schedule

---

## Architecture

```
User Question
     |
FastAPI /search
     |
VectorStore.search()           <-  Hybrid retrieval (configurable):
     |                              • Vector search  - ChromaDB cosine similarity
     |                                                 (sentence-transformers, CPU)
     |                              • Keyword search - BM25 over the same chunks
     |                              • Fused with Reciprocal Rank Fusion (RRF)
Top-K relevant chunks
     |
RAGEngine.query()              <-  Builds prompt with chunks as context
     |
Gemini 3.5 Flash               <-  Generates grounded answer
     |
Answer + Source URLs           ->  returned to user (your UI calls this)
```

---

## Project Structure

```
confluence_rag/
|
├-- main.py                     <-  FastAPI app entry point
├-- requirements.txt
├-- .env.example                <-  copy to .env, fill credentials
|
├-- app/
|   ├-- config.py               <-  all settings from .env
|   ├-- logger.py               <-  loguru setup
|   ├-- confluence_client.py    <-  Confluence REST API crawler
|   ├-- chunker.py              <-  text chunking logic
|   ├-- vector_store.py         <-  ChromaDB wrapper + BM25 hybrid search
|   ├-- rag_engine.py           <-  retrieval + Gemini generation
|   ├-- indexer.py              <-  full + incremental index management
|   ├-- scheduler.py            <-  APScheduler cron job
|   --- api.py                  <-  all FastAPI routes
|
├-- scripts/
|   ├-- initial_setup.sh        <-  RHEL 9 first-time setup + systemd service
|   --- reindex_now.sh          <-  manual reindex trigger
|
├-- tests/
|   ├-- test_chunker.py
|   --- test_api.py
|
--- data/                       <-  auto-created at runtime
    ├-- chroma_db/              <-  vector store (persisted)
    --- index_state.json        <-  last run timestamps
```

---

## Confluence Authentication

Two auth methods are supported. The application auto-detects which to use — **API token takes priority** when both are set.

### Method 1 — Username + Password

```bash
# In .env:
CONFLUENCE_USERNAME=your.email@company.com
CONFLUENCE_PASSWORD=your_password_here
```

**Verify it works (curl):**
```bash
curl -u "your.email@company.com:your_password" \
  "https://yourcompany.atlassian.net/wiki/rest/api/space?limit=1"
# Should return JSON with space info, e.g.: {"results":[{"key":"ITES",...}]}
```

For self-hosted Confluence:
```bash
curl -u "your.email@company.com:your_password" \
  "http://192.168.1.50:8090/rest/api/space?limit=1"
```

### Method 2 — API Token (recommended for Confluence Cloud)

Generate a token at: https://id.atlassian.com/manage-profile/security/api-tokens

```bash
# In .env:
CONFLUENCE_USERNAME=your.email@company.com
CONFLUENCE_API_TOKEN=your_api_token_here
# (leave CONFLUENCE_PASSWORD empty or remove it)
```

**Verify it works (curl — token replaces password in Basic Auth):**
```bash
curl -u "your.email@company.com:your_api_token_here" \
  "https://yourcompany.atlassian.net/wiki/rest/api/space?limit=1"
# Should return JSON with space info
```

> **Priority rule:** If `CONFLUENCE_API_TOKEN` is set, it is always used and `CONFLUENCE_PASSWORD` is ignored.
> The startup log line `Confluence auth method: API Token (user: ...)` confirms which method is active.

---

## Quick Start (Development)

```bash
# 1. Clone and enter project
cd confluence_rag

# 2. Create virtual environment (Python 3.11 to 3.14)
python -m venv venv
source venv/bin/activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure
cp .env.example .env
nano .env   # fill in your Confluence URL, credentials, space keys, Gemini key

# 5. Start the server
uvicorn main:app --host 0.0.0.0 --port 8000 --reload

# 6. Run first index (crawls all configured spaces)
curl -X POST http://localhost:8000/index/full

# 7. Ask a question
curl -X POST http://localhost:8000/search \
  -H "Content-Type: application/json" \
  -d '{"question": "How do I request VPN access?"}'
```

---

## API Reference

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/health` | Liveness probe |
| GET | `/status` | Index stats + scheduler info |
| POST | `/search` | Ask a question (main endpoint your UI calls) |
| POST | `/index/full` | Crawl + index all pages (background) |
| POST | `/index/incremental` | Re-index only changed pages (background) |
| POST | `/index/page/{page_id}` | Re-index one specific page |
| GET | `/index/pages` | List all indexed pages |
| DELETE | `/index/page/{page_id}` | Remove a page from index |

Full interactive docs: http://your-server:8000/docs

---

## Hybrid Search

Retrieval combines two complementary signals and fuses their rankings with
**Reciprocal Rank Fusion (RRF)**:

- **Vector (semantic) search** — finds chunks that *mean* the same thing as the
  question, even with different wording (`all-MiniLM-L6-v2` + ChromaDB cosine).
- **Keyword (BM25) search** — finds chunks containing the exact terms, which
  matters for rare/precise tokens like error codes, product names, or acronyms.

RRF score for a chunk = `sum( 1 / (rrf_k + rank) )` over each ranked list it
appears in. The BM25 index is built in memory from the documents already stored
in ChromaDB and rebuilt automatically whenever the corpus changes (index /
re-index / delete), so it never drifts out of sync.

Returned `score` is always a real 0–1 cosine similarity (RRF only decides
ordering), so relevance percentages and thresholds remain meaningful.

**Tuning (all optional, set in `.env`):**

| Variable | Default | Description |
|----------|---------|-------------|
| `HYBRID_SEARCH_ENABLED` | `true` | Set `false` to fall back to pure vector search |
| `HYBRID_RRF_K` | `60` | RRF constant; larger = flatter weighting across ranks |
| `HYBRID_FETCH_K` | `20` | Candidates pulled from *each* retriever before fusing |

> If the `rank-bm25` package is unavailable at runtime, the app logs a warning
> and automatically degrades to vector-only search — it never fails to start.

---

## Production Deployment (RHEL 9)

See `IMPLEMENTATION_NOTES.md` for full step-by-step.

```bash
sudo bash scripts/initial_setup.sh
sudo nano /opt/confluence_rag/.env    # fill credentials
sudo systemctl start confluence-rag
sudo journalctl -u confluence-rag -f
curl -X POST http://localhost:8000/index/full
```

---

## Re-indexing Strategy

| Trigger | When | How |
|---------|------|-----|
| Nightly cron | Every day at 2 AM (configurable) | Automatic incremental |
| New page added | Immediately, manually | POST /index/page/{id} |
| Many pages changed | Any time | POST /index/incremental |
| Complete rebuild | After structural changes | POST /index/full |

**How incremental indexing detects changes:** each run records its start time in
`data/index_state.json`. The next incremental run lists every page in the
configured spaces with its `version.when` (last-modified) timestamp and compares
it against that recorded time — only pages whose timestamp is newer have their
full body + PDF attachments fetched, re-chunked, and upserted (old chunks for the
page are deleted first). Comparison is done client-side on ISO-8601 UTC
timestamps, so it is exact and timezone-safe. If no previous run exists, it
automatically falls back to a full index.
