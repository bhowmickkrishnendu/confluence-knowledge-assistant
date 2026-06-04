"""
app/config.py
Loads all settings from the .env file. Every other module imports from here.
"""
from pydantic_settings import BaseSettings
from pydantic import Field
from typing import List, Optional
import os


class Settings(BaseSettings):
    # -- Confluence ------------------------------------------------------------
    confluence_base_url: str = Field(..., env="CONFLUENCE_BASE_URL")
    confluence_username: str = Field(..., env="CONFLUENCE_USERNAME")
    confluence_password: str = Field(..., env="CONFLUENCE_PASSWORD")

    # Space keys come as a comma-separated string; we parse into a list
    confluence_space_keys_raw: str = Field("", env="CONFLUENCE_SPACE_KEYS")
    confluence_page_ids_raw: str   = Field("", env="CONFLUENCE_PAGE_IDS")

    @property
    def confluence_space_keys(self) -> List[str]:
        raw = self.confluence_space_keys_raw or os.environ.get("CONFLUENCE_SPACE_KEYS", "")
        return [k.strip() for k in raw.split(",") if k.strip()]

    @property
    def confluence_page_ids(self) -> List[str]:
        raw = self.confluence_page_ids_raw or os.environ.get("CONFLUENCE_PAGE_IDS", "")
        return [i.strip() for i in raw.split(",") if i.strip()]

    # -- Gemini ----------------------------------------------------------------
    gemini_api_key: str = Field(..., env="GEMINI_API_KEY")

    # -- Vector Store ----------------------------------------------------------
    chroma_db_path: str  = Field("./data/chroma_db", env="CHROMA_DB_PATH")
    embedding_model: str = Field("all-MiniLM-L6-v2", env="EMBEDDING_MODEL")
    top_k_results: int   = Field(5, env="TOP_K_RESULTS")
    chunk_size: int      = Field(800, env="CHUNK_SIZE")
    chunk_overlap: int   = Field(100, env="CHUNK_OVERLAP")
    # Local directory for caching transformer models (avoids re-downloading)
    hf_cache_dir: str = Field("./model_cache", env="MODEL_CACHE_DIR")

    # Backwards-compatible alias for older configs
    @property
    def model_cache_dir(self) -> str:
        return self.hf_cache_dir

    # -- Reindex ---------------------------------------------------------------
    reindex_cron: str = Field("0 2 * * *", env="REINDEX_CRON")

    # -- API Server ------------------------------------------------------------
    api_host: str = Field("0.0.0.0", env="API_HOST")
    api_port: int = Field(8000, env="API_PORT")

    # -- Logging ---------------------------------------------------------------
    log_level: str = Field("INFO", env="LOG_LEVEL")
    log_file: str  = Field("./logs/app.log", env="LOG_FILE")

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"


# Singleton  -  import this everywhere
settings = Settings()

# Ensure HF_HOME is set early so downstream modules (transformers/sentence-transformers)
# will respect the configured model cache directory even if they are imported later.
try:
    os.environ.setdefault('HF_HOME', os.path.abspath(settings.model_cache_dir))
except Exception:
    pass
