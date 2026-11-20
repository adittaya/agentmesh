# GitHub control reference

Research date: 2026-11-20. Sources are the official GitHub MCP repository and GitHub REST docs linked at the end of this file. This document is the authoritative inventory used to plan AgentMesh's GitHub controls. It lists what GitHub can expose, what AgentMesh already exposes, and the gaps that must be managed from the website.

## 1. Credential types and scopes

### 1.1 Fine-grained personal access token (recommended default)

A fine-grained PAT is bound to one resource owner (user or organization), selected repositories, and explicit permissions. It is the GitHub-recommended token type.

Important limitations:

- Cannot access GitHub Packages (classic PAT required).
- Cannot call the Checks API.
- Cannot access user-owned Projects.
- Cannot contribute to public repos where the user is not a member.
- Cannot contribute to repos where the user is an outside collaborator.
- Cannot access multiple organizations with one token.

Useful permission families:

| Area | Fine-grained permissions |
| --- | --- |
| Repository content and releases | `contents: read/write`, `metadata: read` |
| Issues and labels | `issues: read/write`, `labels: read/write` |
| Pull requests | `pull_requests: read/write` |
| Actions | `actions: read/write`, `artifact_metadata: read`, `workflows: write` (only when editing workflow files) |
| Discussions | `discussions: read/write` |
| Security | `security_events`, `vulnerability_alerts`, `secret_scanning_alerts`, `repository_advisories`, `dependabot_secrets` |
| Organization | `members`, `organization_projects`, `organization_hooks`, `organization_copilot_seat_management` |
| Account | `emails`, `profile`, `starring`, `gists`, `keys`, `gpg_keys` |

### 1.2 Classic PAT / OAuth scopes

A classic PAT grants every repository the owner can access. GitHub MCP filters classic PATs (`ghp_`) by granted scopes at startup; other token types rely on API enforcement.

| Scope | Enables |
| --- | --- |
| `(no scope)` | Public information only |
| `repo` | Full public/private repository read/write, statuses, invitations, collaborators, deployments, hooks, org projects |
| `repo:status` | Commit statuses |
| `repo_deployment` | Deployment statuses |
| `public_repo` | Public repositories only; starring public repos |
| `repo:invite` | Accept/decline repository invitations |
| `security_events` | Code scanning events |
| `admin:repo_hook` / `write:repo_hook` / `read:repo_hook` | Repository webhooks |
| `admin:org` / `write:org` / `read:org` | Organization teams, members, projects |
| `admin:public_key` / `write:public_key` / `read:public_key` | Public keys |
| `admin:org_hook` | Organization webhooks |
| `gist` | Create/update gists |
| `notifications` | Notifications and thread subscriptions |
| `user` / `read:user` / `user:email` / `user:follow` | Profile, email, following |
| `project` / `read:project` | User/organization Projects |
| `delete_repo` | Delete repositories |
| `write:packages` | Publish packages |
| `read:packages` | Download/install packages |
| `delete:packages` | Delete packages (also needs `read:packages`) |
| `admin:gpg_key` / `write:gpg_key` / `read:gpg_key` | GPG keys |
| `codespace` | Codespaces |
| `workflow` | Add/update Actions workflow files |
| `read:audit_log` | Audit log |
| `offline_access` | Expiring access + refresh tokens |

Scope guidance: start with `repo`, `read:org`, `notifications`, `read:packages`, `write:packages`, `delete:packages`, `workflow` only when required. `read:packages` is mandatory for package browsing/downloads; `delete:packages` adds deletion; `write:packages` adds publishing/restore.

## 2. GitHub MCP remote server configuration

Upstream endpoint: `https://api.githubcopilot.com/mcp/`.

Headers that AgentMesh must be able to forward from website-managed settings:

| Header | Effect |
| --- | --- |
| `X-MCP-Toolsets` | Comma-separated toolsets. Empty means default toolsets. |
| `X-MCP-Tools` | Comma-separated individual tools. Invalid names fail server startup. |
| `X-MCP-Exclude-Tools` | Comma-separated tools to remove. |
| `X-MCP-Readonly` | Only read tools are offered. |
| `X-MCP-Lockdown` | Hide public content from authors without push access. Best-effort filter, not an authorization boundary. |
| `X-MCP-Insiders` | Early-access tools and features. |
| `X-MCP-Features` | Opt-in feature flags, e.g. skills. |

URL forms: `/`, `/readonly`, `/insiders`, `/readonly/insiders`, `/x/all`, `/x/all/readonly`, `/x/{toolset}`, `/x/{toolset}/readonly`.

Default toolsets when nothing is configured: `context`, `repos`, `issues`, `pull_requests`, `users`.

All toolsets: `context`, `actions`, `code_quality`, `code_security`, `copilot`, `copilot_automations`, `copilot_issue_intents`, `dependabot`, `discussions`, `gists`, `git`, `governance`, `issues`, `labels`, `notifications`, `orgs`, `projects`, `pull_requests`, `repos`, `secret_protection`, `security_advisories`, `stargazers`, `users`. Remote-only: `copilot_spaces`, `github_support_docs_search`. Special: `all`, `default`.

