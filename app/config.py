"""Application configuration.

All runtime settings come from environment variables (or the project ``.env``
file).  Secrets are never printed by the application.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent
logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "Sandbox Commander"
    environment: str = "development"
    debug: bool = False

    # Used for session signing, CSRF protection and encryption of CodeSandbox keys.
    secret_key: str = "dev-insecure-change-this-secret-key"

    # Optional control-plane API token. When blank the API is unauthenticated.
    control_api_token: str = ""

    # Optional HTTP Basic auth for the dashboard.
    dashboard_username: str = ""
    dashboard_password: str = ""

    public_base_url: str = ""
    cookie_secure: bool = False
    trust_proxy_headers: bool = True
    # Comma-separated proxy addresses allowed to set X-Forwarded-* headers.
    trusted_proxy_hosts: str = "127.0.0.1,::1"

    database_url: str = f"sqlite+aiosqlite:///{BASE_DIR / 'data' / 'sandbox_commander.db'}"
    storage_dir: Path = BASE_DIR / "storage" / "drops"
    max_upload_bytes: int = 2 * 1024 * 1024 * 1024  # 2 GiB
    file_ttl_days: int = 7
    cleanup_enabled: bool = True
    cleanup_interval_seconds: int = 3600

    bridge_url: str = "http://127.0.0.1:8787"
    bridge_shared_secret: str = "dev-bridge-secret"
    bridge_timeout_seconds: float = 180.0

    @field_validator("public_base_url", "bridge_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if value and not value.startswith(("http://", "https://")):
            raise ValueError("URL settings must start with http:// or https://.")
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
    def _resolve_sqlite_path(cls, value: str) -> str:
        """Turn relative SQLite URLs into absolute paths.

        This keeps the database in the project directory regardless of the
        process working directory (systemd and Docker often differ).
        """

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
        if self.is_production:
            if self.secret_key.startswith("dev-") or len(self.secret_key) < 32:
                raise ValueError("Set a strong, unique SECRET_KEY before running in production.")
            if not self.control_api_token:
                raise ValueError("CONTROL_API_TOKEN is required in production.")
            if not self.dashboard_auth_enabled:
                raise ValueError(
                    "DASHBOARD_USERNAME and DASHBOARD_PASSWORD are required in production."
                )
            if self.bridge_shared_secret in {
                "dev-bridge-secret",
                "change-me-bridge-shared-secret",
            } or len(self.bridge_shared_secret) < 24:
                raise ValueError(
                    "Set a strong BRIDGE_SHARED_SECRET (32+ random characters) in production."
                )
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
        if self.secret_key.startswith("dev-") or len(self.secret_key) < 32:
            logger.warning(
                "SECRET_KEY is weak/default. Set a long random SECRET_KEY before production."
            )
        if not self.api_auth_enabled:
            logger.warning(
                "CONTROL_API_TOKEN is not set — the agent API is unauthenticated. "
                "Set it before exposing this service."
            )
        if not self.dashboard_auth_enabled:
            logger.warning(
                "DASHBOARD_USERNAME/PASSWORD are not set — the credential dashboard is public."
            )
        if self.bridge_shared_secret in {"dev-bridge-secret", "change-me-bridge-shared-secret"}:
            logger.warning(
                "BRIDGE_SHARED_SECRET is a default value. Generate a unique secret and use it "
                "for both FastAPI and the Node bridge."
            )
        if (self.public_base_url or "").startswith("https://") and not self.cookie_secure:
            logger.warning(
                "PUBLIC_BASE_URL is HTTPS but COOKIE_SECURE is false. Set COOKIE_SECURE=true."
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
