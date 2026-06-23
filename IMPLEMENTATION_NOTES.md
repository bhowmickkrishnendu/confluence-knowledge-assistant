# Implementation Notes  -  Confluence RAG on RHEL 9 (No Load Balancer)

## Overview

This document covers everything needed to take the Confluence RAG system
from zero to a running production service on your Red Hat Enterprise Linux 9 VM,
without a load balancer, using FastAPI served directly by uvicorn behind
the OS firewall.

---

## Part 1: Pre-flight Checklist

Before starting, confirm these on your RHEL 9 VM:

```bash
# Python 3.11+ available? (3.11 to 3.14 supported)
python3 --version

# Can the VM reach your Confluence server?
# -- Method 1: Username + Password --
curl -u "your.email@company.com:your_password" \
  "https://yourcompany.atlassian.net/wiki/rest/api/space?limit=1"
# Should return JSON with space info, e.g.: {"results":[{"key":"ITES",...}]}

# -- Method 2: API Token (token replaces password in Basic Auth) --
curl -u "your.email@company.com:your_api_token_here" \
  "https://yourcompany.atlassian.net/wiki/rest/api/space?limit=1"
# Should return JSON with space info

# Self-hosted Confluence example:
curl -u "your.email@company.com:your_password_or_token" \
  "http://192.168.1.50:8090/rest/api/space?limit=1"

# Can the VM reach Google APIs? (for Gemini)
curl -s https://generativelanguage.googleapis.com/ | head -5
# Should not time out or refuse connection

# Disk space (ChromaDB + model + logs)
df -h /opt
# Need at least 5 GB free
```

---

## Part 2: Installation

### 2.1 System packages

```bash
sudo dnf update -y
sudo dnf install -y \
    python3.11 python3.11-devel python3-pip \
    gcc gcc-c++ git curl wget

# Optional: if your distro provides newer versions, Python 3.12/3.13/3.14
# can also be used with this project.
```

### 2.2 Deploy project files

```bash
# If you have the zip:
sudo mkdir -p /opt/confluence_rag
sudo unzip confluence_rag.zip -d /opt/confluence_rag
cd /opt/confluence_rag

# OR if using git:
sudo git clone https://your-git-server/confluence_rag.git /opt/confluence_rag
cd /opt/confluence_rag
```

### 2.3 Create dedicated service user

```bash
# A non-login system user  -  principle of least privilege
sudo useradd --system --no-create-home \
             --shell /sbin/nologin ragapp

# Own the project directory
sudo chown -R ragapp:ragapp /opt/confluence_rag
```

### 2.4 Python virtual environment

```bash
cd /opt/confluence_rag

# Create venv as the app user
sudo -u ragapp python3 -m venv venv

# Install dependencies
sudo -u ragapp venv/bin/pip install --upgrade pip
sudo -u ragapp venv/bin/pip install -r requirements.txt

# This downloads the embedding model the first time (~90 MB)
# Run this once to pre-download it:
sudo -u ragapp venv/bin/python3 -c "
from sentence_transformers import SentenceTransformer
SentenceTransformer('all-MiniLM-L6-v2')
print('Embedding model downloaded successfully')
"
```

---

## Part 3: Configuration

### 3.1 Create the .env file

```bash
sudo cp /opt/confluence_rag/.env.example /opt/confluence_rag/.env
sudo nano /opt/confluence_rag/.env
```

Fill in all values:

