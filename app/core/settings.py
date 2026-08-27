"""Single source of truth for environment configuration.

All `.env`-backed values live here. Import as:

    from app.core.settings import settings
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

    # --- LLM ---
    OPEN_AI_API_KEY: str | None = None

    # --- Redis / ARQ (S7.M1 — async enrichment queue) ---
    REDIS_URL: str = "redis://redis:6379/0"

    # --- Search / tuning ---
    HNSW_EF_SEARCH: int = 100
    QUERY_CACHE_MAX_SIZE: int = 1000
    QUERY_CACHE_TTL_SECONDS: int = 24 * 60 * 60
    SEARCH_RATE_LIMIT_PER_CUSTOMER: int = 60
    SEARCH_RATE_LIMIT_PER_IP: int = 120

    # --- Cost cap (S9.M4) ---
    # When today's cumulative OpenAI cost (USD) exceeds this, non-critical
    # LLM calls (enrichment / embeddings) are throttled. Critical calls
    # (webhook intent classify) still run. Set to 0 to disable the cap.
    DAILY_OPENAI_USD_CAP: float = 10.0
    COST_CAP_REFRESH_SECONDS: int = 60

    # --- Search overhaul flags (see docs/reports/product-search-gap-analysis-20260827.md) ---
    # Defaults tuned for correctness of live-user follow-up flow (Bangla / Banglish
    # customer transcripts confirm the legacy defaults broke pronoun resolution and
    # use-case queries). Override any single flag via .env if regression appears.
    SEARCH_HYBRID_ENABLED: bool = False              # A3 — parallel keyword + vector via RRF (heavier change, off)
    SEARCH_TYPE_GATE_MODE: str = "penalty"           # A1 — "penalty" fixes over-rejection of use-case queries
    QUERY_REWRITER_ENABLED: bool = True              # B1 — fixes pronoun follow-ups like "i want this", "ami ata nite chai"
    SEARCH_FUZZY_BACKFILL_ENABLED: bool = True       # C2 — cheap, additive; surfaces typo matches
    SEARCH_RESULT_CACHE_ENABLED: bool = True         # C1 — pure win; invalidated on approve/reject/enrich
    SEARCH_PRE_EXPAND_ENABLED: bool = False          # B2 — off until we validate expansion terms don't over-fetch
    SEARCH_CACHE_TTL_SECONDS: int = 600              # C1 — 10 minutes
    SEARCH_CACHE_PER_PAGE: int = 500                 # C1 — LRU cap per page
    SEARCH_CACHE_PAGES: int = 500                    # C1 — LRU cap on tracked pages


settings = Settings()
