# Confluence RAG API

Ask questions about your internal documentation.
Answers are grounded in live Confluence pages, with direct source URLs.

Python compatibility: 3.11 to 3.14.

---

## What It Does

- Crawls your Confluence spaces via REST API
- **PDF attachment extraction** — automatically downloads and extracts text from PDF attachments on each page using `pdfplumber`, so knowledge buried in uploaded PDFs is searchable too (toggle with `CONFLUENCE_INDEX_PDF_ATTACHMENTS`, configurable size limit via `PDF_MAX_SIZE_MB`)
- Breaks pages **and** their PDF attachments into overlapping text chunks
- Embeds chunks locally using `all-MiniLM-L6-v2` (no API cost)
- Stores vectors in ChromaDB on disk (survives restarts)
- **Hybrid search** — combines vector (semantic) search with BM25 keyword search, fused via Reciprocal Rank Fusion (RRF), so both meaning-based and exact-term queries are well served
- When a user asks a question: finds the most relevant chunks, sends them to Gemini, returns a grounded answer + Confluence URLs
- Automatically re-indexes new/updated pages on a nightly cron schedule
- **Login via Supabase** (Bearer JWT; login only, no public sign-up) protecting every endpoint except `/health`
- **Conversation memory** — prior turns are carried as context so follow-up questions resolve
- **Feedback loop** — 👍/👎 ratings with optional corrections, stored for future retrieval tuning
- **Query analytics** — most-searched topics, failed searches, and missing-knowledge areas via JSON endpoints

---

## Architecture

```
Indexing:
  Confluence REST API
       |
  Page body (HTML → text)  +  PDF attachments (pdfplumber → text)
       |
  Chunker (overlapping sentence-aware splits)
       |
  SentenceTransformer (all-MiniLM-L6-v2, CPU)  →  384-dim vectors
       |
  ChromaDB (persisted on disk) + in-memory BM25 index

Querying:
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
|   ├-- confluence_client.py    <-  Confluence REST API crawler + PDF attachment fetcher
|   ├-- pdf_extractor.py        <-  extracts text from PDF bytes (pdfplumber)
|   ├-- chunker.py              <-  text chunking logic (page body + PDF attachments)
|   ├-- vector_store.py         <-  ChromaDB wrapper + BM25 hybrid search
|   ├-- rag_engine.py           <-  retrieval + Gemini generation
|   ├-- indexer.py              <-  full + incremental index management
|   ├-- scheduler.py            <-  APScheduler cron job
|   ├-- supabase_client.py      <-  Supabase client factories (auth + DB)
|   ├-- auth.py                 <-  Supabase login + JWT auth dependency
|   ├-- store.py                <-  conversations, feedback, query analytics
|   --- api.py                  <-  all FastAPI routes
|
├-- supabase/
|   --- schema.sql              <-  DB tables + indexes + RLS (run once)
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

All endpoints except `/health` and `/auth/login` require `Authorization: Bearer <token>`
when `AUTH_ENABLED=true`.

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| GET | `/health` | no | Liveness probe |
| POST | `/auth/login` | no | Exchange email+password for an access token |
| GET | `/status` | yes | Index stats + scheduler info |
| POST | `/search` | yes | Ask a question (conversation-aware; returns `conversation_id` + `message_id`) |
| POST | `/feedback` | yes | 👍/👎 a message (`message_id`, `rating`, optional `correction`) |
| GET | `/conversations` | yes | List the caller's conversations |
| GET | `/conversations/{id}` | yes | Full message history of a conversation |
| GET | `/analytics/summary` | yes | Totals + success rate (`?days=30`) |
| GET | `/analytics/top-topics` | yes | Most-searched questions |
| GET | `/analytics/failed-searches` | yes | Questions that returned no answer |
| GET | `/analytics/missing-knowledge` | yes | Topics never successfully answered |
| POST | `/index/full` | yes | Crawl + index all pages (background) |
| POST | `/index/incremental` | yes | Re-index only changed pages (background) |
| POST | `/index/page/{page_id}` | yes | Re-index one specific page |
| GET | `/index/pages` | yes | List all indexed pages |
| DELETE | `/index/page/{page_id}` | yes | Remove a page from index |

Full interactive docs: http://your-server:8000/docs

---

## Authentication & Persistence (Supabase)

Supabase provides both the **auth** (login) and the **Postgres database** behind
conversation memory, the feedback loop, and query analytics.

### Setup

1. Create a Supabase project, then run [`supabase/schema.sql`](supabase/schema.sql)
   in the SQL editor to create the `conversations`, `messages`, `feedback`, and
   `query_logs` tables (with indexes + RLS).
2. Copy the keys from **Settings → API** into `.env`:
   ```bash
   SUPABASE_URL=https://your-project.supabase.co
   SUPABASE_ANON_KEY=...              # login only
   SUPABASE_SERVICE_ROLE_KEY=...      # backend DB access (keep secret)
   SUPABASE_JWT_SECRET=...            # verifies symmetric HS256 tokens locally (optional)
   AUTH_ENABLED=true
   ```

   > [!NOTE]
   > **Asymmetric JWT Verification (RS256/ES256)**: The application automatically handles both symmetric (`HS256` via the local `SUPABASE_JWT_SECRET`) and asymmetric (`RS256`, `ES256`) signing keys. If using asymmetric signing keys (the default in newer Supabase projects), public keys are dynamically retrieved and cached from your project's JWKS endpoint using `SUPABASE_URL`.

3. Create users in **Authentication → Users** (login only — the API exposes no
   public sign-up).

### Logging in

```bash
# Get a token
curl -X POST http://localhost:8000/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"user@company.com","password":"..."}'
# -> { "access_token": "ey...", "refresh_token": "...", ... }

# Use it on every other call
curl -X POST http://localhost:8000/search \
  -H "Authorization: Bearer ey..." \
  -H "Content-Type: application/json" \
  -d '{"question":"How do I request VPN access?"}'
```

### Conversation memory

`/search` returns a `conversation_id`. Pass it back on the next `/search` to
continue the thread — the last `CONVERSATION_HISTORY_TURNS` messages are fed to
the model as context, so follow-up questions resolve against the prior exchange.

### Feedback loop

```bash
curl -X POST http://localhost:8000/feedback \
  -H "Authorization: Bearer ey..." -H "Content-Type: application/json" \
  -d '{"message_id":"<assistant message_id from /search>","rating":"down","correction":"The correct VPN client is GlobalProtect."}'
```
Ratings and corrections are stored in the `feedback` table for future retrieval
tuning (corrections are persisted now, not yet used live in retrieval).

### Analytics

The `/analytics/*` endpoints aggregate `query_logs`:
- **top-topics** — most-frequently asked questions
- **failed-searches** — questions that returned no grounded answer
- **missing-knowledge** — questions asked but *never* successfully answered (gaps)

> Without Supabase configured, search still works; login, memory, feedback, and
> analytics are disabled. Set `AUTH_ENABLED=false` to run fully open (e.g. local dev).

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
| `MASK_SENSITIVE_INFO` | `true` | Set `false` to disable redacting passwords, keys, and tokens from context and answers |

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
