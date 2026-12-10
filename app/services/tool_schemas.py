"""Accurate JSON Schemas for every tool advertised by the public MCP endpoints.

Strict MCP clients (notably Gemini function calling) read ``tools/list`` to
build tool declarations. They need real ``properties`` and ``required`` fields
to construct arguments such as ``owner``, ``repo`` and ``path``. A permissive
``{"type": "object"}`` schema makes those clients send empty arguments, which
upstream then rejects with "missing required parameter".

The GitHub schemas are a static copy of the official upstream ``tools/list``
response (developer preview, cacheScope=public). Custom REST-backed tools and
the other integrations have hand-written schemas derived from their handlers.
No credentials or endpoint configuration are stored here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_GITHUB_SCHEMA_FILE = Path(__file__).resolve().parent / "github_tool_schemas.json"

GENERIC_SCHEMA: dict[str, Any] = {"type": "object", "additionalProperties": True}


def _flatten(node: Any) -> Any:
    """Recursively flatten union keywords into a single plain JSON Schema.

    Google's function-declaration schema strips ``$ref``, ``oneOf``/``anyOf``
    and similar constructs. Rather than drop those tools, merge the variants
    into one flat object: every possible property stays visible and only the
    intersection of variant ``required`` lists is enforced.
    """

    if isinstance(node, list):
        return [_flatten(item) for item in node]
    if not isinstance(node, dict):
        return node

    union: list[Any] = []
    for key in ("oneOf", "anyOf", "allOf"):
        value = node.get(key)
        if isinstance(value, list):
            union.extend(value)
    special = {"oneOf", "anyOf", "allOf", "$ref", "$defs", "definitions"}

    flat: dict[str, Any] = {
        key: _flatten(value) for key, value in node.items() if key not in special
    }

    if union:
        variants = [item for item in union if isinstance(item, dict)]
        object_variants = [item for item in variants if item.get("type") == "object"]
        if len(object_variants) >= 2:
            merged: dict[str, Any] = {}
            for variant in object_variants:
                props = variant.get("properties")
                if isinstance(props, dict):
                    merged.update(_flatten(props))
            flat["type"] = "object"
            flat["properties"] = merged
            flat["additionalProperties"] = False
            flat.pop("required", None)
        else:
            chosen = next(
                (item for item in variants if item.get("type") not in (None, "null")),
                variants[0] if variants else {},
            )
            for key in (
                "type",
                "items",
                "properties",
                "required",
                "enum",
                "minimum",
                "maximum",
                "minLength",
                "maxLength",
                "default",
            ):
                if key in chosen and key not in flat:
                    flat[key] = _flatten(chosen[key])
        notes = [
            str(item["description"])
            for item in [node, *variants]
            if isinstance(item.get("description"), str) and item["description"]
        ]
        if notes:
            flat["description"] = " ".join(dict.fromkeys(notes))

    schema_type = flat.get("type")
    if isinstance(schema_type, list):
        concrete = [item for item in schema_type if item != "null"]
        flat["type"] = concrete[0] if concrete else "string"
    enum = flat.get("enum")
    if isinstance(enum, list) and None in enum:
        flat["enum"] = [item for item in enum if item is not None]
    return flat


def _load_github_schemas() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(_GITHUB_SCHEMA_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(k): _flatten(v)
        for k, v in data.items()
        if isinstance(v, dict)
    }


def _obj(
    properties: dict[str, dict[str, Any]],
    required: tuple[str, ...] = (),
    *,
    description: str = "",
    extra_allowed: bool = False,
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": extra_allowed,
    }
    if required:
        schema["required"] = list(required)
    if description:
        schema["description"] = description
    return schema


def _s(
    description: str, *, default: Any = None, enum: tuple[str, ...] | None = None
) -> dict[str, Any]:
    item: dict[str, Any] = {"type": "string", "description": description}
    if enum:
        item["enum"] = list(enum)
    if default is not None:
        item["default"] = default
    return item


def _b(description: str, *, default: bool | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {"type": "boolean", "description": description}
    if default is not None:
        item["default"] = default
    return item


def _i(description: str, *, default: int | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {"type": "integer", "description": description}
    if default is not None:
        item["default"] = default
    return item


def _n(description: str) -> dict[str, Any]:
    return {"type": "number", "description": description}


def _a(
    items: dict[str, Any], description: str, *, min_items: int | None = None
) -> dict[str, Any]:
    item: dict[str, Any] = {"type": "array", "items": items, "description": description}
    if min_items is not None:
        item["minItems"] = min_items
    return item


def _map(value_type: str, description: str, *, extra_allowed: bool = False) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": {"type": value_type} if not extra_allowed else True,
        "description": description,
    }


# ── GitHub: AgentMesh-specific tools (not in the official upstream catalog) ──

_GITHUB_OWNER = _s("Repository owner (username or organization).")
_GITHUB_REPO = _s("Repository name.")
_GITHUB_BRANCH = _s("Branch name (defaults to the repository's default branch).")
_GITHUB_PATH = _s("Path to a file or directory in the repository.")

_GITHUB_EXTRA_SCHEMAS: dict[str, dict[str, Any]] = {
    # The upstream schema uses oneOf/anyOf inside an array item. Some MCP
    # registries strip union keywords, so advertise a flat equivalent.
    "custom_properties_write": _obj(
        {
            "level": _s(
                "Scope: repository, organization or enterprise.",
                enum=("repository", "organization", "enterprise"),
            ),
            "owner": _s("Repository owner (required for level=repository)."),
            "repo": _s("Repository name (required for level=repository)."),
            "org": _s("Organization name (required for level=organization)."),
            "enterprise": _s("Enterprise slug (required for level=enterprise)."),
            "properties": {
                "type": "array",
                "description": (
                    "Repository-level values need property_name and value; organization/enterprise "
                    "definitions need property_name and value_type."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "property_name": _s("Name of the custom property."),
                        "value": _s("Repository-level value (string or null to clear)."),
                        "value_type": _s(
                            "Definition type: string, single_select, multi_select or true_false.",
                            enum=("string", "single_select", "multi_select", "true_false"),
                        ),
                        "allowed_values": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Allowed values for select properties.",
                        },
                        "default_value": _s("Default value for the property."),
                        "description": _s("Description of the property."),
                    },
                    "required": ["property_name"],
                },
            },
        },
        ("level", "properties"),
        description="Create or update custom property values or definitions.",
    ),
    "github_repo_read": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "path": _s("Path to read (defaults to the repository root).", default="/"),
            "ref": _s("Branch, tag or commit SHA."),
        },
        description="Legacy alias: read repository metadata, tree or file contents.",
    ),
    "github_issue_manage": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "action": _s("Action to perform.", enum=("list", "get", "create", "update", "close", "comment")),
            "issue_number": _i("Issue number."),
            "title": _s("Issue title."),
            "body": _s("Issue body or comment text."),
            "labels": {"type": "array", "items": {"type": "string"}, "description": "Labels to apply."},
        },
        description="Legacy alias: list, create, update or comment on GitHub issues.",
    ),
    "github_pr_manage": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "action": _s("Action to perform.", enum=("list", "get", "create", "merge", "comment")),
            "pull_number": _i("Pull request number."),
            "title": _s("Pull request title."),
            "head": _s("Head branch."),
            "base": _s("Base branch."),
            "body": _s("Pull request body or comment text."),
        },
        description="Legacy alias: list, create, merge or comment on pull requests.",
    ),
    "github_actions_inspect": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "workflow_id": _s("Workflow ID or file name."),
            "run_id": _s("Workflow run ID."),
            "job_id": _s("Job ID."),
            "action": _s("Action to perform.", enum=("list", "get", "logs")),
        },
        description="Legacy alias: inspect GitHub Actions workflows, runs and jobs.",
    ),

    # ── Upstream-proxied tools missing from our static snapshot ─────────────
    "assign_copilot_to_issue": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "issue_number": _n("Issue number."),
            "base_ref": _s("Base branch for the agent's changes."),
            "custom_instructions": _s("Extra instructions for Copilot."),
        },
        ("owner", "repo", "issue_number"),
    ),
    "assign_copilot_to_issue_with_intent": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "issue_number": _n("Issue number."),
            "rationale": _s("Why this issue was assigned (max 280 characters)."),
            "confidence": _s("Assignment confidence.", enum=("LOW", "MEDIUM", "HIGH")),
            "is_suggestion": _b("Whether this is a suggestion rather than an assignment."),
            "base_ref": _s("Base branch for the agent's changes."),
            "custom_instructions": _s("Extra instructions for Copilot."),
        },
        ("owner", "repo", "issue_number", "rationale", "confidence", "is_suggestion"),
    ),
    "create_pull_request_with_copilot": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "problem_statement": _s("Task description for the Copilot coding agent."),
            "title": _s("Title for the generated pull request."),
            "base_ref": _s("Base branch for the agent's changes."),
        },
        ("owner", "repo", "problem_statement", "title"),
    ),
    "delete_repository": _obj(
        {"owner": _GITHUB_OWNER, "repo": _GITHUB_REPO},
        ("owner", "repo"),
        description="DESTRUCTIVE: delete a repository.",
    ),
    "update_code_scanning_alert": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "alertNumber": _i("Alert number (minimum 1)."),
            "state": _s("New state.", enum=("open", "dismissed")),
            "dismissed_reason": _s(
                "Dismissal reason; required when state=dismissed.",
                enum=("false positive", "won't fix", "used in tests", "mitigated"),
            ),
            "dismissed_comment": _s("Dismissal comment (max 280 characters)."),
            "assignees": _a(_s("GitHub login."), "Users to assign to the alert."),
            "create_request": _b("Create a code scanning alert request."),
        },
        ("owner", "repo", "alertNumber"),
    ),
    "update_dependabot_alert": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "alertNumber": _i("Alert number."),
            "state": _s("New state.", enum=("open", "dismissed")),
            "dismissed_reason": _s(
                "Dismissal reason; required when state=dismissed.",
                enum=("fix_started", "inaccurate", "no_bandwidth", "not_used", "tolerable_risk"),
            ),
            "dismissed_comment": _s("Dismissal comment (max 280 characters)."),
            "assignees": _a(_s("GitHub login."), "Users to assign to the alert."),
        },
        ("owner", "repo", "alertNumber"),
    ),
    "update_secret_scanning_alert": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "alertNumber": _i("Alert number."),
            "state": _s("New state.", enum=("open", "resolved")),
            "resolution": _s(
                "Resolution; required when state=resolved.",
                enum=("false_positive", "wont_fix", "revoked", "used_in_tests"),
            ),
            "resolution_comment": _s("Resolution comment."),
            "assignee": _s("GitHub login to assign."),
            "validity": _s("Alert validity.", enum=("active", "inactive")),
        },
        ("owner", "repo", "alertNumber"),
    ),

    # ── AgentMesh REST-backed GitHub tools ──────────────────────────────────
    "github_release_list": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "params": _map("string", "Optional GitHub query parameters."),
        },
        ("owner", "repo"),
        description="List releases.",
    ),
    "github_release_latest": _obj(
        {"owner": _GITHUB_OWNER, "repo": _GITHUB_REPO},
        ("owner", "repo"),
        description="Get the latest release.",
    ),
    "github_release_get": _obj(
        {"owner": _GITHUB_OWNER, "repo": _GITHUB_REPO, "tag": _s("Release tag.")},
        ("owner", "repo", "tag"),
        description="Get a release by tag.",
    ),
    "github_release_create": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "tag_name": _s("Git tag for the release."),
            "target_commitish": _s("Branch or commit SHA the release targets."),
            "name": _s("Release name."),
            "body": _s("Release notes."),
            "draft": _b("Create as a draft."),
            "prerelease": _b("Mark as a pre-release."),
            "generate_release_notes": _b("Let GitHub generate release notes."),
        },
        ("owner", "repo", "tag_name"),
        description="Create a GitHub release.",
        extra_allowed=True,
    ),
    "github_release_update": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "release_id": _s("Release ID."),
            "tag_name": _s("Git tag for the release."),
            "target_commitish": _s("Branch or commit SHA the release targets."),
            "name": _s("Release name."),
            "body": _s("Release notes."),
            "draft": _b("Create as a draft."),
            "prerelease": _b("Mark as a pre-release."),
            "generate_release_notes": _b("Let GitHub generate release notes."),
        },
        ("owner", "repo", "release_id"),
        description="Update a GitHub release.",
        extra_allowed=True,
    ),
    "github_release_delete": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "release_id": _s("Release ID."),
        },
        ("owner", "repo", "release_id"),
        description="Delete a GitHub release.",
    ),
    "github_release_asset_download": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "asset_id": _s("Release asset ID."),
            "expires_in": _s(
                "Storage lifetime for the download link.",
                enum=("1d", "7d", "30d", "never", "none", "0"),
            ),
        },
        ("owner", "repo", "asset_id"),
        description="Download a release asset into AgentMesh storage.",
    ),
    "github_actions_artifact_list": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "run_id": _s("Workflow run ID (numeric IDs are accepted)."),
            "params": _map("string", "Optional GitHub query parameters."),
        },
        ("owner", "repo"),
        description="List Actions artifacts, optionally scoped to a workflow run.",
    ),
    "github_actions_artifact_download": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "artifact_id": _s("Artifact ID."),
            "filename": _s("Local filename (defaults to artifact-<id>.zip)."),
            "expires_in": _s(
                "Storage lifetime for the download link.",
                enum=("1d", "7d", "30d", "never", "none", "0"),
            ),
        },
        ("owner", "repo", "artifact_id"),
        description="Download an Actions artifact zip into AgentMesh storage.",
    ),
    "github_repo_archive_download": _obj(
        {
            "owner": _GITHUB_OWNER,
            "repo": _GITHUB_REPO,
            "format": _s("Archive format.", enum=("zipball", "tarball"), default="zipball"),
            "ref": _s("Branch, tag or commit SHA."),
            "expires_in": _s(
                "Storage lifetime for the download link.",
                enum=("1d", "7d", "30d", "never", "none", "0"),
            ),
        },
        ("owner", "repo"),
        description="Download a repository archive into AgentMesh storage.",
    ),
}

# Package tools share the same scope selectors.
_PACKAGE_SCOPE: dict[str, dict[str, Any]] = {
    "scope": _s(
        "Package scope. Selects which of username/org/owner+repo is used.",
        enum=("self", "user", "org", "repo"),
        default="user",
    ),
    "username": _s("Account name; required when scope=user."),
    "org": _s("Organization name; required when scope=org."),
    "owner": _GITHUB_OWNER,
    "repo": _GITHUB_REPO,
}

_GITHUB_EXTRA_SCHEMAS.update(
    {
        "github_package_list": _obj(
            {
                **_PACKAGE_SCOPE,
                "params": _map("string", "Optional GitHub query parameters."),
            },
            description="List GitHub packages for a user, org or repository.",
        ),
        "github_package_version_list": _obj(
            {
                **_PACKAGE_SCOPE,
                "package_type": _s("Package type, e.g. npm or docker.", enum=("npm", "maven", "docker", "container", "deb", "rubygems", "nuget", "python")),
                "package_name": _s("Package name."),
                "params": _map("string", "Optional GitHub query parameters."),
            },
            ("package_type", "package_name"),
            description="List versions of a GitHub package.",
        ),
        "github_package_delete": _obj(
            {
                **_PACKAGE_SCOPE,
                "package_type": _s("Package type, e.g. npm or docker.", enum=("npm", "maven", "docker", "container", "deb", "rubygems", "nuget", "python")),
                "package_name": _s("Package name."),
                "version_id": _s("Version ID; omit to delete the whole package."),
            },
            ("package_type", "package_name"),
            description="DESTRUCTIVE: delete a package or one version.",
        ),
        "github_package_restore": _obj(
            {
                **_PACKAGE_SCOPE,
                "package_type": _s("Package type, e.g. npm or docker.", enum=("npm", "maven", "docker", "container", "deb", "rubygems", "nuget", "python")),
                "package_name": _s("Package name."),
                "version_id": _s("Version ID to restore."),
            },
            ("package_type", "package_name", "version_id"),
            description="Restore a deleted package version.",
        ),
    }
)

# Schemas for AgentMesh's own tools, derived from their Pydantic request models
# and dispatch handlers. All are flat objects: no $ref or top-level unions.
_PACKAGE_MANAGER = ("apt", "rpm", "apk", "pip", "uv", "npm", "pnpm", "cargo")
_PACKAGE_SPEC = _obj(
    {
        "name": _s("Package name."),
        "version": _s("Optional exact version or constraint."),
        "arch": _s("Optional target architecture."),
    },
    ("name",),
)
_TARGET_OVERRIDE = _obj(
    {
        "os": _s("Target operating system, e.g. linux."),
        "arch": _s("Target CPU architecture, e.g. amd64."),
        "distro": _s("Distribution identifier, e.g. ubuntu."),
        "codename": _s("Distribution codename, e.g. noble."),
        "manager": _s("Package manager.", enum=_PACKAGE_MANAGER),
    },
    ("os", "arch"),
)
_TARGET_FIELDS: dict[str, dict[str, Any]] = {
    "packages": _a(_PACKAGE_SPEC, "Packages to resolve/download (1-200).", min_items=1),
    "sandbox_id": _s("Sandbox to target; required unless 'target' is supplied."),
    "target": _TARGET_OVERRIDE,
    "manager": _s("Package manager override.", enum=_PACKAGE_MANAGER),
}
_API_FIELDS: dict[str, dict[str, Any]] = {
    "endpoint_name": _s("Name of a configured API endpoint to call."),
    "method": _s("HTTP method for an ad-hoc request, e.g. GET."),
    "path": _s("Path appended to the configured base URL."),
    "query": _map("string", "Query parameters."),
    "headers": _map("string", "Request headers."),
    "body": _s("Request body (a JSON string or any JSON value)."),
}

_EXTRA_BY_INTEGRATION: dict[str, dict[str, dict[str, Any]]] = {
    "codesandbox_compute": {
        "sandbox_list": _obj({}, description="List Colab runtimes (CodeSandbox profiles retired; sandboxes are Colab runtimes)."),
        "sandbox_run": _obj(
            {
                "sandbox_id": _s("Colab runtime/session resource name (runtimes/...); other values ignored."),
                "command": _s("Shell command or Python source to execute."),
                "mode": _s("Execution mode.", enum=("shell", "python"), default="shell"),
                "cwd": _s("Working directory inside the sandbox."),
                "env": _map("string", "Environment variables for the command."),
                "timeout_seconds": _i("Timeout in seconds (1-1800).", default=120),
                "spec_tier": _s("Optional sandbox specification tier."),
            },
            ("sandbox_id", "command"),
            description="Run a shell or Python command in a Colab session (CodeSandbox retired; sandbox_id is a Colab resource name or ignored).",
        ),
        "sandbox_fs_read": _obj(
            {
                "sandbox_id": _s("Colab runtime/session resource name (runtimes/...); other values ignored."),
                "path": _s("Path of the file to read."),
                "encoding": _s("Output encoding.", enum=("text", "base64")),
                "max_bytes": _i("Maximum bytes to return (1-5000000).", default=2000000),
            },
            ("sandbox_id", "path"),
            description="Read a file from a Colab session (CodeSandbox retired).",
        ),
        "sandbox_fs_write": _obj(
            {
                "sandbox_id": _s("Colab runtime/session resource name (runtimes/...); other values ignored."),
                "path": _s("Destination path inside the sandbox."),
                "content": _s("File content.", default=""),
                "encoding": _s("Content encoding.", enum=("text", "base64")),
                "create_dirs": _b("Create missing parent directories.", default=True),
                "overwrite": _b("Replace an existing file.", default=True),
            },
            ("sandbox_id", "path"),
            description="Write a file into a Colab session (CodeSandbox retired).",
        ),
        "sandbox_specs": _obj(
            {"sandbox_id": _s("Colab runtime/session resource name (runtimes/...); other values ignored.")},
            ("sandbox_id",),
            description="List Colab runtime specs (CodeSandbox retired).",
        ),
        "sandbox_status": _obj(
            {"sandbox_id": _s("Colab runtime/session resource name (runtimes/...); other values ignored.")},
            ("sandbox_id",),
            description="Check Colab runtime/session status (CodeSandbox retired).",
        ),
        "sandbox_resume": _obj(
            {"sandbox_id": _s("Colab runtime/session resource name (runtimes/...); other values ignored.")},
            ("sandbox_id",),
            description="Ensure a Colab runtime/session exists (resume; CodeSandbox retired).",
        ),
        "sandbox_hibernate": _obj(
            {"sandbox_id": _s("Colab runtime/session resource name (runtimes/...); other values ignored.")},
            ("sandbox_id",),
            description="Delete a Colab session, or stop a Colab runtime (CodeSandbox hibernate retired).",
        ),
        "orchestrate_parallel": _obj(
            {
                "tasks": _a(
                    _obj(
                        {
                            "name": _s("Task label."),
                            "sandbox_id": _s("Sandbox to use for this task."),
                            "action": _s(
                                "Task action.",
                                enum=("run", "fs_write", "fs_read", "specs"),
                                default="run",
                            ),
                            "command": _s("Command to run; required for action=run."),
                            "mode": _s("Execution mode.", enum=("shell", "python")),
                            "cwd": _s("Working directory."),
                            "env": _map("string", "Environment variables."),
                            "timeout_seconds": _i("Timeout in seconds."),
                            "spec_tier": _s("Sandbox specification tier."),
                            "path": _s("File path; required for fs_read/fs_write."),
                            "content": _s("File content; required for fs_write."),
                            "encoding": _s("File encoding.", enum=("text", "base64")),
                            "create_dirs": _b("Create missing parent directories."),
                        }
                    ),
                    "Independent tasks to execute (1-100).",
                    min_items=1,
                ),
                "sandbox_ids": _a(_s("Sandbox ID."), "Sandboxes to distribute tasks across."),
                "strategy": _s(
                    "Distribution strategy.", enum=("round_robin", "least_loaded")
                ),
                "max_concurrency": _i("Maximum concurrent tasks (1-20).", default=8),
            },
            ("tasks",),
            description="Run independent tasks in parallel Colab sessions (CodeSandbox retired).",
        ),
    },
    "colab_gpu": {
        "colab_start_runtime": _obj(
            {
                "runtime": _obj(
                    {
                        "runtimeSpec": _obj(
                            {
                                "variant": _s(
                                    "Runtime variant.",
                                    enum=("VARIANT_CPU", "VARIANT_GPU", "VARIANT_TPU"),
                                ),
                                "accelerator": _s("GPU/TPU accelerator name."),
                                "shape": _s(
                                    "Runtime shape.", enum=("SHAPE_STANDARD", "SHAPE_HIGHMEM")
                                ),
                            },
                            ("variant",),
                        ),
                        "version": _s("Runtime version."),
                    },
                    ("runtimeSpec",),
                ),
                "requestId": _s("Optional UUID v4 request id."),
                "runtimeId": _s("Optional caller-supplied runtime id."),
            },
            ("runtime",),
            description="Start a Colab runtime.",
        ),
        "colab_list_runtimes": _obj({}, description="List available Colab runtimes."),
        "colab_get_runtime": _obj(
            {
                "name": _s("Runtime resource name, e.g. runtimes/{id}."),
                "runtime": _s("Alternative runtime id."),
                "runtime_name": _s("Alternative runtime resource name."),
                "parent": _s("Alternative parent resource name."),
            },
            description="Retrieve information about a runtime.",
        ),
        "colab_check_gpu": _obj({}, description="Inspect available GPU runtime specs."),
        "colab_create_session": _obj(
            {
                "parent": _s("Parent runtime, e.g. runtimes/{id}."),
                "sessionId": _s("Optional session id (ignored by the colab_create_session alias)."),
                "session": _map("string", "Optional session metadata."),
            },
            ("parent",),
            description="Create a Python execution session in a runtime.",
        ),
        "colab_execute_code": _obj(
            {
                "code": _s("Python source to execute."),
                "executionId": _s("Optional execution id for resuming a previous run."),
                "runtime": _s("Runtime resource name; mutually exclusive with 'session'."),
                "session": _s("Session resource name; mutually exclusive with 'runtime'."),
                "timeout_seconds": _i("Optional server-side timeout in seconds for long-running executions."),
            },
            ("code",),
            description="Execute Python code in a runtime or session.",
        ),
        "colab_get_execution": _obj(
            {
                "code": _s("Python source to execute or resume."),
                "executionId": _s("Optional execution id for resuming a previous run."),
                "runtime": _s("Runtime resource name; mutually exclusive with 'session'."),
                "session": _s("Session resource name; mutually exclusive with 'runtime'."),
            },
            ("code",),
            description="Retrieve the status and result of a code execution.",
        ),
        "colab_install_packages": _obj(
            {
                "packages": _a(_s("Package name or pip specifier."), "Packages to install via pip."),
                "runtime": _s("Runtime resource name."),
                "session": _s("Session resource name."),
                "executionId": _s("Optional execution id."),
            },
            ("packages",),
            description="Install Python packages in a runtime.",
        ),
        "colab_upload_file": _obj(
            {
                "path": _s("Destination path inside the runtime (content/...)."),
                "name": _s("Runtime resource name."),
                "content": _s("Text content to upload."),
                "content_base64": _s("Base64 content to upload (mutually exclusive with 'content')."),
                "format": _s("Content format.", enum=("text", "base64"), default="text"),
            },
            ("path", "name"),
            description="Upload a text or base64 file to a runtime. For large files, upload to AgentMesh dropzone first and use colab_upload_file_from_agent_file.",
        ),
        "colab_upload_file_from_agent_file": _obj(
            {
                "path": _s("Destination path inside the runtime (content/...)."),
                "name": _s("Runtime resource name."),
                "file_token": _s("AgentMesh dropzone file token previously returned by /api/v1/agent/upload."),
                "max_bytes": _i("Maximum bytes to transfer in a single request (default 5242880).", default=5242880),
            },
            ("path", "name", "file_token"),
            description="Upload an existing AgentMesh dropzone file into a Colab runtime. Avoids embedding large file content in MCP tool arguments.",
        ),
        "colab_download_file": _obj(
            {
                "path": _s("Path of the file in the runtime."),
                "name": _s("Runtime resource name."),
                "encoding": _s("Output encoding for small inline responses.", enum=("text", "base64"), default="text"),
                "save_to_dropzone": _b("Store the downloaded file in AgentMesh dropzone and return a download URL instead of inline content.", default=False),
                "expires_in": _s("Dropzone retention when save_to_dropzone is true.", enum=("1d", "7d", "30d", "never"), default="7d"),
            },
            ("path", "name"),
            description="Download a file from a Colab runtime. Large files are automatically saved to AgentMesh dropzone and returned as a download URL.",
        ),
        "colab_list_sessions": _obj(
            {"parent": _s("Parent runtime, e.g. runtimes/{id}.")},
            ("parent",),
            description="List active sessions in a runtime.",
        ),
        "colab_delete_session": _obj(
            {
                "name": _s("Session resource name, e.g. runtimes/{r}/sessions/{s}."),
            },
            ("name",),
            description="Delete a session.",
        ),
        "colab_stop_runtime": _obj(
            {
                "name": _s("Runtime resource name."),
                "allowMissing": _b("Treat an already-deleted runtime as success."),
            },
            ("name",),
            description="Stop and delete a runtime.",
        ),
        "colab_get_subscription": _obj({}, description="Check the connected Colab subscription tier."),
        "colab_run_parallel": _obj(
            {
                "tasks": _a(
                    {
                        "type": "object",
                        "properties": {
                            "name": _s("Task display name."),
                            "code": _s("Python source to execute."),
                            "script": _s("Python source to execute (alias of code)."),
                            "file_token": _s("AgentMesh dropzone file token whose text is executed."),
                            "session": _s("Session resource name to run the task in."),
                            "runtime": _s("Runtime resource name to run the task in."),
                            "target": _s("Alternative target (session or runtime resource name)."),
                            "timeout": _i("Per-task timeout in seconds; omit for no timeout."),
                        },
                    },
                    "Independent tasks to execute in parallel.",
                    min_items=1,
                ),
                "runtime": _s("Default runtime/session target for tasks."),
                "max_concurrency": _i("Maximum number of tasks running at once.", default=4),
                "timeout": _i("Default per-task timeout in seconds; omit for no timeout."),
            },
            ("tasks",),
            description="Run independent code tasks in parallel.",
        ),
        "colab_execute_script": _obj(
            {
                "code": _s("Python source to execute."),
                "script": _s("Python source to execute (alias of code)."),
                "file_token": _s("AgentMesh dropzone file token whose text is executed."),
                "url": _s("http(s) URL to download and execute."),
                "path": _s("Optional runtime path to store the script in (content/...)."),
                "session": _s("Session resource name to run the script in."),
                "runtime": _s("Runtime resource name to run the script in."),
                "target": _s("Alternative target (session or runtime resource name)."),
            },
            description="Resolve a script from inline code, an AgentMesh file or a URL and execute it on a runtime.",
        ),
        "colab_download_file_to_dropzone": _obj(
            {
                "path": _s("Path of the file in the runtime."),
                "name": _s("Runtime resource name."),
                "expires_in": _s(
                    "Dropzone retention.",
                    enum=("1d", "7d", "30d", "never"),
                    default="7d",
                ),
            },
            ("path", "name"),
            description="Download a runtime file and force it into AgentMesh dropzone; returns a download URL.",
        ),
        "colab_upload_file_from_url": _obj(
            {
                "url": _s("http(s) URL to download."),
                "path": _s("Destination path inside the runtime (content/...)."),
                "name": _s("Runtime resource name."),
                "max_bytes": _i("Maximum inline bytes before routing through dropzone (default 5242880).", default=5242880),
            },
            ("url", "path", "name"),
            description="Download a file from a URL and upload it to a runtime path; large files go through AgentMesh dropzone.",
        ),
        "colab_list_files": _obj(
            {
                "session": _s("Colab session resource name."),
                "runtime": _s("Colab runtime resource name."),
                "path": _s("Directory path inside the runtime (default content/)."),
            },
            description="List files in a Colab session (names/sizes only; compact for small-limit clients).",
        ),
        "colab_file_info": _obj(
            {
                "session": _s("Colab session resource name."),
                "runtime": _s("Colab runtime resource name."),
                "path": _s("File path inside the runtime."),
            },
            ("path",),
            description="Get file size + SHA-256 computed inside Colab (bytes never leave the runtime).",
        ),
        "colab_read_range": _obj(
            {
                "session": _s("Colab session resource name."),
                "runtime": _s("Colab runtime resource name."),
                "path": _s("File path inside the runtime."),
                "offset": _i("Byte offset to start reading.", default=0),
                "max_bytes": _i("Max bytes to return (1-1000000).", default=262144),
                "encoding": _s("Content encoding.", enum=("text", "base64"), default="text"),
            },
            ("path",),
            description="Read a bounded byte range of a file (max 1 MB per call); page with offset/next_offset.",
        ),
        "colab_write_chunk": _obj(
            {
                "session": _s("Colab session resource name."),
                "runtime": _s("Colab runtime resource name."),
                "path": _s("Destination path inside the runtime."),
                "mode": _s("Write mode.", enum=("append", "overwrite", "offset"), default="append"),
                "offset": _i("Byte offset for mode=offset.", default=0),
                "content": _s("Text chunk content (max ~4 MB decoded)."),
                "content_base64": _s("Base64 chunk content (max ~4 MB decoded)."),
            },
            ("path",),
            description="Write one chunk (append/overwrite/at-offset) without moving whole files through the client.",
        ),
        "colab_manage_file": _obj(
            {
                "session": _s("Colab session resource name."),
                "runtime": _s("Colab runtime resource name."),
                "action": _s("File action.", enum=("copy", "move", "delete", "mkdir")),
                "source": _s("Source path inside the runtime."),
                "dest": _s("Destination path (copy/move)."),
            },
            ("action", "source"),
            description="Copy, move, delete or create a directory inside a Colab session.",
        ),
        "colab_grep_files": _obj(
            {
                "session": _s("Colab session resource name."),
                "runtime": _s("Colab runtime resource name."),
                "paths": _a(_s("Path to search."), "Files/directories to search."),
                "path": _s("Single path to search (alternative to paths)."),
                "pattern": _s("Regular expression pattern."),
                "case_sensitive": _b("Case-sensitive matching.", default=True),
                "max_matches": _i("Max matches to return (1-100).", default=50),
            },
            ("pattern",),
            description="Search file contents inside Colab; returns capped match previews only.",
        ),
        "colab_zip_files": _obj(
            {
                "session": _s("Colab session resource name."),
                "runtime": _s("Colab runtime resource name."),
                "sources": _a(_s("Source path."), "Files/directories to archive."),
                "dest": _s("Destination zip path (default content/archive.zip)."),
            },
            ("sources",),
            description="Zip files/directories inside Colab; returns size + SHA-256 only.",
        ),
        "colab_unzip_file": _obj(
            {
                "session": _s("Colab session resource name."),
                "runtime": _s("Colab runtime resource name."),
                "archive": _s("Zip archive path inside the runtime."),
                "dest_dir": _s("Extraction directory (default content/extracted)."),
            },
            ("archive",),
            description="Extract a zip inside Colab; returns entry names only.",
        ),
        "colab_system_info": _obj(
            {
                "session": _s("Colab session resource name."),
                "runtime": _s("Colab runtime resource name."),
            },
            description="Get Python version, CPU, disk, memory and installed package names from Colab.",
        ),
        "colab_run_file": _obj(
            {
                "session": _s("Colab session resource name."),
                "runtime": _s("Colab runtime resource name."),
                "path": _s("Script path inside the runtime to execute."),
                "args": _a(_s("Script argument."), "Arguments for sys.argv[1:]."),
            },
            ("path",),
            description="Execute an existing file in a Colab session without sending its contents.",
        ),
        "colab_upload_file_to_dropzone": _obj(
            {
                "session": _s("Colab session resource name."),
                "runtime": _s("Colab runtime resource name."),
                "path": _s("File path inside the runtime to upload."),
                "filename": _s("Artifact file name (defaults to path basename)."),
                "expires_in": _s("Dropzone retention.", enum=("1d", "7d", "30d", "never"), default="7d"),
            },
            ("path",),
            description="Upload a Colab file straight to AgentMesh dropzone (direct PUT; no bytes through the client or backend).",
        ),
        "colab_fetch_url_to_dropzone": _obj(
            {
                "session": _s("Colab session resource name."),
                "runtime": _s("Colab runtime resource name."),
                "url": _s("http(s) URL to download inside Colab."),
                "filename": _s("Artifact file name (defaults to URL basename)."),
                "path": _s("Destination path inside the runtime (default content/<basename>)."),
                "expires_in": _s("Dropzone retention.", enum=("1d", "7d", "30d", "never"), default="7d"),
            },
            ("url",),
            description="Download a URL inside Colab and PUT it straight to dropzone storage (any size; compact result).",
        ),
        "artifact_multipart_create": _obj(
            {
                "filename": _s("File name to create."),
                "content_type": _s("MIME type.", default="application/octet-stream"),
                "expires_in": _s("Expiry like 7d, 24h, 30m.", default="7d"),
                "size_bytes": _i("Total file size in bytes (optional; enables auto part count)."),
                "part_size_bytes": _i("Part size in bytes (min 5242880).", default=8388608),
                "part_count": _i("Number of parts when size_bytes is omitted (1-1000)."),
            },
            ("filename",),
            description="Start a multipart direct upload for very large files; returns presigned part URLs (PUT each part from Colab, collect ETags).",
        ),
        "artifact_multipart_complete": _obj(
            {
                "token": _s("Multipart token returned by artifact_multipart_create."),
                "upload_id": _s("Upload ID returned by artifact_multipart_create."),
                "parts": _a(
                    _obj(
                        {
                            "part_number": _i("Part number (1-based)."),
                            "etag": _s("ETag response header from the part PUT."),
                        },
                        ("part_number", "etag"),
                    ),
                    "Completed parts with ETags from Colab.",
                    min_items=1,
                ),
                "size_bytes": _i("Final total size in bytes (optional)."),
                "sha256": _s("SHA-256 of the complete file (optional)."),
            },
            ("token", "upload_id", "parts"),
            description="Assemble a multipart upload from collected part ETags.",
        ),
        "artifact_multipart_abort": _obj(
            {
                "token": _s("Multipart token returned by artifact_multipart_create."),
                "upload_id": _s("Upload ID returned by artifact_multipart_create."),
            },
            ("token", "upload_id"),
            description="Abort a multipart upload and delete its pending artifact record.",
        ),
        "artifact_upload_init": _obj(
            {
                "filename": _s("File name to create."),
                "content_type": _s("MIME type.", default="application/octet-stream"),
                "expires_in": _s("Expiry like 7d, 24h, 30m.", default="7d"),
                "size_bytes": _i("Expected file size in bytes (optional)."),
            },
            ("filename",),
            description="Create a presigned direct upload URL (Tigris/S3). Upload bytes from Colab via HTTP PUT to upload.url (no Gemini curl, no backend proxy), then call artifact_upload_complete.",
        ),
        "artifact_upload_complete": _obj(
            {
                "token": _s("Artifact token returned by artifact_upload_init."),
                "size_bytes": _i("Final uploaded size in bytes."),
                "sha256": _s("Optional SHA256 hex."),
            },
            ("token",),
            description="Finalize a direct artifact upload and return compact artifact reference (token/download_url/sha256/size).",
        ),
        "artifact_get_download_url": _obj(
            {
                "token": _s("Artifact token."),
            },
            ("token",),
            description="Get a direct presigned download URL for an artifact so Colab can download via HTTP GET (no backend proxy).",
        ),
    },
    "universal_api": {
        "api_call": _obj(
            dict(_API_FIELDS),
            description="Execute a configured API request through AgentMesh.",
        ),
        "api_list_endpoints": _obj({}, description="List configured API endpoints."),
        "api_health_check": _obj(
            dict(_API_FIELDS),
            description="Check connectivity for a configured API integration.",
        ),
    },
    "package_downloader": {
        "resolve_dependencies": _obj(
            dict(_TARGET_FIELDS),
            ("packages",),
            description="Dry-run dependency resolution for the target distribution.",
        ),
        "download_package": _obj(
            {
                **_TARGET_FIELDS,
                "offline": _b("Build an offline bundle.", default=True),
                "include_dependencies": _b("Include transitive dependencies.", default=True),
                "service_tool": _s("Optional upstream service tool identifier."),
            },
            ("packages",),
            description="Download packages into a checksum-verified offline bundle. Deprecated: CodeSandbox retired — use colab_upload_file_from_url and colab_install_packages.",
        ),
        "install_package": _obj(
            {
                "sandbox_id": _s("Sandbox to install into."),
                "plan_id": _s("Plan ID returned by download_package."),
                "approval_token": _s("Approval token returned by download_package."),
                "verify_checksums": _b("Verify bundle checksums.", default=True),
                "cleanup_after_install": _b("Remove the temporary bundle.", default=True),
                "timeout_seconds": _i("Install timeout in seconds (60-1800).", default=600),
            },
            ("sandbox_id", "plan_id"),
            description="Install a prepared bundle with explicit approval. Deprecated: CodeSandbox retired — use colab_install_packages.",
        ),
        "get_package_status": _obj(
            {
                "sandbox_id": _s("Sandbox to inspect."),
                "package": _s("Package name to look up."),
                "manager": _s("Package manager.", enum=_PACKAGE_MANAGER),
                "plan_id": _s("Optional plan ID to inspect."),
            },
            ("sandbox_id", "package"),
            description="Report installed package state and plan status. Deprecated: CodeSandbox retired.",
        ),
    },
}

_DRIVE_PAGE = {
    "pageSize": _i("Maximum number of files to return."),
    "pageToken": _s("Token from a previous response for pagination."),
    "excludeContentSnippets": _b("Exclude generated content snippets from the response."),
}
_DRIVE_FILE_ID = _s("Exact Drive file ID from search_files, list_recent_files or the user prompt.")


def _drive_schemas() -> dict[str, dict[str, Any]]:
    return {
        "drive_search_files": _obj(
            {
                "query": _s(
                    "Structured Drive query, e.g. \"title contains 'Report' and modifiedTime > "
                    "'2024-01-01T00:00:00Z'\". String values must be single-quoted."
                ),
                **_DRIVE_PAGE,
            },
            ("query",),
            description="Search Drive files using a structured query.",
        ),
        "drive_list_recent_files": _obj(
            {
                "orderBy": _s(
                    "Sort order: recency (default), lastModified or lastModifiedByMe.",
                    enum=("recency", "lastModified", "lastModifiedByMe"),
                ),
                **_DRIVE_PAGE,
            },
            description="List recent Drive files in the requested sort order.",
        ),
        "drive_get_file_metadata": _obj(
            {"fileId": _DRIVE_FILE_ID, "excludeContentSnippets": _b("Exclude content snippets.")},
            ("fileId",),
        ),
        "drive_get_file_permissions": _obj(
            {"fileId": _DRIVE_FILE_ID}, ("fileId",)
        ),
        "drive_read_file_content": _obj(
            {
                "fileId": _DRIVE_FILE_ID,
                "includeComments": _b("Inline comment threads in the returned text."),
            },
            ("fileId",),
            description="Read a natural-language representation of a Drive file.",
        ),
        "drive_download_file_content": _obj(
            {
                "fileId": _DRIVE_FILE_ID,
                "exportMimeType": _s("Export MIME type for Google native files (ignored otherwise)."),
            },
            ("fileId",),
            description="Download raw file content as a base64 encoded string.",
        ),
        "drive_create_file": _obj(
            {
                "title": _s("Title of the new file."),
                "textContent": _s("UTF-8 text content to upload (preferred for text files)."),
                "base64Content": _s("Base64 encoded content for non-UTF8 files."),
                "contentMimeType": _s("MIME type of the uploaded content; required when content is provided."),
                "parentId": _s("Parent folder ID (defaults to My Drive)."),
                "disableConversionToGoogleType": _b("Keep the original content MIME type instead of converting."),
            },
            ("title",),
            description="Create or upload a file in Drive. Content is optional.",
        ),
        "drive_copy_file": _obj(
            {
                "fileId": _DRIVE_FILE_ID,
                "title": _s("Title for the copy (defaults to 'Copy of <original title>')."),
                "parentId": _s("Destination folder ID (defaults to the original file's parent)."),
            },
            ("fileId",),
            description="Copy an existing Drive file.",
        ),
        "drive_delete_file": _obj(
            {"fileId": _DRIVE_FILE_ID},
            ("fileId",),
            description="Permanently delete a Drive file by ID.",
        ),
    }


def _build_registry() -> dict[str, dict[str, dict[str, Any]]]:
    registry: dict[str, dict[str, dict[str, Any]]] = {
        "github_mcp": {**_load_github_schemas(), **_GITHUB_EXTRA_SCHEMAS},
        "google_drive": _drive_schemas(),
    }
    for key, schemas in _EXTRA_BY_INTEGRATION.items():
        registry.setdefault(key, {}).update(schemas)
    return registry


_REGISTRY = _build_registry()


def input_schema(integration_key: str, tool_name: str) -> dict[str, Any]:
    """Return the JSON Schema advertised for ``tool_name``.

    Unknown tools keep the historical permissive schema so adding a new tool to
    a catalog never breaks tool discovery before its schema is registered.
    """

    schema = _REGISTRY.get(integration_key, {}).get(tool_name)
    return schema if isinstance(schema, dict) else dict(GENERIC_SCHEMA)


def registered_schema_count(integration_key: str) -> int:
    return len(_REGISTRY.get(integration_key, {}))
