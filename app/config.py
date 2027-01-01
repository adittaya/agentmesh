"""Application configuration.

All runtime settings come from environment variables (loaded via python-dotenv
or os.getenv()).  Secrets are never printed by the application.
"""

from __future__ import annotations

import logging
import os
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent
logger = logging.getLogger(__name__)

# Placeholder values shipped in .env.example / documentation. They must never
# be accepted when ENVIRONMENT=production.
PLACEHOLDER_MARKERS = ("change-me", "changeme", "dev-insecure", "example-secret")


def _is_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    return any(marker in lowered for marker in PLACEHOLDER_MARKERS)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "AgentMesh"
    environment: str = "development"
    debug: bool = False

    # Used for session signing, CSRF protection and encryption of CodeSandbox keys.
    secret_key: str = ""

    # Optional control-plane API token. When blank the API is unauthenticated.
    control_api_token: str = ""

    # Cloudflare R2 Configuration for file storage (replaces Supabase Storage)
    # Set these to enable Cloudflare R2 integration:
    # - R2_BUCKET: Your R2 bucket name
    # - R2_ENDPOINT: Your R2 endpoint (e.g., abc123.r2.cloudflarestorage.com)
    # - R2_PUBLIC_URL: Public URL for file access (optional)
    r2_bucket: str = ""
    r2_endpoint: str = ""
    r2_public_url: str = ""

    # Generic S3-compatible object storage (recommended for Tigris/direct uploads).
    # When configured, this is preferred for presigned direct uploads/downloads.
    s3_endpoint_url: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_bucket: str = ""
    s3_region: str = "auto"
    s3_public_url: str = ""
    s3_force_path_style: bool = True

    # Optional HTTP Basic auth for the dashboard.
    dashboard_username: str = ""
    dashboard_password: str = ""

    public_base_url: str = ""
    # BIC-free origin shown to API clients. Cloudflare Pages' *.pages.dev zone
    # always applies Browser Integrity Check (HTTP 403 / error 1010 for
    # Python-urllib or absent User-Agent), which cannot be disabled. The direct
    # Render origin is used for client base URLs while the web UI and OAuth
    # callbacks stay on public_base_url.
    api_public_base_url: str = ""
    cookie_secure: bool = False
    trust_proxy_headers: bool = True
    # Comma-separated proxy addresses allowed to set X-Forwarded-* headers.
    # Render does not publish a static load-balancer IP range. On Render behind
    # Cloudflare the uvicorn peer is Render's LB IP (not 127.0.0.1), so
    # X-Forwarded-Proto / X-Forwarded-Host would be ignored and generated URLs
    # can end up http/https mismatched. Set TRUSTED_PROXY_HOSTS="*" (trust the
    # Render LB peer) or the Render LB peer IP in production. The middleware
    # honours the "*" wildcard (see TrustedProxyHeadersMiddleware).
    trusted_proxy_hosts: str = "127.0.0.1,::1"

    database_url: str = ""
    storage_dir: Path = BASE_DIR / "storage" / "drops"
    max_upload_bytes: int = 2 * 1024 * 1024 * 1024  # 2 GiB
    file_ttl_days: int = 7
    cleanup_enabled: bool = True
    cleanup_interval_seconds: int = 3600

    # Optional Supabase Storage for uploaded artifacts. When both the URL and
    # the service-role key are set, uploads go to this private bucket instead of
    # the local filesystem (which is ephemeral on Render).
    supabase_url: str = ""
    supabase_service_role_key: str = ""
    supabase_storage_bucket: str = "agent-files"

    # Optional bootstrap profile for ephemeral free hosts. When both values are
    # set and the database has no profiles, one is created at startup.
    seed_csb_sandbox_id: str = ""
    seed_csb_api_key: str = ""
    seed_profile_name: str = "default"

    # ── Google OAuth (deployment-wide Web client) ─────────────────────────
    # One Google OAuth client shared by all projects. Set these on both Render
    # services to the same values. No per-project client IDs or secrets needed.
    google_client_id: str = ""
    google_client_secret: str = ""

    # ── AI generation timeout policies (seconds) ──────────────────────────
    # Long-running reasoning models (e.g. Gemini thinking models) may spend
    # minutes producing no visible text. These timeouts are deliberately long
    # so AgentMesh never treats "still thinking" as failure.
    ai_connect_timeout_seconds: float = 30.0
    ai_headers_timeout_seconds: float = 30.0
    ai_first_event_timeout_seconds: float = 120.0
    ai_stream_inactivity_timeout_seconds: float = 300.0
    ai_total_generation_timeout_seconds: float = 900.0
    ai_tool_execution_timeout_seconds: float = 300.0
    ai_continuation_timeout_seconds: float = 300.0

    @field_validator(
        "ai_connect_timeout_seconds",
        "ai_headers_timeout_seconds",
        "ai_first_event_timeout_seconds",
        "ai_stream_inactivity_timeout_seconds",
        "ai_total_generation_timeout_seconds",
        "ai_tool_execution_timeout_seconds",
        "ai_continuation_timeout_seconds",
    )
    @classmethod
    def _validate_ai_timeout(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("AI timeout settings must be positive seconds.")
        return value

    @field_validator("public_base_url", "api_public_base_url", "supabase_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if value and not value.startswith(("http://", "https://")):
            raise ValueError("URL settings must start with http:// or https://.")
        return value

    @field_validator("supabase_storage_bucket")
    @classmethod
    def _validate_bucket_name(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,62}", value):
            raise ValueError(
                "SUPABASE_STORAGE_BUCKET must be 2-63 lowercase letters, digits, "
                "hyphens or underscores."
            )
        return value

    @field_validator("storage_dir", mode="before")
    @classmethod
    def _resolve_storage_dir(cls, value: str | Path) -> Path:
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = BASE_DIR / path
        return path.resolve()

    @field_validator("database_url")
    @classmethod
    def _resolve_database_url(cls, value: str) -> str:
        """Normalise SQLite paths and hosted Postgres URLs.

        Render/Neon hand out ``postgresql://...?sslmode=require``. SQLAlchemy's
        asyncpg dialect needs ``postgresql+asyncpg://...?ssl=require``.
        """

        value = (value or "").strip()
        if not value:
            return f"sqlite+aiosqlite:///{BASE_DIR / 'data' / 'sandbox_commander.db'}"
        if value.startswith(("postgres://", "postgresql://", "postgresql+asyncpg://")):
            if value.startswith("postgres://"):
                value = "postgresql://" + value[len("postgres://") :]
            if value.startswith("postgresql://"):
                value = "postgresql+asyncpg://" + value[len("postgresql://") :]
            parts = urlsplit(value)
            query = dict(parse_qsl(parts.query))
            sslmode = query.pop("sslmode", None)
            query.pop("channel_binding", None)
            if sslmode and "ssl" not in query:
                query["ssl"] = (
                    "require"
                    if sslmode in {"require", "verify-ca", "verify-full"}
                    else sslmode
                )
            value = urlunsplit(
                (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
            )
            return value

        prefixes = ("sqlite+aiosqlite:///", "sqlite:///")
        for prefix in prefixes:
            if value.startswith(prefix):
                raw_path = value[len(prefix) :]
                if raw_path == ":memory:" or raw_path.startswith("file:"):
                    return value
                path = Path(raw_path).expanduser()
                if not path.is_absolute():
                    path = (BASE_DIR / path).resolve()
                return f"{prefix}{path}"
        return value

    @model_validator(mode="after")
    def _validate_security_settings(self) -> "Settings":
        if bool(self.dashboard_username) != bool(self.dashboard_password):
            raise ValueError(
                "DASHBOARD_USERNAME and DASHBOARD_PASSWORD must either both be set or both be blank."
            )
        if self.file_ttl_days < 1:
            raise ValueError("FILE_TTL_DAYS must be at least 1.")
        if self.max_upload_bytes < 1:
            raise ValueError("MAX_UPLOAD_BYTES must be greater than zero.")
        if self.cleanup_interval_seconds < 60:
            raise ValueError("CLEANUP_INTERVAL_SECONDS must be at least 60 seconds.")
        if bool(self.supabase_url) != bool(self.supabase_service_role_key):
            raise ValueError(
                "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must either both be set "
                "or both be blank."
            )
        if self.is_production:
            if (
                len(self.secret_key) < 32
                or self.secret_key.startswith("dev-")
                or _is_placeholder(self.secret_key)
            ):
                raise ValueError("Set a strong, unique SECRET_KEY before running in production.")
            if not self.control_api_token:
                raise ValueError("CONTROL_API_TOKEN is required in production.")
            # Dashboard credentials are optional: the website owner account is
            # created from /signup and provider credentials are stored in the
            # database. Basic credentials remain supported as a fallback.
        return self

    @property
    def is_production(self) -> bool:
        return self.environment.lower() in {"production", "prod"}

    @property
    def dashboard_auth_enabled(self) -> bool:
        return bool(self.dashboard_username and self.dashboard_password)

    @property
    def api_auth_enabled(self) -> bool:
        return bool(self.control_api_token)

    @property
    def supabase_storage_enabled(self) -> bool:
        return bool(self.supabase_url and self.supabase_service_role_key)

    @property
    def trusted_proxies(self) -> list[str]:
        return [item.strip() for item in self.trusted_proxy_hosts.split(",") if item.strip()]

    def ensure_directories(self) -> None:
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        (self.storage_dir.parent / ".tmp").mkdir(parents=True, exist_ok=True)
        db_path = self.database_url
        if db_path.startswith("sqlite") and ":memory:" not in db_path:
            raw = db_path.split("///", 1)[-1]
            Path(raw).parent.mkdir(parents=True, exist_ok=True)

    def log_security_warnings(self) -> None:
        # Use os.getenv() never to print secret values; only check patterns.
        sk = os.getenv("SECRET_KEY", "")
        if (
            sk.startswith("dev-")
            or len(sk) < 32
            or _is_placeholder(sk)
        ):
            logger.warning(
                "SECRET_KEY is weak/default. Set a long random SECRET_KEY before production."
            )
        cat = os.getenv("CONTROL_API_TOKEN", "")
        if not cat:
            logger.warning(
                "CONTROL_API_TOKEN is not set — the agent API is unauthenticated. "
                "Set it before exposing this service."
            )
        dw = os.getenv("DASHBOARD_USERNAME", "")
        dw2 = os.getenv("DASHBOARD_PASSWORD", "")
        if bool(dw) != bool(dw2):
            logger.warning(
                "DASHBOARD_USERNAME/PASSWORD are not set — use /signup to create the owner account; "
                "the legacy Basic dashboard fallback is disabled."
            )
        pb = os.getenv("PUBLIC_BASE_URL", "")
        if (pb or "").startswith("https://") and not os.getenv("COOKIE_SECURE"):
            logger.warning(
                "PUBLIC_BASE_URL is HTTPS but COOKIE_SECURE is false. Set COOKIE_SECURE=true."
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
