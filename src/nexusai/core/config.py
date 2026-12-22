from enum import StrEnum
from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEV_JWT_SECRET = "dev-only-insecure-jwt-secret-change-me-0123456789"


class Environment(StrEnum):
    DEV = "dev"
    TEST = "test"
    PROD = "prod"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    app_env: Environment = Environment.DEV
    log_level: str = "INFO"
    log_json: bool = True

    database_url: str = "postgresql+asyncpg://nexus:nexus@localhost:5432/nexusai"
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_pool_timeout_seconds: float = 30.0
    # Threads for synchronous provider calls (model, embedding, rerank) run off the event loop.
    # Python's default (CPU count + 4) would cap a 2-CPU container at 6 calls in flight.
    provider_call_threads: int = Field(default=64, ge=1, le=512)
    # P8-03: a bearer token Prometheus must send to /metrics (empty: no token, internal network
    # only), and how often the API reads the worker queue and ingestion gauges (0: never).
    metrics_token: str = ""
    worker_gauges_interval_seconds: float = Field(default=15.0, ge=0)
    # P8-05: Sentry error tracking, off unless a DSN is set. The release defaults to
    # nexusai@<version>; CI can pass the git SHA instead.
    sentry_dsn: str = ""
    sentry_release: str = ""
    db_pool_recycle_seconds: int = 1800
    # Server-side cap on one statement (P9-05), set per connection on Postgres. A runaway query
    # is cancelled instead of holding a pooled connection and its locks. 0 turns it off.
    db_statement_timeout_ms: int = Field(default=15_000, ge=0)
    db_echo: bool = False

    redis_url: str = "redis://localhost:6379/0"
    # Proxies in front of the API that append to X-Forwarded-For (P10-01): 0 when clients
    # connect directly (local, Compose); 1 behind Cloud Run's front end. Decides the address
    # the sign-in limit is counted per; see nexusai.api.client_address.
    trusted_proxy_hops: int = Field(default=0, ge=0, le=5)
    # Self-service sign-up (POST /auth/register). On a public deployment, turn it off once the
    # organizations exist: every organization shares the daily provider budget (P10-05).
    registration_enabled: bool = True
    # Connect and read timeout of the API's Redis clients (P9-07): rate limiter, revocation list,
    # caches. Redis answers in a millisecond; past this it counts as down and the degradation
    # matrix applies, instead of every request waiting on a hung connection.
    redis_timeout_seconds: float = Field(default=0.5, gt=0, le=10)
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str = ""

    jwt_secret_key: str = ""
    jwt_algorithm: str = "HS256"
    jwt_issuer: str = "nexusai"
    jwt_access_ttl_minutes: int = 15
    jwt_refresh_ttl_days: int = 14
    # Where revoked access-token ids (P5-03) and rate-limit windows (P5-04) live. "memory" is for
    # tests and single-process dev only: it is not shared between workers and is refused in prod.
    security_state_backend: Literal["redis", "memory"] = "redis"
    rate_limit_enabled: bool = True

    health_check_timeout_seconds: float = 2.0

    # Document ingestion (Phase 2)
    storage_root: str = "./storage"
    max_upload_bytes: int = 25 * 1024 * 1024
    # Every other request body (JSON, forms). The largest real one is a question or message of a
    # few KB; uploads are capped by max_upload_bytes instead.
    max_json_body_bytes: int = 64 * 1024
    ingestion_lease_seconds: int = 300
    ingestion_max_attempts: int = 5
    ingestion_retry_base_seconds: int = 30
    ingestion_retry_max_seconds: int = 900
    # Celery time limits (P9-04). One ingestion attempt may run this long (the lease is renewed
    # by a heartbeat meanwhile); the hard kill follows 60 s after the soft limit. A killed
    # attempt stops heartbeating, its lease expires and Postgres schedules the next attempt.
    ingestion_task_soft_time_limit_seconds: int = Field(default=900, ge=60)
    jina_api_key: str = ""
    jina_embed_model: str = "jina-embeddings-v3"
    jina_embed_dimensions: int = 1024
    jina_embed_batch_size: int = 64
    jina_base_url: str = "https://api.jina.ai"
    # Generation and reranking (Phase 3). Defaults are inert: nothing calls a provider until set.
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    # Evaluation judge (D6, AMD-027): the strongest flash model the free tier's daily quota allows.
    eval_judge_model: str = "gemini-3.5-flash-lite"
    llm_timeout_seconds: float = 20.0
    # Resilience (P9-01): tries per call (1 = no retry), and per-dependency circuit breakers that
    # open after this many consecutive transient failures and probe again after the reset time.
    dependency_retry_attempts: int = Field(default=2, ge=1, le=5)
    circuit_failure_threshold: int = Field(default=5, ge=1)
    circuit_reset_seconds: float = Field(default=30.0, gt=0)
    qdrant_timeout_seconds: int = Field(default=5, ge=1)
    # Caches (P9-03, ADR-0016) in Redis. Query embeddings depend only on the text, so they keep
    # long; retrieval results are also invalidated on every index write, the TTL is a backstop.
    cache_enabled: bool = True
    embedding_cache_ttl_seconds: int = Field(default=7 * 24 * 3600, ge=1)
    retrieval_cache_ttl_seconds: int = Field(default=300, ge=1)
    # Daily token caps per provider (UTC day), shared by the API and workers through Redis, so
    # free-tier credit cannot drain. Past the cap calls fail as "provider unavailable". 0 = no cap.
    gemini_daily_token_cap: int = Field(default=500_000, ge=0)
    jina_daily_token_cap: int = Field(default=500_000, ge=0)
    # Confirmed live (P3-06); the default pipeline is hybrid + rerank (ADR-0020).
    jina_rerank_model: str = "jina-reranker-v2-base-multilingual"
    rerank_candidates: int = 30
    rerank_top_k: int = 8
    # Multi-query retrieval (P3-03). Off by default: retrieval is unchanged until this is enabled.
    multi_query_enabled: bool = False
    multi_query_variants: int = 3
    # Context compression (P3-04). Off by default: the prompt holds whole chunks until this is on.
    context_compression_enabled: bool = False
    context_token_budget: int = 2000
    abstention_min_dense_score: float | None = None
    abstention_min_evidence_chunks: int = 1
    qdrant_collection: str = "nexusai_documents"
    # Hybrid (dense + sparse, IDF) collection. The answer path reads only this collection.
    qdrant_hybrid_collection: str = "nexusai_documents_v2"
    chunking_strategy: str = "structure"
    max_zip_entries: int = 2000
    max_zip_uncompressed_bytes: int = 200 * 1024 * 1024
    max_zip_ratio: int = 100
    # ERP submission (P6-05). The mock ERP (`make erp`) listens on :8100 with this dev key.
    erp_base_url: str = "http://localhost:8100"
    erp_api_key: str = "dev-erp-key"
    erp_timeout_seconds: float = 10.0
    # Attempts inside one submission before the request is parked as `failed` for manual resume.
    erp_max_attempts: int = 3
    erp_retry_base_seconds: float = 1.0
    approval_ttl_hours: int = 24
    # A submission untouched this long is taken to have lost its worker and is carried on by the
    # recovery sweep. Well above one attempt (timeout) plus its backoff.
    erp_stalled_after_minutes: int = 10

    @model_validator(mode="after")
    def _validate_secrets(self) -> "Settings":
        if self.app_env is Environment.PROD:
            if len(self.jwt_secret_key) < 32:
                raise ValueError("JWT_SECRET_KEY must be set (>= 32 chars) when APP_ENV=prod")
            if self.security_state_backend != "redis":
                raise ValueError("SECURITY_STATE_BACKEND must be redis when APP_ENV=prod")
        elif not self.jwt_secret_key:
            self.jwt_secret_key = _DEV_JWT_SECRET
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
