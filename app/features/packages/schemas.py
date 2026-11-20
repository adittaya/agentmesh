"""Request schemas for the universal package downloader MCP tools."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

PackageManager = Literal["apt", "rpm", "apk", "pip", "uv", "npm", "pnpm", "cargo"]

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._@/-]{0,159}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+:_~<>=*-]{0,127}$")
_ARCH_RE = re.compile(r"^[A-Za-z0-9_-]{1,30}$")
_OS_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,59}$")


class PackageSpec(BaseModel):
    """A single package request. Names are validated and shell-quoted before use."""

    name: str = Field(..., min_length=1, max_length=160)
    version: str | None = Field(default=None, max_length=128)
    arch: str | None = Field(default=None, max_length=30)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        name = value.strip()
        if (
            not _NAME_RE.fullmatch(name)
            or ".." in name
            or "//" in name
            or name.endswith("/")
        ):
            raise ValueError("Invalid package name.")
        return name

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        version = value.strip()
        if not version or not _VERSION_RE.fullmatch(version):
            raise ValueError("Invalid package version.")
        return version

    @field_validator("arch")
    @classmethod
    def _validate_arch(cls, value: str | None) -> str | None:
        if value is None:
            return None
        arch = value.strip().lower()
        if not _ARCH_RE.fullmatch(arch):
            raise ValueError("Invalid architecture.")
        return arch


class TargetOverride(BaseModel):
    """Explicit target metadata when no sandbox detection is possible."""

    os: str = Field(..., min_length=1, max_length=60)
    distro: str | None = Field(default=None, max_length=120)
    codename: str | None = Field(default=None, max_length=60)
    arch: str = Field(..., min_length=1, max_length=30)
    manager: PackageManager | None = None

    @field_validator("os")
    @classmethod
    def _validate_os(cls, value: str) -> str:
        os_id = value.strip().lower()
        if not _OS_RE.fullmatch(os_id):
            raise ValueError("Invalid operating system identifier.")
        return os_id

    @field_validator("arch")
    @classmethod
    def _validate_arch(cls, value: str) -> str:
        arch = value.strip().lower()
        if not _ARCH_RE.fullmatch(arch):
            raise ValueError("Invalid architecture.")
        return arch


class _TargetRequest(BaseModel):
    sandbox_id: str | None = Field(default=None, max_length=36)
    target: TargetOverride | None = None
    packages: list[PackageSpec] = Field(..., min_length=1, max_length=200)
    manager: PackageManager | None = None

    @model_validator(mode="after")
    def _require_target_source(self) -> "_TargetRequest":
        if not self.sandbox_id and self.target is None:
            raise ValueError("Provide 'sandbox_id' or an explicit 'target'.")
        if self.sandbox_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", self.sandbox_id):
            raise ValueError("Invalid sandbox_id.")
        return self


class ResolveDependenciesRequest(_TargetRequest):
    """Dry-run dependency resolution for the selected package manager."""


class DownloadPackageRequest(_TargetRequest):
    """Fetch packages and dependencies into a transferable offline bundle."""

    offline: bool = Field(
        default=True,
        description="True requires the configured MCP download service; False allows "
        "direct downloads from allow-listed public registries.",
    )
    include_dependencies: bool = True
    service_tool: str | None = Field(default=None, max_length=80)


class InstallPackageRequest(BaseModel):
    """Install a previously prepared offline bundle in a sandbox."""

    sandbox_id: str = Field(..., min_length=1, max_length=36)
    plan_id: str = Field(..., min_length=1, max_length=64)
    approval_token: str | None = Field(default=None, max_length=200)
    verify_checksums: bool = True
    cleanup_after_install: bool = True
    timeout_seconds: int = Field(default=600, ge=60, le=1800)

    @field_validator("sandbox_id", "plan_id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
            raise ValueError("Invalid identifier.")
        return value


class GetPackageStatusRequest(BaseModel):
    """Inspect installed package state and/or a tracked install plan."""

    sandbox_id: str = Field(..., min_length=1, max_length=36)
    package: str = Field(..., min_length=1, max_length=160)
    manager: PackageManager | None = None
    plan_id: str | None = Field(default=None, max_length=64)

    @field_validator("sandbox_id")
    @classmethod
    def _validate_sandbox(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", value):
            raise ValueError("Invalid sandbox_id.")
        return value

    @field_validator("package")
    @classmethod
    def _validate_package(cls, value: str) -> str:
        name = value.strip()
        if not _NAME_RE.fullmatch(name) or ".." in name:
            raise ValueError("Invalid package name.")
        return name

    @field_validator("plan_id")
    @classmethod
    def _validate_plan(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
            raise ValueError("Invalid plan_id.")
        return value
