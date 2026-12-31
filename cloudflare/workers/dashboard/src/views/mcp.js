/** MCP connections page (port of app/routers/dashboard.py GET /mcp). */

import { baseLayout, escapeHtml, projectUrlPrefix } from "../templates.js";
import { sbSelect } from "../supabase.js";

export async function renderMcp({
  supabaseUrl,
  serviceRoleKey,
  projectId,
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  currentProject = null,
  projectChoices = [],
  flashes = [],
  environment = "production",
  staticVersion = "0000000000",
}) {
  // Derive the URL prefix from the active project, not from the current URL:
  // project switching updates session.project_id while keeping the page path.
  const pfx = projectUrlPrefix(projectId) || projectPrefix || "";
  let keys = [];
  try {
    const rows = await sbSelect(
      supabaseUrl,
      serviceRoleKey,
      "api_keys",
      { select: "id,name,prefix,scopes,expires_at,revoked_at", filters: { project_id: `eq.${projectId}`, revoked_at: "is.null" }, order: "created_at.desc" }
    );
    const now = new Date().toISOString();
    keys = (Array.isArray(rows) ? rows : []).filter(
      (k) => !k.expires_at || k.expires_at > now
    );
  } catch (_) {}

  const mcpEndpoints = [
    { path: "/MCP", label: "All tools", integration: "default" },
    { path: "/Collab/MCP", label: "Colab", integration: "colab" },
    { path: "/GitHub/MCP", label: "GitHub", integration: "github" },
    { path: "/Drive/MCP", label: "Google Drive", integration: "drive" },
    { path: "/Package/MCP", label: "Packages", integration: "packages" },
    { path: "/UniversalAPI/MCP", label: "Universal API", integration: "universal_api" },
    { path: "/Sandbox/MCP", label: "Sandbox (compat)", integration: "sandbox" },
  ];

  const endpointsHtml = mcpEndpoints.map((ep) => {
    const fullUrl = `${baseUrl}${pfx}${ep.path}`;
    return `
      <tr>
        <td data-label="Label"><strong>${escapeHtml(ep.label)}</strong></td>
        <td data-label="Integration"><code>${escapeHtml(ep.integration)}</code></td>
        <td data-label="URL">
          <div class="copy-field">
            <code>${escapeHtml(fullUrl)}</code>
            <button type="button" class="btn btn-sm" data-copy="${escapeHtml(fullUrl)}">Copy</button>
          </div>
        </td>
      </tr>
    `;
  }).join("");

  const keysHtml = keys.map((k) => `
    <tr>
      <td data-label="Name"><strong>${escapeHtml(k.name)}</strong></td>
      <td data-label="Scopes"><code>${escapeHtml(k.scopes || "*")}</code></td>
      <td data-label="Prefix"><code>${escapeHtml(k.prefix || "sc_…")}</code></td>
      <td data-label="Expires">${k.expires_at ? escapeHtml(k.expires_at.slice(0, 19).replace("T", " ")) : "never"}</td>
    </tr>
  `).join("");

  const body = `
    <header class="page-head">
      <div>
        <p class="eyebrow">Agent &amp; API</p>
        <h1>MCP connections</h1>
        <p class="page-subtitle">Streamable HTTP Model Context Protocol endpoints for connecting AI agents to <code>${escapeHtml(projectId)}</code>.</p>
      </div>
      <div class="action-row">
        <a class="btn btn-sm" href="${escapeHtml(pfx)}/keys">Access keys</a>
        <a class="btn btn-sm btn-primary" href="${escapeHtml(pfx)}/agent-guide">Agent guide</a>
      </div>
    </header>

    <section class="card">
      <div class="card-head">
        <div>
          <h2>MCP endpoints</h2>
          <p>Use POST JSON-RPC 2.0 (<code>initialize</code>, <code>tools/list</code>, <code>tools/call</code>) or GET for status.</p>
        </div>
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th>Label</th><th>Integration</th><th>URL</th></tr></thead>
          <tbody>${endpointsHtml}</tbody>
        </table>
      </div>
    </section>

    <section class="card">
      <div class="card-head">
        <div>
          <h2>Active access keys</h2>
          <p>Use an access key as a Bearer token or <code>?token=</code> query parameter.</p>
        </div>
        <a class="btn btn-sm btn-ghost" href="${escapeHtml(pfx)}/keys">Manage keys</a>
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th>Name</th><th>Scopes</th><th>Prefix</th><th>Expires</th></tr></thead>
          <tbody>${keysHtml || '<tr><td colspan="4">No active keys yet. Create one under <a href="' + escapeHtml(pfx) + '/keys">Access keys</a>.</td></tr>'}</tbody>
        </table>
      </div>
    </section>
  `;

  return baseLayout({
    title: "MCP connections",
    currentPage: "mcp",
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix: pfx,
    currentProject,
    projectChoices,
    body,
    environment,
    staticVersion,
  });
}
