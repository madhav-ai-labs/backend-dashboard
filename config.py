"""
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import List

from dotenv import load_dotenv
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_BACKEND_DIR = Path(__file__).resolve().parent
_ENV_PATH = _BACKEND_DIR / ".env"
if _ENV_PATH.exists():
    load_dotenv(_ENV_PATH)
else:
    load_dotenv()


def _csv(value: str | None, default: str = "") -> List[str]:
    raw = value if value is not None else default
    return [item.strip() for item in raw.split(",") if item.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=str(_ENV_PATH), env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Madhav-ai Backend"
    app_version: str = "5.0.0-production-workflow"
    environment: str = Field(default="local", alias="ENVIRONMENT")
    debug: bool = Field(default=True, alias="DEBUG")

    database_url: str | None = Field(default=None, alias="DATABASE_URL")
    db_host: str = Field(default="localhost", alias="DB_HOST")
    db_port: int = Field(default=5432, alias="DB_PORT")
    db_name: str = Field(default="madhav_ai", alias="DB_NAME")
    db_user: str = Field(default="postgres", alias="DB_USER")
    db_password: str = Field(default="postgres", alias="DB_PASSWORD")
    db_minconn: int = Field(default=1, alias="DB_MINCONN")
    db_maxconn: int = Field(default=10, alias="DB_MAXCONN")
    db_connect_timeout: int = Field(default=8, alias="DB_CONNECT_TIMEOUT")

    cors_origins_raw: str = Field(default="http://localhost:3000,http://localhost:5173,http://127.0.0.1:3000,http://127.0.0.1:5173", alias="CORS_ORIGINS")

    auth_disabled: bool = Field(default=True, alias="AUTH_DISABLED")
    dev_user_email: str = Field(default="dev@madhav-ai.local", alias="DEV_USER_EMAIL")
    dev_user_name: str = Field(default="Madhav Dev User", alias="DEV_USER_NAME")
    dev_org_name: str = Field(default="Madhav Local Dev Org", alias="DEV_ORG_NAME")
    dev_org_slug: str = Field(default="madhav-local-dev", alias="DEV_ORG_SLUG")

    # Session cookie. Lax is correct for local development: a site is scheme +
    # registrable domain, so localhost:3000 calling localhost:8000 is same-site.
    # A deployment that splits the app and the API across different registrable
    # domains needs SAMESITE=none together with SECURE=true.
    session_ttl_days: int = Field(default=30, alias="SESSION_TTL_DAYS")
    session_cookie_secure: bool = Field(default=False, alias="SESSION_COOKIE_SECURE")
    session_cookie_samesite: str = Field(default="lax", alias="SESSION_COOKIE_SAMESITE")
    allow_registration: bool = Field(default=True, alias="ALLOW_REGISTRATION")
    # A new account can do nothing until it returns the code mailed to its
    # address (auth/email_verification.py). Off, the code is still sent and the
    # status still reported, but nothing waits on it. Has no effect while
    # AUTH_DISABLED is true: there is no sign-in to hold at the door.
    email_verification_required: bool = Field(default=True, alias="EMAIL_VERIFICATION_REQUIRED")

    # Social sign-in (auth/oauth.py). Empty by default, and empty means OFF:
    # `/auth/oauth/{provider}/start` refuses `provider_not_configured` and the
    # sign-in screen keeps that provider's button disabled, because it asks
    # `GET /auth/oauth/providers` rather than assuming. Nothing is sent to
    # either provider until these are set. Both are recorded processors
    # (compliance/processors.json) — setting a credential here is turning on a
    # processor, and the review belongs there first.
    #
    # A REDIRECT flow is used, not a provider SDK: a full-page navigation out
    # and a server-side callback. That is why `next.config.ts`'s static CSP
    # needs no change — no third-party script, no iframe, no cross-origin
    # fetch. Do not swap in a button widget without revisiting the CSP.
    google_oauth_client_id: str = Field(default="", alias="GOOGLE_OAUTH_CLIENT_ID")
    google_oauth_client_secret: str = Field(default="", alias="GOOGLE_OAUTH_CLIENT_SECRET")
    # Apple's "client secret" is not a secret it gives you: it is a JWT this
    # code signs with the private key below (ES256, team id + key id in the
    # header) and it EXPIRES, so it is re-signed per exchange rather than
    # stored. The service id is the OAuth client id. Needs a paid developer
    # account; `cryptography` is not installed, so Apple stays unconfigured
    # until it is (auth/oauth.py reports that by name).
    apple_oauth_service_id: str = Field(default="", alias="APPLE_OAUTH_SERVICE_ID")
    apple_oauth_team_id: str = Field(default="", alias="APPLE_OAUTH_TEAM_ID")
    apple_oauth_key_id: str = Field(default="", alias="APPLE_OAUTH_KEY_ID")
    apple_oauth_private_key: str = Field(default="", alias="APPLE_OAUTH_PRIVATE_KEY")
    # Where the provider sends the browser back. Must match the redirect URI
    # registered with the provider exactly, including scheme, host and port.
    oauth_redirect_base: str = Field(default="http://localhost:8000", alias="OAUTH_REDIRECT_BASE")

    # Authorization. Comma-separated emails of the Madhav.ai team (platform
    # staff: global corpus review, platform settings). Bootstrapped at startup.
    platform_staff_emails: str = Field(default="", alias="PLATFORM_STAFF_EMAILS")
    # Where invitation and external-share links point (the web app).
    app_base_url: str = Field(default="http://localhost:3000", alias="APP_BASE_URL")
    invitation_ttl_days: int = Field(default=7, alias="INVITATION_TTL_DAYS")

    # -- Billing (Razorpay) --------------------------------------------------
    # Off by default: with this false the local fake provider is used, which
    # models order creation, payment, signatures, subscription lifecycle and
    # webhook delivery (including duplicates and out-of-order events) so the
    # whole flow is testable with no account and no network.
    razorpay_enabled: bool = Field(default=False, alias="RAZORPAY_ENABLED")
    # Which Razorpay environment. Part of every provider key in the database,
    # so test and live records can never be mistaken for each other.
    razorpay_mode: str = Field(default="test", alias="RAZORPAY_MODE")
    razorpay_key_id: str | None = Field(default=None, alias="RAZORPAY_KEY_ID")
    # Server-side only. Never returned by an endpoint, never logged.
    razorpay_key_secret: str | None = Field(default=None, alias="RAZORPAY_KEY_SECRET")
    razorpay_webhook_secret: str | None = Field(default=None, alias="RAZORPAY_WEBHOOK_SECRET")
    razorpay_api_base: str = Field(default="https://api.razorpay.com/v1", alias="RAZORPAY_API_BASE")
    razorpay_timeout_s: float = Field(default=15.0, alias="RAZORPAY_TIMEOUT_S")
    # How long a past-due subscription keeps working before the context becomes
    # read-only. A platform setting overrides this per plan or per organization.
    billing_grace_days: int = Field(default=7, alias="BILLING_GRACE_DAYS")
    # Outbound email. Unset host = messages stay queued in `outbound_messages`.
    smtp_host: str | None = Field(default=None, alias="SMTP_HOST")
    smtp_port: int = Field(default=587, alias="SMTP_PORT")
    smtp_username: str | None = Field(default=None, alias="SMTP_USERNAME")
    smtp_password: str | None = Field(default=None, alias="SMTP_PASSWORD")
    smtp_from: str = Field(default="Madhav.ai <no-reply@madhav.ai>", alias="SMTP_FROM")
    smtp_starttls: bool = Field(default=True, alias="SMTP_STARTTLS")

    # Outbound webhooks. Every endpoint's signing secret is DERIVED from this
    # key (webhooks/secrets.py), never stored — so there is no secret at rest
    # in the database, and no `cryptography` dependency to carry.
    # ⚠️ Rotating this key rotates every tenant's webhook secret at once, and
    # silently: deliveries keep going out and every receiver starts rejecting
    # them. Unset = the feature reports itself unavailable rather than signing
    # with a fallback. Must be at least 32 characters.
    webhook_signing_key: str | None = Field(default=None, alias="WEBHOOK_SIGNING_KEY")
    # How long the server waits on a tenant's receiver before giving up.
    webhook_timeout_s: float = Field(default=10.0, alias="WEBHOOK_TIMEOUT_S")

    memory_backend_url: str | None = Field(default=None, alias="MEMORY_BACKEND_URL")
    memory_bridge_enabled: bool = Field(default=False, alias="MEMORY_BRIDGE_ENABLED")

    # --- LLM: primary provider (unchanged defaults) ---
    enable_llm: bool = Field(default=True, alias="ENABLE_LLM")
    llm_provider: str = Field(default="ollama", alias="LLM_PROVIDER")
    ollama_url: str = Field(default="http://localhost:11434", alias="OLLAMA_URL")
    ollama_model: str = Field(default="llama3.1:8b", alias="OLLAMA_MODEL")
    llm_timeout_seconds: int = Field(default=180, alias="LLM_TIMEOUT_SECONDS")

    # --- LLM: NEW generation tuning (previously unset -> Ollama defaults) ---
    llm_connect_timeout_seconds: int = Field(default=10, alias="LLM_CONNECT_TIMEOUT_SECONDS")
    llm_temperature: float = Field(default=0.2, alias="LLM_TEMPERATURE")
    llm_top_p: float = Field(default=0.9, alias="LLM_TOP_P")
    llm_repeat_penalty: float = Field(default=1.1, alias="LLM_REPEAT_PENALTY")
    #: How much the local model may read and write in one request, in tokens.
    #: ⚠️ Until 24 Dec 2026 this did not exist, so Ollama used its own default of
    #: 4,096 and silently CUT every longer request -- a bail application went in
    #: at 8,815 tokens, was read as 2,050, and came back addressed to
    #: "PETITIONER: [NAME]". Measured on the test machine (RTX 4060, 8 GB),
    #: 8,192 is the largest window that keeps `qwen3:8b` entirely in VRAM
    #: (6.19 GB, 38.2 tok/s); 12,288 spills to system memory and costs a fifth
    #: of the speed, 32,768 costs three fifths. The model itself accepts 40,960,
    #: so raise this on a larger card. ⚠️ It covers the prompt AND the
    #: generation: with `llm_num_predict_drafting` at 2,200 a prompt may use
    #: under 6,000 of it. `llm/budget.py` does that arithmetic.
    llm_num_ctx: int = Field(default=8192, alias="LLM_NUM_CTX")
    llm_num_predict_default: int = Field(default=900, alias="LLM_NUM_PREDICT_DEFAULT")
    llm_num_predict_case_analysis: int = Field(default=320, alias="LLM_NUM_PREDICT_CASE_ANALYSIS")
    llm_num_predict_drafting: int = Field(default=2200, alias="LLM_NUM_PREDICT_DRAFTING")
    llm_num_predict_brief: int = Field(default=1400, alias="LLM_NUM_PREDICT_BRIEF")

    # --- LLM: NEW optional fallback provider (OpenAI-compatible: Groq/Together/etc) ---
    # Leave llm_fallback_provider unset/empty to keep failover disabled (current behavior).
    llm_fallback_provider: str | None = Field(default=None, alias="LLM_FALLBACK_PROVIDER")
    llm_fallback_url: str | None = Field(default=None, alias="LLM_FALLBACK_URL")
    llm_fallback_api_key: str | None = Field(default=None, alias="LLM_FALLBACK_API_KEY")
    llm_fallback_model: str | None = Field(default=None, alias="LLM_FALLBACK_MODEL")
    llm_fallback_timeout_seconds: int = Field(default=45, alias="LLM_FALLBACK_TIMEOUT_SECONDS")

    enable_embeddings: bool = Field(default=False, alias="ENABLE_EMBEDDINGS")
    embedding_model: str = Field(default="sentence-transformers/all-MiniLM-L6-v2", alias="EMBEDDING_MODEL")
    embedding_dimension: int = Field(default=384, alias="EMBEDDING_DIMENSION")

    storage_dir: str = Field(default="./storage", alias="STORAGE_DIR")
    max_upload_mb: int = Field(default=50, alias="MAX_UPLOAD_MB")
    enable_ocr: bool = Field(default=False, alias="ENABLE_OCR")
    # --- Reading an uploaded file (documents/sandbox.py) ---
    # A document is parsed in a child process that is killed at the timeout, so
    # one hostile file cannot hold a worker. Past the character ceiling the
    # text is cut and the document is marked as truncated, never refused.
    max_upload_pages: int = Field(default=3000, alias="MAX_UPLOAD_PAGES")
    max_extract_chars: int = Field(default=5_000_000, alias="MAX_EXTRACT_CHARS")
    extract_timeout_seconds: float = Field(default=120.0, alias="EXTRACT_TIMEOUT_SECONDS")
    # What a zip-based document (DOCX) may expand to before it is refused unread.
    max_archive_uncompressed_mb: int = Field(default=200, alias="MAX_ARCHIVE_UNCOMPRESSED_MB")

    # --- Request hardening (security/middleware.py) ---
    # Sign-in, registration, the external viewer and invitation links are
    # reachable without a session, so they are limited per client address.
    # Zero switches the limit off (the check suites do, for their own sign-ins).
    anonymous_rate_per_minute: int = Field(default=30, alias="ANONYMOUS_RATE_PER_MINUTE")
    # How many reverse proxies this API sits behind. `X-Forwarded-For` is only
    # read when this is above zero, because otherwise the caller writes it.
    trusted_proxy_hops: int = Field(default=0, alias="TRUSTED_PROXY_HOPS")
    # Madhav.ai staff must have two-factor enabled before a platform capability
    # answers. Only weighed when authentication is on.
    platform_require_2fa: bool = Field(default=True, alias="PLATFORM_REQUIRE_2FA")
    # Who a person writes to about their data. Shown in the app when set.
    privacy_contact_email: str | None = Field(default=None, alias="PRIVACY_CONTACT_EMAIL")

    # --- Maintenance (orchestration/maintenance.py) ---
    # How often the retention, export and job-record sweeps run. Zero disables
    # them, which leaves expired exports on disk and due deletions unpurged.
    maintenance_interval_seconds: float = Field(default=900.0, alias="MAINTENANCE_INTERVAL_SECONDS")

    default_limit: int = Field(default=20, alias="DEFAULT_LIMIT")
    max_limit: int = Field(default=100, alias="MAX_LIMIT")
    max_paragraphs_per_case: int = Field(default=250, alias="MAX_PARAGRAPHS_PER_CASE")

    job_runner_mode: str = Field(default="local", alias="JOB_RUNNER_MODE")  # local | external

    # --- Model scheduler (llm/scheduler.py) ---
    # How many generations may run at once. Local Ollama effectively serves one,
    # so anything above 1 only makes sense once the model runs somewhere that can.
    model_concurrency: int = Field(default=1, alias="MODEL_CONCURRENCY")
    # Background model work will not start until no user generation has run for
    # this long, so it cannot slip between a lawyer's generate and their refine.
    model_idle_cooldown_seconds: float = Field(default=5.0, alias="MODEL_IDLE_COOLDOWN_SECONDS")

    # --- Research Mode Phase 2: self-healing (healing/) ---
    # Retired: healing checks run on the orchestration AI pool now, so
    # ORCHESTRATION_WORKERS_ENABLED is the switch. Kept so an existing .env still loads.
    healing_worker_enabled: bool = Field(default=True, alias="HEALING_WORKER_ENABLED")
    # ⚠️ Off until thresholds are calibrated against reviewed corrections. Even
    # when on, policy.py only ever auto-applies formatting-class changes to
    # fields that are not identity, party, court, date or citation fields.
    healing_auto_apply: bool = Field(default=False, alias="HEALING_AUTO_APPLY")
    healing_auto_apply_formatting_threshold: float = Field(
        default=0.98, alias="HEALING_AUTO_APPLY_FORMATTING_THRESHOLD"
    )
    healing_max_attempts: int = Field(default=3, alias="HEALING_MAX_ATTEMPTS")
    # Retired with the dedicated worker: leases and polling are orchestration's
    # (60 s leases renewed by the watchdog). Kept so an existing .env still loads.
    healing_lease_seconds: int = Field(default=600, alias="HEALING_LEASE_SECONDS")
    healing_poll_seconds: float = Field(default=3.0, alias="HEALING_POLL_SECONDS")

    # --- Request orchestration v3 (orchestration/) ---
    # Off restores direct handler execution for every migrated endpoint — the
    # rollback switch, kept for one release.
    orchestration_enforced: bool = Field(default=True, alias="ORCHESTRATION_ENFORCED")
    # The FAST / AI / HEAVY pools, outbox relay and watchdog. Off leaves detached
    # jobs queued (durably) until they are turned back on.
    orchestration_workers_enabled: bool = Field(default=True, alias="ORCHESTRATION_WORKERS_ENABLED")
    queue_backend: str = Field(default="postgres", alias="QUEUE_BACKEND")
    fast_workers: int = Field(default=2, alias="FAST_WORKERS")
    ai_workers: int = Field(default=2, alias="AI_WORKERS")
    heavy_workers: int = Field(default=2, alias="HEAVY_WORKERS")
    # Autoscaling ceilings per pool. The AI pool can never usefully exceed the
    # model gate's capacity; extra AI threads would only wait on it.
    max_workers: int = Field(default=4, alias="MAX_WORKERS")
    heavy_db_slots: int = Field(default=2, alias="HEAVY_DB_SLOTS")
    heavy_statement_timeout_seconds: int = Field(default=240, alias="HEAVY_STATEMENT_TIMEOUT_SECONDS")
    gpu_vram_gb: float = Field(default=8.0, alias="GPU_VRAM_GB")
    # Ordered local models: primary first. Empty means OLLAMA_MODEL alone. A
    # second model is optional — the ladder works with one.
    llm_local_models: str = Field(default="", alias="LLM_LOCAL_MODELS")
    local_model_vram_gb: str = Field(default="", alias="LOCAL_MODEL_VRAM_GB")          # JSON {"model": gb}
    model_cost_per_1k: str = Field(default="", alias="MODEL_COST_PER_1K")              # JSON {"model": [in, out]}
    # ⚠️ The platform-wide switch for external models. Even when on, nothing is
    # sent without an organisation's explicit authorization (llm/governance.py).
    external_llm_enabled: bool = Field(default=False, alias="EXTERNAL_LLM_ENABLED")
    # Web research for a matter (casespace/research/web/). Empty means off: no
    # provider ships with this code, so naming one here does nothing until its
    # adapter is registered. Only a sanitised, generic legal query is ever sent.
    web_research_provider: str = Field(default="", alias="WEB_RESEARCH_PROVIDER")
    web_research_api_key: str = Field(default="", alias="WEB_RESEARCH_API_KEY")
    web_research_url: str = Field(default="", alias="WEB_RESEARCH_URL")
    orchestration_plan_weights: str = Field(default="", alias="ORCHESTRATION_PLAN_WEIGHTS")          # JSON
    orchestration_reserved_capacity: str = Field(default="", alias="ORCHESTRATION_RESERVED_CAPACITY")  # JSON
    orchestration_urgent_plans: str = Field(default="", alias="ORCHESTRATION_URGENT_PLANS")          # JSON list
    orchestration_abuse_threshold: int = Field(default=600, alias="ORCHESTRATION_ABUSE_THRESHOLD")
    orchestration_queue_soft_limit: int = Field(default=2000, alias="ORCHESTRATION_QUEUE_SOFT_LIMIT")
    orchestration_queue_hard_limit: int = Field(default=100000, alias="ORCHESTRATION_QUEUE_HARD_LIMIT")
    # Cheap interactive reads: a generous per-user token bucket, nothing more.
    interactive_rate_per_minute: int = Field(default=1200, alias="INTERACTIVE_RATE_PER_MINUTE")
    health_probe_seconds: float = Field(default=30.0, alias="HEALTH_PROBE_SECONDS")
    cost_velocity_max: float = Field(default=25.0, alias="COST_VELOCITY_MAX")

    @property
    def cors_origins(self) -> List[str]:
        if self.cors_origins_raw.strip() == "*":
            return ["*"]
        return _csv(self.cors_origins_raw)

    @property
    def cors_allow_credentials(self) -> bool:
        # Browsers reject allow_credentials=True with a wildcard origin.
        # Keep local testing simple while avoiding an invalid CORS config.
        return "*" not in self.cors_origins

    @property
    def storage_path(self) -> Path:
        p = Path(self.storage_dir)
        if not p.is_absolute():
            p = _BACKEND_DIR / p
        p.mkdir(parents=True, exist_ok=True)
        return p

    def db_kwargs(self) -> dict:
        kwargs = {
            "host": self.db_host,
            "port": self.db_port,
            "dbname": self.db_name,
            "user": self.db_user,
            "password": self.db_password,
            "connect_timeout": self.db_connect_timeout,
        }
        return kwargs


@lru_cache
def get_settings() -> Settings:
    return Settings()
