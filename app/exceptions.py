"""Application exceptions with a stable JSON error envelope."""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    """Base class for errors that are safe to return to an API caller."""

    status_code = 500
    code = "internal_error"

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if status_code is not None:
            self.status_code = status_code
        if code is not None:
            self.code = code
        self.details = details or {}


class BridgeUnavailable(AppError):
    status_code = 503
    code = "bridge_unavailable"


class BridgeOperationError(AppError):
    status_code = 502
    code = "bridge_error"


class BridgeRetiredError(AppError):
    """Raised by the retired CodeSandbox bridge stub (Colab replaced it)."""

    status_code = 410
    code = "codesandbox_retired"


class SandboxSuspended(AppError):
    status_code = 409
    code = "sandbox_suspended"


class SandboxNotFound(AppError):
    status_code = 404
    code = "sandbox_not_found"


class CredentialDecryptionError(AppError):
    status_code = 409
    code = "credential_error"


class UploadTooLarge(AppError):
    status_code = 413
    code = "upload_too_large"
