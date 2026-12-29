/** MCP page (port of app/routers/dashboard.py GET /mcp). */

import { baseLayout, escapeHtml } from "../templates.js";

export async function renderMcp({
  supabaseUrl,
  serviceRoleKey,
  projectId,
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  flashes = [],
  environment = "production",
  staticVersion = "0000000000",
}) {
  let keys = [];
  let endpoints = [];
  try {
    const rows = await supabaseSelect(
      supabaseUrl,
      serviceRoleKey,
      "api_keys",
      { select: "*", filters: { project_id: `eq.${projectId}`, revoked_at: "is.null" }, order: "created_at.desc" }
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
    { path: "/Drive/MCP", label: "Drive", integration: "drive" },
  ];

  const endpointsHtml = mcpEndpoints
    .map(
      (ep) => `
      <tr>
        <td><code>${escapeHtml(ep.path)}</code></td>
        <td>${escapeHtml(ep.label)}</td>
        <td>${escapeHtml(ep.integration)}</td>
        <td><code>${escapeHtml(baseUrl + projectPrefix + ep.path)}</code></td>
      </tr>
    `
    )
    .join("");

  const keysHtml = keys
    .map(
      (k) => `
      <tr>
        <td>${escapeHtml(k.name)}</td>
        <td>${escapeHtml(k.scopes || "*")}</td>
        <td><code>sc_...</code></td>
        <td>${escapeHtml(k.expires_at || "never")}</td>
      </tr>
    `
    )
    .join("");

  const body = `
    <h2>MCP Endpoints</h2>
    <p>Model Context Protocol endpoints for connecting AI agents to AgentMesh.</p>
    <div class="table-responsive">
      <table class="table">
        <thead><tr><th>Path</th><th>Label</th><th>Integration</th><th>URL</th></tr></thead>
        <tbody>${endpointsHtml}</tbody>
      </table>
    </div>

    <h3 class="mt-4">Active Access Keys</h3>
    <div class="table-responsive">
      <table class="table">
        <thead><tr><th>Name</th><th>Scopes</th><th>Key (prefix)</th><th>Expires</th></tr></thead>
        <tbody>${keysHtml || "<tr><td colspan='4'>No active keys.</td></tr>"}</tbody>
      </table>
    </div>
    <p class="text-muted small">Use an access key as a Bearer token or MCP capability URL to connect agents.</p>
  `;

  return baseLayout({
    title: "MCP",
    currentPage: "mcp",
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix,
    body,
    environment,
    staticVersion,
  });
}

async function supabaseSelect(supabaseUrl, serviceRoleKey, table, opts = {}) {
  const { select = "*", filters = {}, order = null, limit = null } = opts;
  const params = { select };
  for (const [k, v] of Object.entries(filters)) params[k] = v;
  if (order) params.order = order;
  if (limit) params.limit = String(limit);
  const base = supabaseUrl.replace(/\/+$/, "") + "/rest/v1/" + table;
  const url = new URL(base);
  for (const [k, v] of Object.entries(params)) url.searchParams.set(k, String(v));
  const resp = await fetch(url.toString(), {
    headers: {
      apikey: serviceRoleKey,
      Authorization: "Bearer " + serviceRoleKey,
      Accept: "application/json",
      Prefer: "return=representation",
    },
  });
  if (!resp.ok) return [];
  return resp.json();
}
