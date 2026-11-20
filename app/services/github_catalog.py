"""Catalog of GitHub MCP and REST-backed controls.

The names below mirror the official GitHub MCP server catalog. AgentMesh adds a
small set of REST-backed tools for releases, artifacts and Packages because the
official MCP server does not expose binary downloads or package management.
"""

from __future__ import annotations

from typing import Any

# Four legacy AgentMesh names must keep working forever.
GITHUB_LEGACY_TOOLS: tuple[str, ...] = (
    "github_repo_read",
    "github_issue_manage",
    "github_pr_manage",
    "github_actions_inspect",
)

# Official GitHub MCP toolsets. Descriptions are from the upstream README.
GITHUB_TOOLSETS: tuple[dict[str, Any], ...] = (
    {"key": "context", "label": "Context", "tools": {
        "get_me": "Get my user profile",
        "get_team_members": "Get team members",
        "get_teams": "Get teams",
        "ui_get": "Get UI data",
    }},
    {"key": "actions", "label": "Actions", "tools": {
        "actions_get": "Get details of workflows, runs, jobs and artifacts",
        "actions_list": "List GitHub Actions workflows in a repository",
        "actions_run_trigger": "Trigger GitHub Actions workflow actions",
        "get_job_logs": "Get GitHub Actions workflow job logs",
    }},
    {"key": "code_quality", "label": "Code quality", "tools": {
        "get_code_quality_finding": "Get code quality finding",
    }},
    {"key": "code_security", "label": "Code security", "tools": {
        "get_code_scanning_alert": "Get code scanning alert",
        "list_code_scanning_alerts": "List code scanning alerts",
        "update_code_scanning_alert": "Update code scanning alert",
    }},
    {"key": "copilot", "label": "Copilot", "tools": {
        "assign_copilot_to_issue": "Assign Copilot to issue",
        "request_copilot_review": "Request Copilot review",
    }},
    {"key": "copilot_issue_intents", "label": "Copilot issue intents", "tools": {
        "assign_copilot_to_issue_with_intent": "Assign Copilot to issue with intent",
    }},
    {"key": "dependabot", "label": "Dependabot", "tools": {
        "get_dependabot_alert": "Get Dependabot alert",
        "list_dependabot_alerts": "List Dependabot alerts",
        "update_dependabot_alert": "Update Dependabot alert",
    }},
    {"key": "discussions", "label": "Discussions", "tools": {
        "discussion_comment_write": "Manage discussion comments",
        "get_discussion": "Get discussion",
        "get_discussion_comments": "Get discussion comments",
        "list_discussion_categories": "List discussion categories",
        "list_discussions": "List discussions",
    }},
    {"key": "gists", "label": "Gists", "tools": {
        "create_gist": "Create Gist",
        "get_gist": "Get Gist content",
        "list_gists": "List Gists",
        "update_gist": "Update Gist",
    }},
    {"key": "git", "label": "Git", "tools": {
        "get_repository_tree": "Get repository tree",
    }},
    {"key": "governance", "label": "Governance", "tools": {
        "create_repository_ruleset": "Create repository ruleset",
        "custom_properties_read": "Read custom properties",
        "custom_properties_write": "Set custom properties",
        "repository_ruleset_read": "Read repository rulesets",
    }},
    {"key": "issues", "label": "Issues", "tools": {
        "add_issue_comment": "Add comment to issue or pull request",
        "issue_read": "Get issue details",
        "issue_write": "Create or update issue or pull request",
        "list_issue_fields": "List issue fields",
        "list_issue_types": "List available issue types",
        "list_issues": "List issues",
        "search_issues": "Search issues",
        "sub_issue_write": "Change sub-issue",
        "update_issue_comment": "Update issue comment",
    }},
    {"key": "labels", "label": "Labels", "tools": {
        "get_label": "Get a specific label from a repository",
        "label_write": "Write operations on repository labels",
        "list_label": "List labels from a repository",
    }},
    {"key": "notifications", "label": "Notifications", "tools": {
        "dismiss_notification": "Dismiss notification",
        "get_notification_details": "Get notification details",
        "list_notifications": "List notifications",
        "manage_notification_subscription": "Manage notification subscription",
        "manage_repository_notification_subscription": "Manage repository notification subscription",
        "mark_all_notifications_read": "Mark all notifications as read",
    }},
    {"key": "orgs", "label": "Organizations", "tools": {
        "search_orgs": "Search organizations",
    }},
    {"key": "projects", "label": "Projects", "tools": {
        "projects_get": "Get details of GitHub Projects resources",
        "projects_list": "List GitHub Projects resources",
        "projects_write": "Manage GitHub Projects",
    }},
    {"key": "pull_requests", "label": "Pull requests", "tools": {
        "add_comment_to_pending_review": "Add comment to pending pull request review",
        "add_reply_to_pull_request_comment": "Add reply to pull request comment",
        "create_pull_request": "Open new pull request",
        "list_pull_requests": "List pull requests",
        "merge_pull_request": "Merge pull request",
        "pull_request_read": "Get details for a single pull request",
        "pull_request_review_write": "Create, submit or delete pull request reviews",
        "search_pull_requests": "Search pull requests",
        "update_pull_request": "Edit pull request",
        "update_pull_request_branch": "Update pull request branch",
    }},
    {"key": "repos", "label": "Repositories and releases", "tools": {
        "create_branch": "Create branch",
        "create_or_update_file": "Create or update file",
        "create_repository": "Create repository",
        "delete_file": "Delete file",
        "delete_repository": "Delete repository",
        "fork_repository": "Fork repository",
        "get_commit": "Get commit details",
        "get_file_contents": "Get file or directory contents",
        "get_latest_release": "Get latest release",
        "get_release_by_tag": "Get a release by tag name",
        "get_tag": "Get tag details",
        "list_branches": "List branches",
        "list_commits": "List commits",
        "list_releases": "List releases",
        "list_repository_collaborators": "List repository collaborators",
        "list_tags": "List tags",
        "push_files": "Push files to repository",
        "search_code": "Search code",
        "search_commits": "Search commits",
        "search_repositories": "Search repositories",
    }},
    {"key": "secret_protection", "label": "Secret protection", "tools": {
        "get_secret_scanning_alert": "Get secret scanning alert",
        "list_secret_scanning_alerts": "List secret scanning alerts",
        "update_secret_scanning_alert": "Update secret scanning alert",
    }},
    {"key": "security_advisories", "label": "Security advisories", "tools": {
        "get_global_security_advisory": "Get a global security advisory",
        "list_global_security_advisories": "List global security advisories",
        "list_org_repository_security_advisories": "List org repository security advisories",
        "list_repository_security_advisories": "List repository security advisories",
    }},
    {"key": "stargazers", "label": "Stargazers", "tools": {
        "list_starred_repositories": "List starred repositories",
        "star_repository": "Star repository",
        "unstar_repository": "Unstar repository",
    }},
    {"key": "users", "label": "Users", "tools": {
        "search_users": "Search users",
    }},
    {"key": "copilot_spaces", "label": "Copilot Spaces (remote)", "tools": {
        "get_copilot_space": "Get Copilot Space",
        "list_copilot_spaces": "List Copilot Spaces",
    }},
    {"key": "copilot_automations", "label": "Copilot automations", "tools": {}},
    {"key": "github_support_docs_search", "label": "Support docs (remote)", "tools": {
        "github_support_docs_search": "Search GitHub product and support documentation",
        "create_pull_request_with_copilot": "Delegate a task to the Copilot coding agent",
    }},
)