```ini
# Confluence  -  self-hosted example:
CONFLUENCE_BASE_URL=http://192.168.10.50:8090
# OR cloud:
CONFLUENCE_BASE_URL=https://yourcompany.atlassian.net/wiki

# ==========================================================================
# AUTHENTICATION  -  choose ONE method (API token takes priority if both set)
# ==========================================================================

# Method 1: Username + Password  (Server / Data Center / Cloud)
CONFLUENCE_USERNAME=john.doe@company.com
CONFLUENCE_PASSWORD=your_password_here

# Method 2: API Token  (recommended for Confluence Cloud)
# Generate at: https://id.atlassian.com/manage-profile/security/api-tokens
# Keep CONFLUENCE_USERNAME set; leave CONFLUENCE_PASSWORD empty or remove it.
#CONFLUENCE_API_TOKEN=your_api_token_here

# ==========================================================================

# Comma-separated space keys (no spaces between)
# Find in Confluence: Browse -> Space -> Space Settings -> Space Key
CONFLUENCE_SPACE_KEYS=ITES,HR,OPS

# Gemini key from https://aistudio.google.com/
GEMINI_API_KEY=AIzaSy...

# Where to persist the vector database on this VM
CHROMA_DB_PATH=/opt/confluence_rag/data/chroma_db

# Reindex cron (UTC): default 2 AM daily
REINDEX_CRON=0 2 * * *

# ==========================================================================
# SUPABASE  -  auth (login) + DB for feedback, conversation memory, analytics
# Settings -> API in your Supabase project. See Part 14 for full setup.
# ==========================================================================
SUPABASE_URL=https://your-project.supabase.co
SUPABASE_ANON_KEY=your_supabase_anon_key
SUPABASE_SERVICE_ROLE_KEY=your_supabase_service_role_key   # keep secret
SUPABASE_JWT_SECRET=your_supabase_jwt_secret               # optional; required only for symmetric HS256 tokens
AUTH_ENABLED=true                     # false = run fully open (no login)
MASK_SENSITIVE_INFO=true              # false = disable masking passwords/keys/tokens from outputs
CONVERSATION_HISTORY_TURNS=6
```

> **Which method should I use?**
> - **Confluence Cloud** → use API Token (more secure, password auth is being deprecated)
> - **Confluence Server / Data Center** → either works; password is simplest for AD/LDAP accounts
> - The startup log confirms: `Confluence auth method: API Token (user: ...)` or `Username + Password`

### 3.2 Protect the .env file

```bash
# Only the ragapp user can read it  -  no one else
sudo chown ragapp:ragapp /opt/confluence_rag/.env
sudo chmod 600 /opt/confluence_rag/.env
```

### 3.3 Create data directories

```bash
sudo -u ragapp mkdir -p /opt/confluence_rag/data/chroma_db
sudo -u ragapp mkdir -p /opt/confluence_rag/logs
```

---

## Part 4: Test Before Running as a Service

Always test manually first  -  it's easier to debug:

```bash
cd /opt/confluence_rag

# Run as the ragapp user, loading the .env
sudo -u ragapp bash -c "
  set -a; source .env; set +a
  venv/bin/uvicorn main:app --host 0.0.0.0 --port 8000
"
```

In another terminal:

```bash
# Health check (never requires auth)
curl http://localhost:8000/health

# NOTE: with AUTH_ENABLED=true, every endpoint below except /health needs a
# Bearer token. Either log in first (see Part 14) and export the token:
#   TOKEN=$(curl -s -X POST http://localhost:8000/auth/login \
#     -H "Content-Type: application/json" \
#     -d '{"email":"you@company.com","password":"..."}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
# ...then add  -H "Authorization: Bearer $TOKEN"  to each call below.
# Or, for quick local testing only, set AUTH_ENABLED=false in .env.

# Check status (no pages indexed yet)
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/status

# Trigger first full index (takes a few minutes depending on page count)
curl -X POST -H "Authorization: Bearer $TOKEN" http://localhost:8000/index/full

# Watch the logs in the first terminal to see progress
# Then test a search
curl -X POST http://localhost:8000/search \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"question": "How do I request access to the HR portal?"}'
```

Press Ctrl+C to stop when done testing.

---

## Part 5: Systemd Service

Running as a systemd service means the application:
- Starts automatically when the VM boots
- Restarts automatically if it crashes
- Has its logs in journald

### 5.1 Create the service file

```bash
sudo tee /etc/systemd/system/confluence-rag.service > /dev/null << 'EOF'
[Unit]
Description=Confluence RAG API
Documentation=https://github.com/yourorg/confluence-rag
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ragapp
Group=ragapp
WorkingDirectory=/opt/confluence_rag
EnvironmentFile=/opt/confluence_rag/.env

ExecStart=/opt/confluence_rag/venv/bin/uvicorn main:app \
    --host 0.0.0.0 \
    --port 8000 \
    --workers 2 \
    --log-level info

# Restart policy  -  restart after 5 seconds on any failure
Restart=always
RestartSec=5

# Logging
StandardOutput=journal
StandardError=journal
SyslogIdentifier=confluence-rag

# Security hardening
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ReadWritePaths=/opt/confluence_rag/data /opt/confluence_rag/logs

[Install]
WantedBy=multi-user.target
EOF
```

