"""Stable, API-safe errors for the package downloader feature."""

from __future__ import annotations

from typing import Any

from app.exceptions import AppError


class PackageError(AppError):
    """Base error for package operations."""

    status_code = 400
    code = "package_error"

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code, code=code, details=details)


class PackageDetectionError(PackageError):
    code = "package_detection_failed"
    status_code = 422


class PackageManagerMismatch(PackageError):
    code = "incompatible_package_manager"
    status_code = 422


class PackageDownloadError(PackageError):
    code = "package_download_failed"
    status_code = 502


class PackageBundleError(PackageError):
    code = "package_bundle_error"
    status_code = 500


class PackageApprovalError(PackageError):
    code = "package_approval_required"
    status_code = 403


class PackagePlanError(PackageError):
    code = "package_plan_invalid"
    status_code = 404


class PackageInstallError(PackageError):
    code = "package_install_failed"
    status_code = 502