# AgentMesh REST-backed tools. These fill gaps in the official MCP catalog.
GITHUB_REST_TOOLS: tuple[dict[str, str], ...] = (
    {"name": "github_release_list", "description": "Releases and downloads - List releases for a repository."},
    {"name": "github_release_latest", "description": "Releases and downloads - Get the latest repository release."},
    {"name": "github_release_get", "description": "Releases and downloads - Get a release by tag."},
    {"name": "github_release_create", "description": "Releases and downloads - Create a release."},
    {"name": "github_release_update", "description": "Releases and downloads - Update a release."},
    {"name": "github_release_delete", "description": "Releases and downloads - Delete a release."},
    {"name": "github_release_asset_download", "description": "Releases and downloads - Download a release asset into AgentMesh storage."},
    {"name": "github_actions_artifact_list", "description": "Releases and downloads - List Actions artifacts."},
    {"name": "github_actions_artifact_download", "description": "Releases and downloads - Download an Actions artifact into AgentMesh storage."},
    {"name": "github_repo_archive_download", "description": "Releases and downloads - Download a repository zip or tar archive."},
    {"name": "github_package_list", "description": "Packages - List packages for a user, organization or repository."},
    {"name": "github_package_version_list", "description": "Packages - List versions of a package."},
    {"name": "github_package_delete", "description": "Packages - Delete a package or package version."},
    {"name": "github_package_restore", "description": "Packages - Restore a deleted package version."},
)

GITHUB_TOOLSET_OPTIONS: tuple[dict[str, str], ...] = tuple(
    {"key": item["key"], "label": item["label"]} for item in GITHUB_TOOLSETS
)


def github_mcp_tool_entries() -> list[dict[str, str]]:
    """Return every upstream MCP tool as a website catalog entry."""

    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for toolset in GITHUB_TOOLSETS:
        label = str(toolset["label"])
        for name, description in toolset["tools"].items():
            if name in seen:
                continue
            seen.add(name)
            entries.append(
                {"name": name, "description": f"{label} - {description}", "toolset": toolset["key"]}
            )
    return entries


def github_catalog_tools() -> list[dict[str, str]]:
    """Return the full GitHub tool catalog used by the website and MCP discovery."""

    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for name in GITHUB_LEGACY_TOOLS:
        seen.add(name)
        entries.append(
            {"name": name, "description": f"GitHub control - Legacy {name} alias.", "toolset": "legacy"}
        )
    rest_entries = [dict(item, toolset="files_and_packages") for item in GITHUB_REST_TOOLS]
    for entry in github_mcp_tool_entries() + rest_entries:
        if entry["name"] in seen:
            continue
        seen.add(entry["name"])
        entries.append(entry)
    return entries


def github_rest_tool_names() -> set[str]:
    return {str(item["name"]) for item in GITHUB_REST_TOOLS}
