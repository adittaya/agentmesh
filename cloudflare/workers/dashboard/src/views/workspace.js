/**
 * Workspace management pages for the Cloudflare Dashboard Worker.
 * Port of app/routers/workspace_pages.py (/sandboxes, /orchestration, /github, /universal-api, /packages).
 */

import { baseLayout, escapeHtml } from "../templates.js";
import { sbSelect } from "../supabase.js";

export async function renderWorkspacePage({
  env,
  ctx,
  projectId,
  page,
}) {
  const { projectPrefix, baseUrl, csrfToken, flashes, environment, staticVersion } = ctx;
  const pfx = projectPrefix || "";

  let integration = null;
  let permissions = [];
  let connections = [];
  try {
    const intKey = page === "github" ? "github_mcp" : page === "universal-api" ? "universal_api" : page === "packages" ? "package_mcp" : page;
    const [intRows, permRows, connRows] = await Promise.all([
      sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "integrations", {
        select: "id,key,name,type,description,endpoint,enabled,status,last_error",
        filters: { project_id: `eq.${projectId}`, key: `eq.${intKey}` },
        limit: 1,
      }).catch(() => []),
      sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "tool_permissions", {
        select: "tool_name,enabled",
        filters: { project_id: `eq.${projectId}`, integration_key: `eq.${intKey}` },
        limit: 500,
      }).catch(() => []),
      sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", {
        select: "id,provider,label,account,is_active,is_enabled,status",
        filters: { project_id: `eq.${projectId}` },
        limit: 50,
      }).catch(() => []),
    ]);
    integration = Array.isArray(intRows) && intRows[0] ? intRows[0] : null;
    permissions = Array.isArray(permRows) ? permRows : [];
    connections = Array.isArray(connRows) ? connRows : [];
  } catch (_) {}

  const enabledCount = permissions.filter((p) => p.enabled !== false).length;
  let title = "Workspace";
  let currentPage = page;
  let endpointPath = "/MCP";
  let heading = "Workspace";
  let subtitle = "";
  let extra = "";

  if (page === "github") {
    title = "GitHub MCP";
    endpointPath = `${pfx}/GitHub/MCP`;
    heading = "GitHub MCP";
    subtitle = "Repository, issue, PR, workflow, and release tools served from Cloudflare.";
    const ghConns = connections.filter((c) => c.provider === "github");
    extra = `
      <section class="card mb-4">
        <div class="card-head"><div><h2>Connected GitHub accounts</h2><p>${ghConns.length} stored for project <code>${escapeHtml(projectId)}</code></p></div><a class="btn btn-sm" href="${escapeHtml(pfx)}/connections#github-config">Manage</a></div>
        <div class="card-body">
          ${ghConns.length ? ghConns.map((c) => `<div class="list-item"><div><strong>${escapeHtml(c.label || c.account || "GitHub")}</strong> <code>${escapeHtml(c.account || "")}</code></div><span class="status-label ${c.is_enabled ? "status-ok" : "status-warn"}">${c.is_enabled ? "Enabled" : "Disabled"}</span></div>`).join("") : `<p class="hint">No GitHub accounts connected yet. Add one under Connected accounts.</p>`}
        </div>
      </section>
    `;
  } else if (page === "universal-api") {
    title = "Universal API";
    endpointPath = `${pfx}/UniversalAPI/MCP`;
    heading = "Universal API Gateway";
    subtitle = "Unified API proxy routed through Cloudflare Workers.";
    extra = `
      <section class="card mb-4">
        <div class="card-head"><div><h2>API routes</h2></div></div>
        <div class="card-body stack">
          <div class="field"><span class="field-label">Catalogue</span><code>GET ${escapeHtml(baseUrl)}/api/v1/universal-api/endpoints</code></div>
          <div class="field"><span class="field-label">Proxy Call</span><code>POST ${escapeHtml(baseUrl)}/api/v1/universal-api/call</code></div>
          <div class="field"><span class="field-label">Health</span><code>POST ${escapeHtml(baseUrl)}/api/v1/universal-api/health</code></div>
        </div>
      </section>
    `;
  } else if (page === "packages") {
    title = "Packages";
    endpointPath = `${pfx}/Package/MCP`;
    heading = "Packages";
    subtitle = "Build, inspect, and publish package artifacts through Cloudflare & S3-compatible storage.";
  }

  const endpointUrl = `${baseUrl}${endpointPath}`;
  const isEnabled = integration ? Boolean(integration.enabled) : true;
  const body = `
    <header class="page-head">
      <div>
        <p class="eyebrow">Workspace</p>
        <h1>${escapeHtml(heading)}</h1>
        <p class="page-subtitle">${escapeHtml(subtitle)}</p>
      </div>
      <div class="action-row">
        <a class="btn btn-sm" href="${escapeHtml(pfx)}/integrations">Integrations</a>
        <a class="btn btn-sm" href="${escapeHtml(pfx)}/mcp">MCP Setup</a>
      </div>
    </header>
    <section class="card mb-4">
      <div class="card-head">
        <div><h2>MCP endpoint</h2><p>${permissions.length ? `${enabledCount} / ${permissions.length} tool permissions enabled` : "Edge-ready endpoint"}</p></div>
        <span class="status-label ${isEnabled ? "status-ok" : "status-warn"}">${isEnabled ? "Enabled" : "Disabled"}</span>
      </div>
      <div class="card-body stack">
        <div class="field">
          <span class="field-label">URL</span>
          <div class="copy-field"><code>${escapeHtml(endpointUrl)}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(endpointUrl)}">Copy</button></div>
        </div>
        ${integration?.last_error ? `<p class="hint text-danger">${escapeHtml(integration.last_error)}</p>` : ""}
      </div>
    </section>
    ${extra}
    ${permissions.length ? `
      <section class="card">
        <div class="card-head"><div><h2>Tool permissions (${permissions.length})</h2></div></div>
        <div class="table-responsive">
          <table class="table">
            <thead><tr><th>Tool</th><th>Status</th></tr></thead>
            <tbody>
              ${permissions.slice(0, 120).map((p) => `<tr><td><code>${escapeHtml(p.tool_name)}</code></td><td><span class="status-label ${p.enabled !== false ? "status-ok" : "status-warn"}">${p.enabled !== false ? "Enabled" : "Disabled"}</span></td></tr>`).join("")}
            </tbody>
          </table>
        </div>
      </section>
    ` : ""}
  `;

  return baseLayout({
    title,
    currentPage,
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix: pfx,
    body,
    environment,
    staticVersion,
  });
}
