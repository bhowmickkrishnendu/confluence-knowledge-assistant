# Study Notes  -  Confluence RAG System
# (Personal reference  -  do not submit anywhere)

================================================================================
PART 1: WHAT IS RAG AND WHY DO WE USE IT?
================================================================================

RAG = Retrieval-Augmented Generation

The problem:
  Gemini (or any LLM) is trained on public internet data.
  It has never seen your company's internal Confluence docs.
  If you just ask Gemini "How do I request VPN access at our company?"
  it will either make something up or say "I don't know."

The solution  -  RAG in 3 steps:
  1. RETRIEVAL:   Find the relevant Confluence pages for this question
  2. AUGMENT:     Put those pages into Gemini's prompt as context
  3. GENERATION:  Gemini reads ONLY that context and writes an answer

Why not just dump all 500 pages into Gemini's prompt?
  - Gemini has a context limit (you can't send 500 pages at once)
  - It's slow and expensive
  - A focused answer from 3 - 5 relevant chunks is better than
    a vague answer from 500 pages

So RAG = smart search  ->  targeted LLM answer


================================================================================
PART 2: HOW THE PIPELINE WORKS STEP BY STEP
================================================================================

-- INDEXING (done once, then incrementally) ---------------------------------

Step 1: CRAWL (confluence_client.py)
  - Call Confluence REST API with your username + password
  - Get all page IDs in the configured spaces
  - For each page: fetch the HTML body, convert to plain text
  - Return a PageRecord for each page

Step 2: CHUNK (chunker.py)
  - A page might be 5,000 words  -  too long to embed as one unit
  - Split it into overlapping pieces of ~800 characters each
  - Overlap = last 100 chars of chunk N become the start of chunk N+1
     ->  This prevents a sentence from being cut off at a boundary
  - Each chunk gets metadata: page title, URL, space key, timestamp

Step 3: EMBED (vector_store.py)
  - Run each chunk through the sentence-transformer model
  - The model converts text  ->  a vector of 384 numbers
  - These numbers capture the "meaning" of the text
  - "VPN access procedure" and "how to connect to VPN" get similar vectors
    even though they use different words  ->  semantic similarity

Step 4: STORE (vector_store.py  ->  ChromaDB)
  - Save each chunk's vector + metadata to ChromaDB on disk
  - ChromaDB builds an index (HNSW) for fast nearest-neighbour search
  - Persists to disk  ->  survives server restarts

-- QUERYING (on every user question) ----------------------------------------

Step 1: EMBED THE QUESTION
  - Convert the user's question into a vector using the same model
  - "How do I reset my password?"  ->  [0.12, -0.34, 0.88, ...]

Step 2: SEARCH (vector_store.py)
  - Find the top-K chunks whose vectors are most similar to the question vector
  - "Most similar" = smallest cosine distance = highest dot product
  - This finds chunks about the same TOPIC, not just same keywords

Step 3: BUILD PROMPT (rag_engine.py)
  - Take the top-K chunks (e.g. top 5)
  - Build a prompt:
      "Here is internal documentation:
       --- Context 1 (from: 'IT Password Policy') ---
       Passwords must be reset every 90 days. Use the self-service portal at...
       --- Context 2 (from: 'New Employee Guide') ---
       ...
       Question: How do I reset my password?
       Answer:"

Step 4: CALL GEMINI (rag_engine.py)
  - Gemini reads the prompt and writes an answer
  - The system instruction tells Gemini: only use the provided context
  - This prevents hallucination  -  Gemini can't make things up

Step 5: RETURN ANSWER + SOURCES
  - Return Gemini's answer text
  - Return the source page titles and Confluence URLs
  - Your UI shows these as clickable "Read more" links


================================================================================
PART 3: WHAT EACH FILE DOES  -  QUICK REFERENCE
================================================================================

app/config.py
  Reads all settings from the .env file.
  Every other module imports `settings` from here.
  Uses pydantic-settings which validates types automatically.

app/confluence_client.py
  Talks to Confluence via HTTP REST API.
  - Uses requests.Session for connection reuse
  - HTTPBasicAuth = base64(username:password) in every request header
  - BeautifulSoup: parses the HTML body of each page
  - html2text: converts HTML  ->  readable plain text (strips tags)
  - Paginates: fetches 50 pages at a time (Confluence API limit)
  - Returns PageRecord objects (dataclass = structured data container)

app/chunker.py
  Splits PageRecord.plain_text into Chunk objects.
  - Sentence-aware: splits at ". ", "? ", "! " to avoid cutting mid-sentence
  - Overlapping: each chunk shares 100 chars with the previous chunk
  - Returns Chunk objects with chunk_id = "{page_id}_chunk_{n}"

app/vector_store.py
  Manages ChromaDB.
  - PersistentClient: saves to disk at CHROMA_DB_PATH
  - SentenceTransformer: the embedding model (runs on CPU)
  - upsert_chunks(): add or replace chunks (safe to call multiple times)
  - search(): find top-K relevant chunks - now HYBRID (vector + BM25 keyword
    fused with RRF) when HYBRID_SEARCH_ENABLED; falls back to vector-only
  - keyword_search(): pure BM25 keyword search (debug/inspection)
  - BM25 index is built in-memory from ChromaDB docs and rebuilt (lazily)
    whenever the corpus changes (upsert/delete/clear set a "dirty" flag)
  - delete_page(): remove all chunks for one page (before re-indexing it)
  - count(): how many chunks are currently stored

app/rag_engine.py
  Orchestrates retrieval + LLM generation.
  - Takes a question  ->  calls VectorStore.search  ->  builds prompt  ->  calls Gemini
  - Filters out chunks below MIN_SCORE_THRESHOLD (not relevant enough)
  - Deduplicates sources (same page might contribute multiple chunks)
  - Returns dict with answer, sources, chunks_used

app/indexer.py
  Manages the full lifecycle of indexing.
  - run_full_index(): wipe + re-crawl everything
  - run_incremental_index(): only pages modified since last run
  - index_single_page(): re-index one specific page by ID
  - Saves state to data/index_state.json (timestamps, counts)

app/scheduler.py
  APScheduler background job.
  - Runs run_incremental_index() on a cron schedule
  - BackgroundScheduler: runs in a thread alongside FastAPI
  - Does not block the API  -  runs independently

app/api.py
  All FastAPI route handlers.
  - SearchRequest/SearchResponse: Pydantic models validate input/output types
  - background_tasks.add_task(): runs indexing in background thread
  - _index_lock: threading.Lock prevents two reindex jobs running at once

app/supabase_client.py
  Lazily builds the two Supabase clients (added for auth + persistence).
  - get_supabase(): service-role client for backend DB access (bypasses RLS,
    server-side only) - conversations, messages, feedback, query_logs
  - get_auth_client(): anon client, used ONLY for password login
  - Both return None if Supabase isn't configured  ->  callers degrade gracefully
  - `supabase` package imported lazily  ->  app still starts without it installed

app/auth.py
  Supabase-backed authentication (login only - no public sign-up).
  - login(): exchanges email+password for a Supabase session (access/refresh JWT)
  - get_current_user(): FastAPI dependency that verifies the Bearer JWT LOCALLY.
    Supports both symmetric (`HS256` verified against `SUPABASE_JWT_SECRET`) and
    asymmetric (`RS256`, `ES256` verified using public keys fetched dynamically
    and cached from the JWKS endpoint of your `SUPABASE_URL`) algorithms.
  - When AUTH_ENABLED=false  ->  returns an anonymous user, skips verification
  - Users are created in the Supabase dashboard, not via the API

app/store.py
  Supabase (Postgres) data-access layer for the features built ON TOP of RAG.
  - Conversation memory: create_conversation / add_message / get_recent_messages
  - Feedback loop:       add_feedback (up/down rating + optional correction)
  - Query analytics:     log_query + analytics_summary / top_questions /
                         failed_searches / missing_knowledge
  - Every function is best-effort: no Supabase  ->  returns None/[] and logs a
    warning, so the API keeps serving search without persistence

main.py
  Application entry point.
  - @asynccontextmanager lifespan: startup and shutdown hooks
  - CORSMiddleware: allows your UI (on a different port) to call the API
  - Creates VectorStore, RAGEngine, starts scheduler


================================================================================
PART 4: KEY TECHNOLOGIES EXPLAINED
================================================================================

-- ChromaDB -----------------------------------------------------------------

  An open-source vector database.
  "Vector database" = stores and searches high-dimensional vectors efficiently.

  Why not PostgreSQL or MySQL?
  - Regular databases search by exact value or text
  - ChromaDB searches by vector similarity (semantic meaning)
  - "find vectors near this vector" is what regular DBs can't do efficiently

  PersistentClient: writes to disk  ->  data survives restarts
  HNSW index: Hierarchical Navigable Small World  -  the search algorithm
    that makes nearest-neighbour search fast even with millions of vectors

-- SentenceTransformers -----------------------------------------------------

  A Python library for computing sentence embeddings locally.

  Why "all-MiniLM-L6-v2"?
  - Small (80 MB) but accurate
  - 384-dimensional vectors (good balance of quality vs speed)
  - Runs on CPU  -  no GPU needed
  - Free  -  no API calls

  What's an embedding?
  - A vector of numbers that represents the meaning of a piece of text
  - Texts with similar meaning get similar vectors
  - "The dog ate the cat" and "A canine consumed a feline"  ->  similar vectors
  - "The dog ate the cat" and "Revenue grew 15% YoY"  ->  very different vectors

-- Cosine Similarity --------------------------------------------------------

  How we measure if two vectors are "similar":
  - cosine(a, b) = (a · b) / (|a| × |b|)
  - = 1.0 if vectors point in same direction (identical meaning)
  - = 0.0 if vectors are perpendicular (unrelated)
  - = -1.0 if vectors point opposite ways (opposite meaning)

  ChromaDB stores "distance" = 1 - similarity
  So distance 0.0 = perfect match, distance 1.0 = completely unrelated
  We convert back: score = 1.0 - distance

-- APScheduler --------------------------------------------------------------

  A Python job scheduling library.
  BackgroundScheduler: runs jobs in a background thread without blocking FastAPI.
  CronTrigger: parses standard cron expressions ("0 2 * * *").
  misfire_grace_time: if the server is down at 2 AM, it runs the job within 1 hour.

-- Pydantic / pydantic-settings ---------------------------------------------

  Data validation library used by FastAPI.
  BaseSettings: reads environment variables and .env files automatically.
  Benefits:
  - Type checking: CONFLUENCE_PORT must be an int, will error if "abc" given
  - Auto-documentation: FastAPI generates API docs from Pydantic models
  - Clear error messages when required config is missing

-- Loguru -------------------------------------------------------------------

  Better logging library for Python.
  - Coloured console output with timestamps
  - File rotation: creates new log file every midnight
  - Compression: old log files are gzipped to save space
  - Simple API: just `from app.logger import logger; logger.info("...")`

-- Systemd ------------------------------------------------------------------

  Linux's service manager. Controls which programs run on the server.

  Key concepts:
  - Unit file (.service): describes how to start the program
  - EnvironmentFile: loads .env file into process environment
  - Restart=always: if the process crashes, systemd restarts it after 5s
  - WantedBy=multi-user.target: start this service when the system boots
  - journalctl: systemd's log viewer (replaces tail -f /var/log/...)

  Why systemd instead of nohup or screen?
  - Survives reboots: starts automatically
  - Auto-restart: recovers from crashes without manual intervention
  - Integrated logs: all logs in one place with timestamps
  - Resource control: can limit CPU/memory


================================================================================
PART 5: THE .ENV FILE  -  EVERY VARIABLE EXPLAINED
================================================================================

CONFLUENCE_BASE_URL
  The root URL of your Confluence server.
  Cloud:       https://yourcompany.atlassian.net/wiki
  Self-hosted: http://192.168.10.50:8090
  NO trailing slash.

CONFLUENCE_USERNAME
  Your Confluence account email address.
  Used in: HTTPBasicAuth(username, password) in every API request.

CONFLUENCE_PASSWORD
  Your Confluence account password.
  For Confluence Cloud, this should actually be an API token (account
  password may not work). Create one at: https://id.atlassian.com/manage-profile/security/api-tokens
  For self-hosted Confluence, your normal login password works.

CONFLUENCE_SPACE_KEYS
  Comma-separated Confluence space keys.
  How to find: In Confluence  ->  Browse  ->  Spaces  ->  click your space  -> 
  Space Settings  ->  Space Key (usually 2-10 uppercase letters like "ITES")
  Example: CONFLUENCE_SPACE_KEYS=ITES,HR,OPS,DEV

GEMINI_API_KEY
  API key for Google Gemini.
  Free tier: 15 requests/minute, 1 million tokens/day.
  Get at: https://aistudio.google.com/app/apikey

CHROMA_DB_PATH
  Where ChromaDB stores its data on disk.
  Production: /opt/confluence_rag/data/chroma_db
  Development: ./data/chroma_db (relative to project root)

EMBEDDING_MODEL
  Which sentence-transformer model to use.
  all-MiniLM-L6-v2 (default): fast, 384-dim, good quality, 80 MB
  all-mpnet-base-v2: slower, 768-dim, better quality, 420 MB
  Stick with the default unless quality is not good enough.

TOP_K_RESULTS
  How many chunks to retrieve per query (default: 5).
  More = more context for Gemini = potentially better answers, but slower.
  For short questions: 3 - 5 is enough.
  For complex questions: 7 - 10 might help.

CHUNK_SIZE
  Target character count per chunk (default: 800).
  800 chars ≈ ~150 words ≈ fits well in the 512-token limit of MiniLM.
  Too small: loses context. Too large: exceeds model limits.

CHUNK_OVERLAP
  How many characters to repeat between consecutive chunks (default: 100).
  Purpose: prevents a concept from being split across chunk boundaries.

REINDEX_CRON
  Standard cron expression for automatic reindex schedule.
  "0 2 * * *" = 2:00 AM UTC every day (default)
  "0 */6 * * *" = every 6 hours
  "30 1 * * 1" = 1:30 AM UTC every Monday only

API_HOST / API_PORT
  What address the FastAPI server listens on.
  0.0.0.0 = listen on all network interfaces (accessible from other machines)
  localhost = only accessible from the VM itself (not useful for production)

-- Hybrid search settings --

HYBRID_SEARCH_ENABLED
  true (default) = combine vector + BM25 keyword search, fuse with RRF.
  false = pure vector (semantic) search only.
  Also auto-disabled if rank-bm25 isn't installed (graceful fallback).

HYBRID_RRF_K
  RRF constant (default: 60). Larger = flatter weighting across ranks.
  60 is the widely-used default from the original RRF paper.

HYBRID_FETCH_K
  How many candidates to pull from EACH index (vector + keyword) before
  fusing (default: 20). Bigger = more thorough fusion, slightly slower.

-- Supabase settings (auth + persistence) --

SUPABASE_URL
  Your Supabase project URL (https://xxxx.supabase.co).
  Unset  ->  auth + persistence disabled, app still serves search.

SUPABASE_ANON_KEY
  Public anon key. Used ONLY for the login call (sign_in_with_password).

SUPABASE_SERVICE_ROLE_KEY
  Secret key for backend DB access. Bypasses Row Level Security, so it must
  stay server-side only - never ship it to the browser/UI.

SUPABASE_JWT_SECRET
  The project's JWT signing secret. Optional; used to verify each request's Bearer
  token LOCALLY when using legacy symmetric HS256 tokens. Unused for asymmetric keys (RS256/ES256).

AUTH_ENABLED
  true (default) = require a valid Supabase JWT on all endpoints except
  /health. false = every request runs as an anonymous user (local dev/tests).

MASK_SENSITIVE_INFO
  true (default) = redact passwords, access tokens, and API keys in retrieved context
  and generated answers. false = keep original text untouched, bypass redaction.

CONVERSATION_HISTORY_TURNS
  How many prior messages to feed back as context for follow-up questions
  (default: 6). More = better follow-up understanding, longer prompts.


================================================================================
PART 6: HOW CONFLUENCE REST API WORKS
================================================================================

The Confluence REST API is a standard HTTP API.
Every request needs:
  - URL: http://yourconfluence/rest/api/...
  - Auth header: "Authorization: Basic base64(username:password)"
  - Accept: application/json

Key endpoints we use:

  GET /rest/api/space
     ->  List all spaces (used for connection test)

  GET /rest/api/content?spaceKey=ITES&type=page&limit=50&start=0
     ->  Get pages in a space (paginated, 50 at a time)

  GET /rest/api/content/{id}?expand=body.storage,version,ancestors
     ->  Get one page with its HTML content, version info, breadcrumbs

  GET /rest/api/content/search?cql=...&limit=50
     ->  Search using CQL (Confluence Query Language)
     ->  We use: space="ITES" AND lastModified > "2026-06-01" AND type=page

How pagination works:
  Confluence won't return more than 50 pages at once.
  We use start=0, start=50, start=100, ... until results < 50.
  This is the "offset pagination" pattern.


================================================================================
PART 7: WHAT HAPPENS ON FIRST RUN
================================================================================

1. You start the server: uvicorn main:app --host 0.0.0.0 --port 8000

2. Startup sequence (lifespan function in main.py):
   - VectorStore() loads  -  finds empty ChromaDB, creates new collection
   - RAGEngine() loads  -  initialises Gemini client
   - set_shared_state()  -  passes these to the API routes
   - start_scheduler()  -  background thread starts, waits for cron time
   - Warning logged: "Vector store is empty. POST to /index/full"

3. You call: curl -X POST http://localhost:8000/index/full
   - API returns immediately: "Full reindex started in background"
   - Background thread starts run_full_index()

4. Full reindex runs:
   - Tests Confluence connection (if fail  ->  error, doesn't wipe existing data)
   - Calls vs.clear()  ->  wipes ChromaDB
   - ConfluenceClient.crawl()  ->  iterates all pages in all spaces
   - For each page: fetch  ->  clean HTML  ->  chunk  ->  embed  ->  upsert to ChromaDB
   - Saves timestamp to data/index_state.json

5. Now you can search:
   curl -X POST .../search -d '{"question": "..."}'
   - VectorStore.search()  ->  finds top-5 relevant chunks
   - RAGEngine builds prompt  ->  calls Gemini  ->  returns answer

6. Every night at 2 AM (scheduler):
   - run_incremental_index() is called
   - Queries Confluence: "what pages changed since last run?"
   - Re-indexes only those pages (much faster)


================================================================================
PART 8: HYBRID SEARCH  -  VECTOR + KEYWORD
================================================================================

Why we added it:
  Pure vector search is great at MEANING but can miss EXACT terms.
  Ask for an error code like "ERR_4021" or a product name "Vault-X" and
  semantic search might rank a vaguely-related paragraph above the page that
  literally contains that token. Keyword search is the opposite: great at
  exact matches, blind to synonyms.
  Hybrid search runs BOTH and combines them  ->  best of both worlds.

The two retrievers:
  1. VECTOR (dense)   -  ChromaDB cosine similarity (the original search)
  2. KEYWORD (sparse) -  BM25 over the same chunks

  BM25 = the classic search-engine ranking formula (think Lucene/Elasticsearch).
  - Scores a document by how often the query words appear in it,
    down-weighting very common words and very long documents.
  - We use the pure-Python `rank-bm25` library  -  no external search server.
  - The BM25 index lives IN MEMORY, rebuilt from the chunks stored in ChromaDB.
    Any upsert/delete/clear marks it "dirty" so it rebuilds on the next search.
  - If rank-bm25 isn't installed  ->  silently falls back to vector-only.

How the two rankings are combined  -  RRF (Reciprocal Rank Fusion):
  We do NOT try to add a cosine score (0-1) to a BM25 score (unbounded) -
  they're on different scales. Instead we use only the RANK position in
  each list:

      fused_score(chunk) = sum over each list it appears in of  1 / (k + rank)

  - rank is the position (0, 1, 2, ...) in that retriever's result list
  - k = HYBRID_RRF_K (default 60), a smoothing constant
  - A chunk ranked highly by BOTH retrievers gets two contributions  ->  wins
  - A chunk only one retriever found still counts, just less

  Example (k=60):
    Chunk A: vector rank 0, keyword rank 2  ->  1/60 + 1/62 = 0.0328
    Chunk B: vector rank 1 only             ->  1/61        = 0.0164
     ->  A ranks above B

The flow (vector_store._hybrid_search):
  1. Pull top HYBRID_FETCH_K candidates from the vector index
  2. Pull top HYBRID_FETCH_K candidates from the BM25 index
  3. Union them, compute each chunk's RRF score, sort, keep top-K
  4. Backfill a real cosine score for keyword-only hits
     ->  so MIN_SCORE_THRESHOLD filtering downstream still works
  5. Each returned hit carries "keyword_match": True/False

Toggle with HYBRID_SEARCH_ENABLED (default true).


================================================================================
PART 9: AUTHENTICATION  -  SUPABASE LOGIN
================================================================================

What changed:
  The API used to be open. Now (when AUTH_ENABLED=true) every endpoint except
  /health requires a valid login token.

Why Supabase:
  Supabase gives us a hosted Postgres + a ready-made auth system (users,
  passwords, JWT issuing) without us building login/session code ourselves.

Login-only, no sign-up:
  There is intentionally NO public "register" endpoint. Users are created by
  an admin in the Supabase dashboard (Authentication -> Users). This is an
  internal company tool  -  you don't want strangers self-registering.

How a request gets authenticated:
  1. Client calls POST /auth/login with email + password
     - app/auth.login() forwards these to Supabase via the ANON client
     - Supabase verifies and returns a session: access_token + refresh_token
       (the access_token is a JWT  -  a signed token containing the user id)
  2. Client sends that token on every later request:
       Authorization: Bearer <access_token>
  3. get_current_user() (a FastAPI dependency) runs on each protected route:
     - Decodes + verifies the JWT LOCALLY. Supports both symmetric (`HS256` verified against `SUPABASE_JWT_SECRET`) and asymmetric (`RS256`, `ES256`) algorithms. For asymmetric signatures, keys are dynamically fetched from the JWKS endpoint of your `SUPABASE_URL` and cached in memory.
     - No network call to Supabase per request (after keys are cached)  ->  fast
     - Valid    ->  returns {user_id, email, claims}
     - Missing  ->  401, Invalid/expired  ->  401, misconfigured  ->  500

Two Supabase clients, two keys (important security point):
  - ANON key          -  public, only used for the login call
  - SERVICE_ROLE key  -  secret, full DB access, bypasses Row Level Security.
                         Used ONLY server-side for reading/writing our tables.
                         Never expose this to the browser.

Graceful degradation:
  Set AUTH_ENABLED=false (and/or leave Supabase unconfigured) and the
  dependency returns an anonymous user  ->  handy for local dev and unit tests.


================================================================================
PART 10: CONVERSATION MEMORY  -  FOLLOW-UP QUESTIONS
================================================================================

The problem:
  Each /search call used to be stateless. Ask "How do I request VPN access?"
  then "And how long does it take to get approved?" - the second question is
  meaningless on its own ("how long does WHAT take?"). The system had no idea
  what "it" referred to.

The fix  -  remember the recent turns of the conversation:
  Two Supabase tables:
    conversations  -  one row per chat thread (id, user_id, title)
    messages       -  one row per turn (conversation_id, role, content, sources)
                      role is "user" or "assistant"

The flow on /search:
  1. If the request includes a conversation_id, we load the last N messages
     (N = CONVERSATION_HISTORY_TURNS, default 6) via store.get_recent_messages
  2. Those turns are passed into rag_engine.query(history=...) and injected
     into the prompt as a "Recent conversation" block, so Gemini can resolve
     "it" / "that" / "the second option" against the earlier turns
  3. After answering, we persist BOTH the user question and the assistant
     answer as new messages (and create the conversation if it didn't exist)
  4. The response returns conversation_id (reuse it to continue the thread)
     and message_id (the assistant turn  -  used by the feedback endpoint)

Note the distinction:
  - RETRIEVAL still happens on the current question only (we search Confluence
    for the new question's text)
  - The history is used to help Gemini UNDERSTAND the question, not to search

Endpoints:
  GET /conversations             -  list a user's threads
  GET /conversations/{id}        -  full message history of one thread

Like everything Supabase-backed, this no-ops cleanly if Supabase is off  -
search still works, it just won't remember anything.


================================================================================
PART 11: FEEDBACK LOOP  -  THUMBS UP / DOWN + CORRECTIONS
================================================================================

Purpose:
  Capture whether each answer was actually good, so we can (a) measure quality
  over time and (b) collect human corrections to improve retrieval/answers later.

How it works:
  - Every assistant answer has a message_id (returned from /search)
  - Client calls POST /feedback with:
        message_id  -  which answer is being rated
        rating      -  "up" or "down"
        correction  -  (optional) the user's note on what the right answer was
  - store.add_feedback() writes a row to the `feedback` table linked to that
    message_id and the user_id

Why store corrections:
  A thumbs-down plus "the actual VPN approver is the IT Security team, not HR"
  is gold. These corrections are the raw material for future retrieval tuning -
  e.g. spotting pages that should rank higher, or content that's missing/wrong.
  (Storing them is step one; feeding them back into ranking is future work.)


================================================================================
PART 12: QUERY ANALYTICS DASHBOARD
================================================================================

Every /search is logged (best-effort) to the `query_logs` table with:
  question, answered (bool), chunks_used, total_chunks_found, top_score,
  space_key, user_id, conversation_id, created_at

  "answered" = did we use at least one chunk above the relevance threshold?
  (chunks_used > 0). If nothing cleared the bar, the query is a "failure" -
  the system had no good grounding for it.

The analytics helpers (app/store.py) aggregate these logs over a time window
(default 30 days) IN PROCESS  -  pull recent rows, group by normalized
(lowercased) question text, then tally:

  GET /analytics/summary
     ->  totals + success rate (answered / total) over the window

  GET /analytics/top-topics       (top_questions)
     ->  most frequently asked questions  -  what people actually need

  GET /analytics/failed-searches  (failed_searches)
     ->  questions that often returned NO good answer  -  rank by failure count

  GET /analytics/missing-knowledge  (missing_knowledge)
     ->  questions asked but NEVER once successfully answered
     ->  these are your KNOWLEDGE GAPS  -  docs you should write or fix in
         Confluence (then re-index and the gap closes)

Why this matters:
  It turns the search box into a listening tool. Failed + missing-knowledge
  reports tell the documentation team exactly what to write next, driven by
  real user demand instead of guesswork.

Scale note:
  Aggregation pulls up to _ANALYTICS_ROW_CAP (10,000) most-recent rows. The
  summary reports row_cap_hit=true if that limit was reached, so you know the
  numbers are based on the most recent slice rather than all history.