## 3. Official GitHub MCP tool catalog

99 unique tool names appear in the official README (including remote-only tools). `get_label` appears in both `issues` and `labels` and is listed once below.

### Actions
| Tool | Purpose |
| --- | --- |
| `actions_get` | Get details of workflows, runs, jobs, artifacts |
| `actions_list` | List workflows |
| `actions_run_trigger` | Trigger a workflow |
| `get_job_logs` | Get job logs |

### Code quality / security
| Tool | Purpose |
| --- | --- |
| `get_code_quality_finding` | Get code quality finding |
| `get_code_scanning_alert` | Get code scanning alert |
| `list_code_scanning_alerts` | List code scanning alerts |
| `update_code_scanning_alert` | Update code scanning alert |
| `get_dependabot_alert` | Get Dependabot alert |
| `list_dependabot_alerts` | List Dependabot alerts |
| `update_dependabot_alert` | Update Dependabot alert |
| `get_secret_scanning_alert` | Get secret scanning alert |
| `list_secret_scanning_alerts` | List secret scanning alerts |
| `update_secret_scanning_alert` | Update secret scanning alert |

### Context / users / organizations
| Tool | Purpose |
| --- | --- |
| `get_me` | Current user profile |
| `get_team_members` | Team members |
| `get_teams` | Teams |
| `ui_get` | UI data |
| `search_users` | Search users |
| `search_orgs` | Search organizations |
| `list_repository_collaborators` | Repository collaborators |

### Copilot (remote extras marked)
| Tool | Purpose |
| --- | --- |
| `assign_copilot_to_issue` | Assign Copilot to an issue |
| `request_copilot_review` | Request Copilot review |
| `assign_copilot_to_issue_with_intent` | Assign Copilot with intent metadata |
| `create_pull_request_with_copilot` | Remote-only: delegate a task to Copilot coding agent |
| `get_copilot_space` | Remote-only: get Copilot Space |
| `list_copilot_spaces` | Remote-only: list Copilot Spaces |
| `github_support_docs_search` | Remote-only: search GitHub support docs |

### Discussions / gists / governance / projects
| Tool | Purpose |
| --- | --- |
| `discussion_comment_write` | Manage discussion comments |
| `get_discussion` | Get discussion |
| `get_discussion_comments` | Get discussion comments |
| `list_discussion_categories` | List categories |
| `list_discussions` | List discussions |
| `create_gist` / `get_gist` / `list_gists` / `update_gist` | Manage gists |
| `create_repository_ruleset` / `repository_ruleset_read` | Manage rulesets |
| `custom_properties_read` / `custom_properties_write` | Manage custom properties |
| `projects_get` / `projects_list` / `projects_write` | Manage Projects |

### Issues / labels
| Tool | Purpose |
| --- | --- |
| `add_issue_comment` | Comment on issue/PR |
| `get_label` | Get label |
| `issue_read` | Get issue |
| `issue_write` | Create/update issue or PR |
| `list_issue_fields` / `list_issue_types` / `list_issues` | List issue metadata and issues |
| `search_issues` | Search issues |
| `sub_issue_write` | Change sub-issue |
| `update_issue_comment` | Update comment |
| `label_write` | Write labels |
| `list_label` | List labels |

### Notifications
`dismiss_notification`, `get_notification_details`, `list_notifications`, `manage_notification_subscription`, `manage_repository_notification_subscription`, `mark_all_notifications_read`.

### Pull requests
`add_comment_to_pending_review`, `add_reply_to_pull_request_comment`, `create_pull_request`, `list_pull_requests`, `merge_pull_request`, `pull_request_read`, `pull_request_review_write`, `search_pull_requests`, `update_pull_request`, `update_pull_request_branch`.

### Repositories / Git
`create_branch`, `create_or_update_file`, `create_repository`, `delete_file`, `delete_repository`, `fork_repository`, `get_commit`, `get_file_contents`, `get_tag`, `get_repository_tree`, `list_branches`, `list_commits`, `list_tags`, `push_files`, `search_code`, `search_commits`, `search_repositories`.

### Releases (official MCP)
| Tool | Purpose |
| --- | --- |
| `list_releases` | List releases (not plain tags) |
| `get_latest_release` | Latest release |
| `get_release_by_tag` | Release by tag |

### Security advisories / stargazers
`get_global_security_advisory`, `list_global_security_advisories`, `list_org_repository_security_advisories`, `list_repository_security_advisories`, `list_starred_repositories`, `star_repository`, `unstar_repository`.

## 4. REST endpoints AgentMesh must be able to call

The official MCP server does not expose GitHub Packages tools and does not stream binary release assets or Actions artifacts into AgentMesh storage. These must be first-class AgentMesh REST-backed tools.