### 5.2 Enable and start

```bash
# Reload systemd so it sees the new file
sudo systemctl daemon-reload

# Enable: start automatically on boot
sudo systemctl enable confluence-rag

# Start now
sudo systemctl start confluence-rag

# Check it's running
sudo systemctl status confluence-rag

# Watch live logs
sudo journalctl -u confluence-rag -f
```

### 5.3 Useful service commands

```bash
sudo systemctl stop confluence-rag        # stop
sudo systemctl restart confluence-rag     # restart (e.g., after .env change)
sudo systemctl status confluence-rag      # current status

# View last 100 log lines
sudo journalctl -u confluence-rag -n 100

# View logs since midnight
sudo journalctl -u confluence-rag --since today
```

---

## Part 6: Firewall Configuration

Your VM uses firewalld. Open port 8000 for your internal network only:

```bash
# Option A: Open to all (not recommended for production)
sudo firewall-cmd --permanent --add-port=8000/tcp
sudo firewall-cmd --reload

# Option B: Open only to specific internal subnet (recommended)
# Replace 192.168.10.0/24 with your office network subnet
sudo firewall-cmd --permanent --add-rich-rule='
  rule family="ipv4"
  source address="192.168.10.0/24"
  port protocol="tcp" port="8000"
  accept'
sudo firewall-cmd --reload

# Verify rules
sudo firewall-cmd --list-all
```

---

## Part 7: First-Time Indexing

After the service is running, trigger the initial index:

```bash
# Trigger full crawl (runs in background, returns immediately)
curl -X POST http://your-vm-ip:8000/index/full

# Monitor progress (run every 30 seconds)
watch -n 30 'curl -s http://your-vm-ip:8000/status | python3 -m json.tool'

# OR watch the application logs
sudo journalctl -u confluence-rag -f
```

How long does it take?
- 50 pages:  ~1 - 2 minutes
- 200 pages: ~5 - 8 minutes
- 500 pages: ~15 - 20 minutes

(Most time is network I/O to Confluence + embedding computation on CPU)

---

## Part 8: Re-indexing When Pages Change

### Strategy

| Situation | Action | Command |
|-----------|--------|---------|
| Nightly automatic | Cron (2 AM UTC) | Runs automatically |
| You just edited a page | Re-index that page | `curl -X POST .../index/page/PAGE_ID` |
| Many pages changed | Incremental | `curl -X POST .../index/incremental` |
| Major restructure | Full rebuild | `curl -X POST .../index/full` |

### Finding a page ID in Confluence

1. Open the Confluence page in your browser
2. Click "..." (more options)  ->  Page Information
3. The URL will contain `pageId=XXXXXXX`

OR extract from the URL:
`http://confluence/pages/viewpage.action?pageId=12345678`  ->  ID is `12345678`

### Re-index a specific page immediately

```bash
curl -X POST http://your-vm-ip:8000/index/page/12345678
```

Response:
```json
{
  "page_id": "12345678",
  "title": "VPN Access Policy",
  "chunks_added": 4
}
```

---

## Part 9: How Your UI Will Integrate

The UI flow is: **log in once → call `/search` with the token → optionally
collect feedback**. Full auth/feedback/analytics details are in Part 14.

### Step 1 - log in (once per session)

```
POST /auth/login   { "email": "...", "password": "..." }
-> { "access_token": "ey...", "refresh_token": "...", "expires_at": ... }
```
Store `access_token` and send it as `Authorization: Bearer <token>` on every
subsequent call.

### Step 2 - POST /search

**Request** (add `Authorization: Bearer <token>`):
```json
{
  "question": "How do I request access to the ITES ticketing system?",
  "top_k": 5,
  "space_key": "ITES",
  "conversation_id": null
}
```

