"""Single source of truth for environment configuration.

All `.env`-backed values live here. Import as:

    from app.core.settings import settings
    settings.DATABASE_URL

`.env` remains read-only (see CLAUDE.md). This module reads it, nothing more.
"""
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The value older versions fell back to. It is public, so it is never accepted.
_OLD_PLACEHOLDER = "your-very-secret-random-key-minimum-32-characters-make-it-very-random-and-secure"
_MIN_SECRET_LEN = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    # --- Database ---
    DATABASE_URL: str = "postgresql://postgres:postgres123@postgres:5432/nuronixisdb"

    # --- Auth / JWT ---
    SECRET_KEY: str   # signs every login token; no default on purpose (see the validator below)
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440

    @field_validator("SECRET_KEY")
    @classmethod
    def _real_secret_key(cls, value: str) -> str:
        if value == _OLD_PLACEHOLDER or len(value) < _MIN_SECRET_LEN:
            raise ValueError(
                f"SECRET_KEY must be a random value of at least {_MIN_SECRET_LEN} characters, not the old placeholder. "
                "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(48))\""
            )
        return value

    # --- Admin seed (from .env, applied on every startup by main.seed_admin) ---
    ADMIN_EMAIL: str = "admin@example.com"
    ADMIN_PASSWORD: str = "defaultpassword"

    # --- Customer seed (optional legacy) ---
    CUSTOMER_EMAIL: str | None = None
    CUSTOMER_PASSWORD: str | None = None
    CUSTOMER_NAME: str | None = None
    CUSTOMER_PHONE: str | None = None

    # --- Meta / Facebook (one "Nuronixis" app for every Page; per-page tokens live on `pages`) ---
    META_APP_ID: str | None = None
    META_APP_SECRET: str | None = None
    # Cloudflare Turnstile ("I'm human" check on the login pages). Empty = check off (local dev).
    TURNSTILE_SECRET_KEY: str | None = None
    META_WEBHOOK_VERIFY_TOKEN: str | None = None
    META_GRAPH_API_VERSION: str = "v26.0"
    # Facebook Login for Business (self-serve "Connect Facebook Page")
    META_LOGIN_CONFIG_ID: str | None = None
    META_OAUTH_REDIRECT_URI: str | None = None  # must match the dashboard entry exactly
    FRONTEND_URL: str = "https://nuronixis.com"
    # Google Sheets (order records): one OAuth client of the Nuronixis Google Cloud project. Shop owners and the
    # super admin press "Connect Google Sheet"; the app may only touch files it created (drive.file scope).
    GOOGLE_OAUTH_CLIENT_ID: str | None = None
    GOOGLE_OAUTH_CLIENT_SECRET: str | None = None
    GOOGLE_OAUTH_REDIRECT_URI: str | None = None  # e.g. https://api.nuronixis.com/api/google/oauth/callback
    # Root of uploaded files (docker-compose mounts ./media here). Only the
    # media/site/ subtree (website branding) is served publicly.
    MEDIA_ROOT: str = "media"
    NGROK_URL: str | None = None

    # --- Redis / ARQ (S7.M1 — async enrichment queue) ---
    REDIS_URL: str = "redis://redis:6379/0"
    # Separate Redis for the bot's conversation memory: memory only, no disk (integrations/chat_memory.py).
    CHAT_REDIS_URL: str = "redis://redis-chat:6379/0"
    # Third Redis: only the first page of default list views (core/list_cache.py). Memory only, evicts oldest,
    # so the ARQ queue in REDIS_URL is never touched. If it is unreachable the lists answer from Postgres.
    LIST_CACHE_URL: str = "redis://redis-cache:6379/0"
    LIST_CACHE_ENABLED: bool = True
    LIST_CACHE_TTL_SECONDS: int = 60

    # --- Search / tuning ---
    HNSW_EF_SEARCH: int = 100
    QUERY_CACHE_MAX_SIZE: int = 1000
    QUERY_CACHE_TTL_SECONDS: int = 24 * 60 * 60
    SEARCH_RATE_LIMIT_PER_CUSTOMER: int = 60
    SEARCH_RATE_LIMIT_PER_IP: int = 120

    # --- Search overhaul flags (see docs/reports/product-search-gap-analysis-20260827.md) ---
    # Defaults tuned for correctness of live-user follow-up flow (Bangla / Banglish
    # customer transcripts confirm the legacy defaults broke pronoun resolution and
    # use-case queries). Override any single flag via .env if regression appears.
    SEARCH_TYPE_GATE_MODE: str = "penalty"           # A1 — "penalty" fixes over-rejection of use-case queries
    SEARCH_FUZZY_BACKFILL_ENABLED: bool = True       # C2 — cheap, additive; surfaces typo matches
    SEARCH_RESULT_CACHE_ENABLED: bool = True         # C1 — pure win; invalidated on approve/reject/enrich

    # --- Messenger bot ---
    # System commands are handled by code, everything else by one AI decision
    # (see app/modules/bot/services/ai).
    # Quiet time (seconds) before the bot answers a batch of rapid free-text
    # messages together; the AI engine only. 0 turns combining off.
    BOT_COMBINE_QUIET_SECONDS: float = 6.0
    # Daily AI spend per Page (USD). Past it the bot answers in light mode (cheap
    # AI call + plain product search) for the rest of the day. 0 = no cap.
    BOT_DAILY_AI_CAP_USD: float = 1.0
    SEARCH_PRE_EXPAND_ENABLED: bool = False          # B2 — off until we validate expansion terms don't over-fetch
    SEARCH_CACHE_TTL_SECONDS: int = 600              # C1 — 10 minutes
    SEARCH_CACHE_PER_PAGE: int = 500                 # C1 — LRU cap per page
    SEARCH_CACHE_PAGES: int = 500                    # C1 — LRU cap on tracked pages

    # --- Server / worker capacity (subscription capacity redesign, Phase 5) ---
    # Single source of truth for "how big is this box" — read once at process
    # start by both the API and the ARQ worker. Not editable from the admin
    # panel: ARQ's concurrency (max_jobs) can only be set when a worker
    # process starts, so there is no live "apply" step to build a form
    # around — .env + a container restart IS the apply step. Settings shows
    # these values read-only, never as an input form. See docs/plan for the
    # worker-room formula rationale (70% of double the cores; the rest is
    # left for Postgres/Redis/OS/the API process itself).
    #
    # SERVER_CORES alone drives the worker room (server_configured /
    # total_workers below). The other three drive storage/cost math in
    # server_capacity_service.py and are independent of worker sizing —
    # a box can have cores set (workers sized) before its price/disk size
    # is filled in, or vice versa; each capability gates on what it needs.
    SERVER_NAME: str = "Server"
    SERVER_CORES: int | None = None
    SERVER_SIZE_GB: float | None = None
    SERVER_PRICE_BDT: int | None = None
    SERVER_DURATION_DAYS: int | None = None

    @property
    def server_configured(self) -> bool:
        """Worker room is knowable — only needs SERVER_CORES."""
        return self.SERVER_CORES is not None and self.SERVER_CORES > 0

    @property
    def server_fully_configured(self) -> bool:
        """Storage/cost math is knowable — needs all four values, used by
        server_capacity_service.get_server_config()."""
        return (
            self.server_configured
            and self.SERVER_SIZE_GB is not None and self.SERVER_SIZE_GB > 0
            and self.SERVER_PRICE_BDT is not None and self.SERVER_PRICE_BDT > 0
            and self.SERVER_DURATION_DAYS is not None and self.SERVER_DURATION_DAYS > 0
        )

    @property
    def total_workers(self) -> int:
        """floor(cores * 2 * 0.70) — the worker room size. 0 when the server
        isn't configured yet (room-first rule: nothing worker-capacity-gated
        can proceed without this being a real, positive number)."""
        if not self.server_configured:
            return 0
        return int(self.SERVER_CORES * 2 * 0.70)


settings = Settings()