### Releases and downloads
| Method | Endpoint | Purpose |
| --- | --- | --- |
| GET | `/repos/{owner}/{repo}/releases` | List releases |
| GET | `/repos/{owner}/{repo}/releases/latest` | Latest release |
| GET | `/repos/{owner}/{repo}/releases/tags/{tag}` | Release by tag |
| GET | `/repos/{owner}/{repo}/releases/{release_id}` | Release by id |
| POST | `/repos/{owner}/{repo}/releases` | Create release |
| PATCH | `/repos/{owner}/{repo}/releases/{release_id}` | Update release |
| DELETE | `/repos/{owner}/{repo}/releases/{release_id}` | Delete release |
| GET | `/repos/{owner}/{repo}/releases/{release_id}/assets` | List assets |
| POST | `/releases/{release_id}/assets` on `uploads.github.com` | Upload asset |
| GET | `/repos/{owner}/{repo}/releases/assets/{asset_id}` with `Accept: application/octet-stream` | Download asset (200 or 302) |
| PATCH / DELETE | `/repos/{owner}/{repo}/releases/assets/{asset_id}` | Update/delete asset |
| GET | `/repos/{owner}/{repo}/tags` | Plain tags |

### Actions artifacts
| Method | Endpoint | Purpose |
| --- | --- | --- |
| GET | `/repos/{owner}/{repo}/actions/artifacts` | List artifacts |
| GET | `/repos/{owner}/{repo}/actions/runs/{run_id}/artifacts` | Artifacts for a run |
| GET | `/repos/{owner}/{repo}/actions/artifacts/{artifact_id}` | Artifact metadata |
| GET | `/repos/{owner}/{repo}/actions/artifacts/{artifact_id}/zip` | Download zip (302) |
| DELETE | `/repos/{owner}/{repo}/actions/artifacts/{artifact_id}` | Delete artifact |

### GitHub Packages (classic PAT only)
| Method | Endpoint | Scope |
| --- | --- | --- |
| GET | `/user/packages`, `/users/{username}/packages`, `/orgs/{org}/packages`, `/repos/{owner}/{repo}/packages` | `read:packages` |
| GET | `/user/packages/{type}/{name}` and user/org/repo variants | `read:packages` |
| GET | `/user/packages/{type}/{name}/versions` and user/org/repo variants | `read:packages` |
| DELETE | `/user/packages/{type}/{name}` and user/org variants | `read:packages` + `delete:packages` |
| POST | `/user/packages/{type}/{name}/versions/{id}/restore` and user/org variants | `read:packages` + `write:packages` |

Package metadata/download requires `read:packages`; delete requires `read:packages` + `delete:packages`; restore requires `read:packages` + `write:packages`. Fine-grained PATs cannot access Packages.

## 5. AgentMesh gap analysis and website controls

Current AgentMesh support (before this change):

- Public `/GitHub/MCP` proxies any tool name to the official remote MCP server using the active website PAT, with legacy config fallback.
- Only four catalog tools were declared: `github_repo_read`, `github_issue_manage`, `github_pr_manage`, `github_actions_inspect`. Unknown upstream names still worked through the fallback handler but had no per-tool switch.
- No toolset/header controls, no release asset or Actions artifact download into AgentMesh storage, and no GitHub Packages tools.
- Authenticated REST route did not apply the active website connection; only legacy integration config was used.

Required website-managed controls:

1. **Full tool catalog** - all official MCP tools plus AgentMesh REST tools listed as individual, named switches in `/connections`.
2. **Toolset controls** - website fields for `X-MCP-Toolsets`, `X-MCP-Tools`, `X-MCP-Exclude-Tools`, read-only, lockdown, insiders, and features.
3. **Scope guidance** - classic and fine-grained scope hints shown next to the PAT field, including the Packages classic-PAT requirement.
4. **Release/download tools** - list/latest/get release, download release asset into AgentMesh file storage, download Actions artifact into AgentMesh file storage, repository archive download.
5. **Package tools** - list packages and package versions, delete and restore package versions, all via the active classic PAT.
6. **Active credential consistency** - both public MCP and authenticated REST routes must resolve the active website connection while preserving legacy config fallback.
7. **Legacy compatibility** - keep `/GitHub/MCP` URL, the four legacy catalog names, unknown-tool passthrough, `-32001`/`-32002`/`-32003` error codes, and legacy config fallback.

## 6. Sources

- GitHub MCP server README: https://github.com/github/github-mcp-server/blob/main/README.md
- Remote server configuration and headers: https://github.com/github/github-mcp-server/blob/main/docs/remote-server.md
- Personal access tokens and fine-grained limitations: https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens
- OAuth/classic PAT scopes: https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps
- Releases REST: https://docs.github.com/en/rest/releases/releases
- Release assets REST: https://docs.github.com/en/rest/releases/assets
- Actions artifacts REST: https://docs.github.com/en/rest/actions/artifacts
- Packages REST: https://docs.github.com/en/rest/packages/packages