**Response:**
```json
{
  "answer": "To request access to the ITES ticketing system, submit a ticket in ServiceDesk...",
  "sources": [
    {
      "title": "ITES Access Request Procedure",
      "url": "http://confluence/pages/viewpage.action?pageId=12345",
      "space_key": "ITES",
      "score": 0.92
    },
    {
      "title": "New Employee Onboarding Checklist",
      "url": "http://confluence/pages/viewpage.action?pageId=67890",
      "space_key": "ITES",
      "score": 0.78
    }
  ],
  "chunks_used": 3,
  "total_chunks_found": 3,
  "conversation_id": "0e7b...c1",
  "message_id": "9a44...f2"
}
```

**Your UI should display:**
- `answer` as the main response text
- `sources` as clickable links  -  "Read more in: [title]"
- 👍 / 👎 buttons that POST the `message_id` to `/feedback`

**Conversation memory:** store the returned `conversation_id` and pass it back on
the next `/search` to keep context for follow-up questions. Omit it (or send
`null`) to start a fresh thread.

**Optional parameters:**
- `space_key`: restrict to one Confluence space (useful if you have ITES, HR, OPS spaces)
- `top_k`: how many source chunks to retrieve (default 5, max 20)
- `min_score`: minimum relevance threshold (0 - 1, default 0.25)
- `conversation_id`: continue an existing conversation thread

---

## Part 10: Monitoring and Maintenance

### Check current status

```bash
curl -s http://your-vm-ip:8000/status | python3 -m json.tool
```

Returns:
```json
{
  "index": {
    "last_full_index": "2026-06-01T02:00:00Z",
    "last_incremental_index": "2026-06-04T02:00:00Z",
    "total_pages_indexed": 312,
    "total_chunks_indexed": 1840,
    "status": "ok"
  },
  "scheduler": {
    "running": true,
    "cron": "0 2 * * *",
    "jobs": [{ "next_run": "2026-06-05T02:00:00+00:00" }]
  },
  "vector_store": {
    "live_chunk_count": 1840
  }
}
```

### Application logs

```bash
# Live logs
sudo journalctl -u confluence-rag -f

# Last hour
sudo journalctl -u confluence-rag --since "1 hour ago"

# Application log file (rotated daily, kept 30 days)
tail -f /opt/confluence_rag/logs/app.log
```

### List all indexed pages

```bash
curl -s "http://your-vm-ip:8000/index/pages" | python3 -m json.tool
# Filter by space:
curl -s "http://your-vm-ip:8000/index/pages?space_key=ITES" | python3 -m json.tool
```

### Remove a deleted Confluence page from index

```bash
curl -X DELETE http://your-vm-ip:8000/index/page/12345678
```

---

## Part 11: Updating the Application

When you update the code:

```bash
cd /opt/confluence_rag

# Pull latest code
sudo -u ragapp git pull origin main

# If requirements.txt changed:
sudo -u ragapp venv/bin/pip install -r requirements.txt

# Restart the service
sudo systemctl restart confluence-rag

# Verify it came back up
sudo systemctl status confluence-rag
sudo journalctl -u confluence-rag -n 20
```

---

## Part 12: Known Limitations and Operational Notes

| Item | Note |
|------|------|
| Confluence attachments (PDFs, Word docs) | Not indexed  -  text in page body only |
| Non-English pages | Supported but answer quality may vary |
| Very long pages (100+ KB HTML) | Chunked into multiple pieces  -  works fine |
| Gemini rate limits | Free tier: 15 req/min. For heavy use, upgrade to paid |
| Embedding model | Runs on CPU  -  each query takes ~50 - 200ms |
| ChromaDB size | ~500 pages  ->  ~50 - 100 MB on disk |
| Concurrent searches | uvicorn with 2 workers handles ~20 concurrent users |
| Password rotation | Update .env and restart: `systemctl restart confluence-rag` |

---

## Part 13: Containerized Deployment (Docker)

Docker allows running the Confluence RAG service inside a lightweight container, packaging the correct OS dependencies, Python runtime, and pre-cached machine learning models without manual installation.

### 13.1 Build the Docker Image

Build the Docker image using the provided `Dockerfile`. This will also download and cache the sentence-transformers model inside the image.

```bash
cd /opt/confluence_rag

# Build and tag the image
docker build -t confluence-rag:latest .
```

### 13.2 Configure Host Directory Permissions

