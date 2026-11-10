"""Pydantic request and response schemas for the agent API."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

CommandMode = Literal["shell", "python"]
FileEncoding = Literal["text", "base64"]
ParallelAction = Literal["run", "fs_write", "fs_read", "specs"]

MACHINE_TIERS = {
    "pico": "Pico",
    "nano": "Nano",
    "micro": "Micro",
    "small": "Small",
    "medium": "Medium",
    "large": "Large",
    "xlarge": "XLarge",
}


class SandboxCreateRequest(BaseModel):
    """Create a sandbox profile without the dashboard."""

    name: str = Field(..., min_length=1, max_length=120)
    csb_sandbox_id: str | None = Field(
        default=None, max_length=160, pattern=r"^[A-Za-z0-9._-]+$"
    )
    csb_api_key: str = Field(..., min_length=1, max_length=2000)
    vm_tier: str | None = Field(
        default=None,
        max_length=20,
        description="Machine size: pico, nano, micro, small, medium, large or xlarge. Default: micro.",
    )

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        cleaned = " ".join(value.split()).strip()
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned

    @field_validator("vm_tier")
    @classmethod
    def _normalise_vm_tier(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        tier = MACHINE_TIERS.get(value.strip().lower())
        if tier is None:
            raise ValueError(
                "vm_tier must be one of: pico, nano, micro, small, medium, large, xlarge"
            )
        return tier


class RunCommandRequest(BaseModel):
    """Execute a shell or Python snippet inside a sandbox."""

    command: str = Field(..., min_length=1, max_length=200_000)
    mode: CommandMode = "shell"
    cwd: str | None = Field(default=None, max_length=4096)
    env: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: int = Field(default=120, ge=1, le=1800)
    spec_tier: Optional[str] = Field(
        None, description="Spec tier: small | medium | large | xlarge. "
        "Omitted → auto-select highest available (minimum medium)."
    )
    @field_validator("env")
    @classmethod
    def _validate_env(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 100:
            raise ValueError("A maximum of 100 environment variables is allowed.")
        for key, item in value.items():
            if not key or "=" in key or "\x00" in key or "\x00" in item:
                raise ValueError("Invalid environment variable name or value.")
            if len(key) > 200 or len(item) > 20_000:
                raise ValueError("Environment variable name or value is too long.")
        return value


class FsWriteRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=4096)
    content: str = Field(default="", max_length=25_000_000)
    encoding: FileEncoding = "text"
    create_dirs: bool = True
    overwrite: bool = True

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("NUL bytes are not allowed in paths.")
        return value


class FsReadRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=4096)
    encoding: FileEncoding = "text"
    max_bytes: int = Field(default=2_000_000, ge=1, le=5_000_000)

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("NUL bytes are not allowed in paths.")
        return value


class ParallelTask(BaseModel):
    """One independently executable task for the parallel orchestrator."""

    name: str | None = Field(default=None, max_length=160)
    sandbox_id: str | None = Field(
        default=None,
        description="Optional profile ID. Omit to let the scheduler choose a sandbox.",
    )
    action: ParallelAction = "run"
    command: str | None = Field(default=None, max_length=200_000)
    mode: CommandMode = "shell"
    cwd: str | None = Field(default=None, max_length=4096)
    env: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: int = Field(default=120, ge=1, le=1800)
    spec_tier: Optional[str] = Field(
        None, description="Spec tier: small | medium | large | xlarge. "
        "Omitted → auto-select highest available (minimum medium)."
    )
    path: str | None = Field(default=None, max_length=4096)
    content: str | None = Field(default=None, max_length=25_000_000)
    encoding: FileEncoding = "text"
    create_dirs: bool = True

    @model_validator(mode="after")
    def _validate_action_fields(self) -> "ParallelTask":
        if self.action == "run" and not self.command:
            raise ValueError("'command' is required when action is 'run'.")
        if self.action in {"fs_write", "fs_read"} and not self.path:
            raise ValueError("'path' is required for filesystem actions.")
        if self.action == "fs_write" and self.content is None:
            raise ValueError("'content' is required when action is 'fs_write'.")
        return self


class ParallelRequest(BaseModel):
    tasks: list[ParallelTask] = Field(..., min_length=1, max_length=100)
    sandbox_ids: list[str] | None = Field(
        default=None,
        max_length=50,
        description="Profile IDs to schedule on. Defaults to every active sandbox.",
    )
    strategy: Literal["round_robin", "least_loaded"] = "round_robin"
    max_concurrency: int = Field(default=8, ge=1, le=20)


class SandboxPublic(BaseModel):
    id: str
    name: str
    sandbox_id: str
    status: str
    last_error: str | None = None
    last_seen_at: str | None = None
    created_at: str
    active_tasks: int = 0


class SandboxListResponse(BaseModel):
    sandboxes: list[SandboxPublic]


class RunCommandResponse(BaseModel):
    sandbox_id: str
    task_id: str
    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool
    duration_ms: int
    woke: bool = False


class FsWriteResponse(BaseModel):
    sandbox_id: str
    task_id: str
    path: str
    bytes_written: int
    duration_ms: int
    woke: bool = False


class FsReadResponse(BaseModel):
    sandbox_id: str
    task_id: str
    path: str
    content: str
    encoding: str
    size_bytes: int
    truncated: bool
    duration_ms: int
    woke: bool = False


class SpecsResponse(BaseModel):
    sandbox_id: str
    task_id: str
    cpu: dict
    memory: dict
    disk: dict
    raw: str
    duration_ms: int
    woke: bool = False


class StatusResponse(BaseModel):
    sandbox_id: str
    status: str
    detail: str | None = None


class ResumeResponse(BaseModel):
    sandbox_id: str
    status: str
    bootup_type: str | None = None
    resumed: bool = True


class AgentUploadResponse(BaseModel):
    ok: bool = True
    token: str
    download_url: str
    filename: str
    size_bytes: int
    sha256: str
    expires_at: str
    expires_in_days: int | None = None


class AgentFilePublic(BaseModel):
    token: str
    download_url: str
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    created_at: str
    expires_at: str
    expires_in_days: int | None = None
    download_count: int


class AgentFileListResponse(BaseModel):
    files: list[AgentFilePublic]


class ParallelTaskResult(BaseModel):
    index: int
    name: str
    sandbox_id: str | None
    action: str
    status: Literal["success", "error"]
    result: dict | None = None
    error: str | None = None
    duration_ms: int


class ParallelResponse(BaseModel):
    orchestration_id: str
    sandbox_ids: list[str]
    task_count: int
    succeeded: int
    failed: int
    duration_ms: int
    results: list[ParallelTaskResult]


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    error: ErrorBody
