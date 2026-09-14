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
    # The worker thread that drains `model_jobs`. Off stops ALL background model
    # use; on-demand jobs still queue and wait for it.
    healing_worker_enabled: bool = Field(default=True, alias="HEALING_WORKER_ENABLED")
    # ⚠️ Off until thresholds are calibrated against reviewed corrections. Even
    # when on, policy.py only ever auto-applies formatting-class changes to
    # fields that are not identity, party, court, date or citation fields.
    healing_auto_apply: bool = Field(default=False, alias="HEALING_AUTO_APPLY")
    healing_auto_apply_formatting_threshold: float = Field(
        default=0.98, alias="HEALING_AUTO_APPLY_FORMATTING_THRESHOLD"
    )
    healing_max_attempts: int = Field(default=3, alias="HEALING_MAX_ATTEMPTS")
    # A running job's lease. A worker that dies stops renewing it and the job
    # becomes claimable again after this long.
    healing_lease_seconds: int = Field(default=600, alias="HEALING_LEASE_SECONDS")
    healing_poll_seconds: float = Field(default=3.0, alias="HEALING_POLL_SECONDS")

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