The Docker container runs as a non-root system user (`ragapp` with UID/GID `10001`) for security hardening. Before running the container with volume mounts, create the directories on the host and ensure they are writable by UID `10001`:

```bash
# Create local data and log directories on host
mkdir -p ./data ./logs

# Change ownership of these directories to the container user's GID/UID
sudo chown -R 10001:10001 ./data ./logs
```

### 13.3 Run the Container

Run the container using `docker run`, mounting the local volumes and passing the `.env` file:

```bash
docker run -d \
  --name confluence-rag \
  -p 8000:8000 \
  --env-file .env \
  -v "$(pwd)/data:/app/data" \
  -v "$(pwd)/logs:/app/logs" \
  --restart unless-stopped \
  confluence-rag:latest
```

### 13.4 Running with Docker Compose (Recommended)

Alternatively, manage your deployment easily using Docker Compose. Create a `docker-compose.yml` file in the root of the project:

```yaml
services:
  confluence-rag:
    build: .
    image: confluence-rag:latest
    container_name: confluence-rag
    ports:
      - "8000:8000"
    env_file:
      - .env
    environment:
      - MODEL_CACHE_DIR=/app/model_cache
      - CHROMA_DB_PATH=/app/data/chroma_db
      - LOG_FILE=/app/logs/app.log
    volumes:
      - ./data:/app/data
      - ./logs:/app/logs
    restart: unless-stopped
```

Ensure permissions on host `./data` and `./logs` directories are set (see Step 13.2) and launch using:

```bash
# Start container in background
docker compose up -d

# Watch container logs
docker compose logs -f
```

### 13.5 Container Management and Monitoring

```bash
# Check running status and health (monitored via the /health endpoint check)
docker ps

# Watch log outputs
docker logs -f confluence-rag

# Stop the container
docker stop confluence-rag

# Start it back up
docker start confluence-rag

# Remove container
docker rm -f confluence-rag
```

---

## Part 14: Authentication, Feedback & Analytics (Supabase)

Supabase provides the **login** layer and the **Postgres database** behind three
features added on top of the core RAG engine:

| Feature | What it does | Storage |
|---------|--------------|---------|
| Auth (login only) | Bearer-token protection on every endpoint except `/health` | `auth.users` (Supabase) |
| Conversation memory | Carries prior turns as context for follow-up questions | `conversations`, `messages` |
| Feedback loop | 👍/👎 ratings + optional corrections | `feedback` |
| Query analytics | Top topics, failed searches, knowledge gaps | `query_logs` |

> There is **no public sign-up** - users are created by an admin in the Supabase
> dashboard. The app only ever *logs in* existing users.

### 14.1 One-time Supabase setup

1. Create a project at https://supabase.com.
2. Open **SQL Editor**, paste the contents of `supabase/schema.sql` from this
   repo, and run it. This creates `conversations`, `messages`, `feedback`,
   `query_logs` (with indexes + Row Level Security).
3. Copy these into `.env` (from **Settings → API**):
    - `SUPABASE_URL`
    - `SUPABASE_ANON_KEY` (public; used only for login)
    - `SUPABASE_SERVICE_ROLE_KEY` (**secret**; backend DB access, bypasses RLS)
    - `SUPABASE_JWT_SECRET` (**Settings → API → JWT Settings**; optional, required only for legacy symmetric HS256 tokens)
    - `MASK_SENSITIVE_INFO` (optional; defaults to `true`. Set to `false` to disable redacting sensitive values like passwords or keys)
4. Set `AUTH_ENABLED=true`.
5. Create users in **Authentication → Users → Add user** (set "Auto Confirm").

> The backend connects with the **service-role key**, so it bypasses RLS. The
> RLS policies in `schema.sql` only matter if a future frontend queries Supabase
> directly with a user token.

### 14.2 How auth is enforced

- `POST /auth/login` exchanges email+password for a Supabase session via the
  anon client and returns `access_token` / `refresh_token`.
- Every protected route depends on `get_current_user`, which verifies the
  access-token JWT **locally**. It automatically supports both symmetric (`HS256` verified against `SUPABASE_JWT_SECRET`) and asymmetric (`RS256`, `ES256`) algorithms. For asymmetric signatures (default in newer Supabase projects), public keys are dynamically fetched from the JWKS endpoint of your `SUPABASE_URL` and cached locally, avoiding per-request network round-trips.
