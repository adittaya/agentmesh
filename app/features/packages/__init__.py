"""Universal Package Downloader.

Provides four MCP-style tools -- ``download_package``, ``install_package``,
``resolve_dependencies`` and ``get_package_status`` -- that work across APT,
RPM, APK, pip/uv, npm/pnpm and Cargo sandboxes, including fully offline
sandboxes reached only through the existing AgentMesh bridge.

The feature is additive: it registers as the ``package_downloader`` integration
and exposes ``/api/v1/packages``. No existing integration, tool name or router
is modified.
"""

from app.features.packages.errors import (
    PackageApprovalError,
    PackageBundleError,
    PackageDetectionError,
    PackageDownloadError,
    PackageError,
    PackageInstallError,
    PackageManagerMismatch,
    PackagePlanError,
)

__all__ = [
    "PackageApprovalError",
    "PackageBundleError",
    "PackageDetectionError",
    "PackageDownloadError",
    "PackageError",
    "PackageInstallError",
    "PackageManagerMismatch",
    "PackagePlanError",
]
