"""Single source of truth for environment configuration.

All `.env`-backed values live here. Import as:

    from app.settings import settings
    settings.DATABASE_URL

`.env` remains read-only (see CLAUDE.md). This module reads it, nothing more.
"""
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    # --- Database ---
    DATABASE_URL: str = "postgresql://postgres:postgres123@postgres:5432/cuebedb"

    # --- Auth / JWT ---
    SECRET_KEY: str = "your-very-secret-random-key-minimum-32-characters-make-it-very-random-and-secure"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440

    # --- Admin seed (from .env, applied on every startup by main.seed_admin) ---
    ADMIN_EMAIL: str = "admin@example.com"
    ADMIN_PASSWORD: str = "defaultpassword"

    # --- Customer seed (optional legacy) ---
    CUSTOMER_EMAIL: str | None = None
    CUSTOMER_PASSWORD: str | None = None
    CUSTOMER_NAME: str | None = None
    CUSTOMER_PHONE: str | None = None

    # --- Meta / Facebook (platform's OWN page; per-tenant creds live on `pages` row) ---
    META_APP_ID: str | None = None
    META_APP_SECRET: str | None = None
    META_PAGE_ID: str | None = None
    META_PAGE_ACCESS_TOKEN: str | None = None
    META_WEBHOOK_VERIFY_TOKEN: str | None = None
    NGROK_URL: str | None = None

    # --- LLM (shared across all tenants — v2.1) ---
    OPEN_AI_API_KEY: str | None = None
    OPENAI_ORGANIZATION_ID: str | None = None
    AZURE_OPENAI_API_KEY: str | None = None
    AZURE_OPENAI_ENDPOINT: str | None = None
    AZURE_OPENAI_API_VERSION: str | None = None
    AZURE_OPENAI_DEPLOYMENT: str = "gpt-4o"
    HF_INFERENCE_API_KEY: str | None = None

    # --- Search / tuning ---
    ENABLE_PAID_LLM_RERANKING: bool = True
    HNSW_EF_SEARCH: int = 100
    QUERY_CACHE_MAX_SIZE: int = 1000
    QUERY_CACHE_TTL_SECONDS: int = 24 * 60 * 60
    SEARCH_RATE_LIMIT_PER_CUSTOMER: int = 60
    SEARCH_RATE_LIMIT_PER_IP: int = 120


settings = Settings()