- Tokens expire (default 1 hour). Clients re-login or use the `refresh_token`
  against Supabase's `/auth/v1/token?grant_type=refresh_token` endpoint.
- `AUTH_ENABLED=false` disables all of this (requests run as an anonymous user);
  use only for local dev or air-gapped deployments without Supabase.

### 14.3 Login

```bash
curl -X POST http://your-vm-ip:8000/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"user@company.com","password":"••••••"}'
# -> { "access_token": "ey...", "refresh_token": "...", "expires_at": 1750000000, ... }

# Reuse the token on every other call:
export TOKEN="ey..."
curl -H "Authorization: Bearer $TOKEN" http://your-vm-ip:8000/status
```

### 14.4 Feedback loop

After a `/search`, rate the answer using the returned `message_id`:

```bash
curl -X POST http://your-vm-ip:8000/feedback \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"message_id":"9a44...f2","rating":"down","correction":"The correct VPN client is GlobalProtect, not AnyConnect."}'
# -> { "id": "...", "status": "recorded" }
```

Ratings and corrections are stored in the `feedback` table for future retrieval
tuning. (Corrections are **persisted only** at this stage - they are not yet
injected into live retrieval.)

To review collected feedback, query Supabase directly, e.g. in the SQL editor:

```sql
select f.rating, f.correction, m.content as answer, f.created_at
from feedback f join messages m on m.id = f.message_id
order by f.created_at desc;
```

### 14.5 Conversation memory

`/search` returns a `conversation_id`. Pass it back to continue the thread; the
last `CONVERSATION_HISTORY_TURNS` (default 6) messages are fed to the model as
context so follow-ups resolve.

```bash
# First question - starts a new conversation
CID=$(curl -s -X POST http://your-vm-ip:8000/search \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"question":"How do I request VPN access?"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["conversation_id"])')

# Follow-up - reuses the context ("for contractors?")
curl -X POST http://your-vm-ip:8000/search \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d "{\"question\":\"And for contractors?\",\"conversation_id\":\"$CID\"}"

# Review a thread
curl -H "Authorization: Bearer $TOKEN" http://your-vm-ip:8000/conversations
curl -H "Authorization: Bearer $TOKEN" http://your-vm-ip:8000/conversations/$CID
```

### 14.6 Query analytics

Every `/search` is logged to `query_logs` (question, answered yes/no, scores,
space). The analytics endpoints aggregate it over a `?days=N` window:

```bash
curl -H "Authorization: Bearer $TOKEN" "http://your-vm-ip:8000/analytics/summary?days=30"
curl -H "Authorization: Bearer $TOKEN" "http://your-vm-ip:8000/analytics/top-topics?days=30&limit=20"
curl -H "Authorization: Bearer $TOKEN" "http://your-vm-ip:8000/analytics/failed-searches?days=30"
curl -H "Authorization: Bearer $TOKEN" "http://your-vm-ip:8000/analytics/missing-knowledge?days=30"
```

- **summary** - total queries, answered, failed, success rate
- **top-topics** - most-frequently asked questions (most-searched topics)
- **failed-searches** - questions that returned no grounded answer
- **missing-knowledge** - questions asked but *never* successfully answered (the
  clearest signal of documentation gaps to fill in Confluence)

> Analytics aggregate in-process over the most recent rows (capped at 10,000 per
> window). For very high volume, move aggregation into SQL views/functions.

### 14.7 Operational notes

- **Secrets:** `SUPABASE_SERVICE_ROLE_KEY` and `SUPABASE_JWT_SECRET` are highly
  sensitive - they live only in `.env` (chmod 600, see Part 3.2), never in git.
- **Degraded mode:** if Supabase env vars are unset, search still works; login,
  memory, feedback and analytics are simply disabled (logged at startup).
- **New dependencies:** `supabase` and `PyJWT` (already in `requirements.txt`) -
  run `pip install -r requirements.txt` after pulling this change.
- **Startup check:** the log prints whether Supabase is configured and warns if
  `AUTH_ENABLED=true` but both `SUPABASE_JWT_SECRET` and `SUPABASE_URL` are missing (which would reject
  all requests).

