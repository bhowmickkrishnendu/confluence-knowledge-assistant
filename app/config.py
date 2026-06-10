"""
app/config.py
Loads all settings from the .env file. Every other module imports from here.

Authentication (choose ONE method – both are supported with automatic fallback):
  Method 1 – Username + Password (Confluence Server / Data Center / Cloud):
      CONFLUENCE_USERNAME=your.email@company.com
      CONFLUENCE_PASSWORD=your_password_here

  Method 2 – API Token (Confluence Cloud preferred, also works on Server 7.9+):
      CONFLUENCE_API_TOKEN=your_api_token_here
      CONFLUENCE_USERNAME=your.email@company.com   # still required as the token "user"

  Fallback order:  API Token  →  Username + Password
  At least one complete auth method must be supplied or startup will fail.
"""
from pydantic_settings import BaseSettings
from pydantic import Field, model_validator
from typing import List, Optional
import os


class Settings(BaseSettings):
    # -- Confluence ------------------------------------------------------------
    confluence_base_url: str = Field(..., env="CONFLUENCE_BASE_URL")

    # Auth Method 1: username + password  (either field may be empty if using token)
    confluence_username: Optional[str] = Field(None, env="CONFLUENCE_USERNAME")
    confluence_password: Optional[str] = Field(None, env="CONFLUENCE_PASSWORD")

    # Auth Method 2: API Token  (set this instead of, or in addition to, password)
    # When set, it takes priority over CONFLUENCE_PASSWORD.
    confluence_api_token: Optional[str] = Field(None, env="CONFLUENCE_API_TOKEN")

    @model_validator(mode="after")
    def _check_auth(self) -> "Settings":
        """Ensure at least one usable auth method is configured."""
        has_token    = bool(self.confluence_api_token and self.confluence_username)
        has_userpass = bool(self.confluence_username   and self.confluence_password)
        if not has_token and not has_userpass:
            raise ValueError(
                "Confluence authentication is not configured.\n"
                "Provide either:\n"
                "  • CONFLUENCE_API_TOKEN + CONFLUENCE_USERNAME, or\n"
                "  • CONFLUENCE_USERNAME  + CONFLUENCE_PASSWORD"
            )
        return self

    @property
    def confluence_auth_password(self) -> str:
        """
        Returns the credential to use as the HTTP Basic Auth 'password'.
        API token takes priority; falls back to plain password.
        """
        return self.confluence_api_token or self.confluence_password or ""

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
