# =============================================================================
# Dockerfile  -  Confluence RAG
# Multi-stage/cached build on python:3.11-slim
# =============================================================================

FROM python:3.11-slim

# Prevent Python from writing .pyc files and enable unbuffered logging
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MODEL_CACHE_DIR=/app/model_cache \
    HF_HOME=/app/model_cache

WORKDIR /app

# Install basic OS utilities (curl for container healthcheck)
# build-essential is included in case any dependencies require native compilation
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Install python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Pre-download embedding model during the image build to keep container startup fast
# and allow offline execution in restricted network environments.
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('all-MiniLM-L6-v2')"

# Copy application source code
COPY app/ app/
COPY main.py .

# Create application data, logs and cache directories, and set up a non-root system user for security
RUN mkdir -p /app/data /app/logs /app/model_cache && \
    groupadd -g 10001 ragapp && \
    useradd -u 10001 -g ragapp -m -s /sbin/nologin ragapp && \
    chown -R ragapp:ragapp /app

# Switch to the non-root user
USER ragapp

# Document port 8000
EXPOSE 8000

# Expose volumes for persistent ChromaDB store and application logs
VOLUME ["/app/data", "/app/logs"]

# Healthcheck to verify the FastAPI webserver is active and responding
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Start the application
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
