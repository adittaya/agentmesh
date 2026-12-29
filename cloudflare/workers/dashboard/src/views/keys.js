/** Keys page (port of app/routers/dashboard.py GET /keys). */

import { baseLayout, escapeHtml } from "../templates.js";
import { sbSelect } from "../supabase.js";

export async function renderKeys({
  supabaseUrl,
  serviceRoleKey,
  projectId,
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  flashes = [],
  newKey = null,
  environment = "production",
  staticVersion = "0000000000",
}) {
  let rows = [];
  try {
    rows = await sbSelect(
      supabaseUrl,
      serviceRoleKey,
      "api_keys",
      { select: "*", filters: { project_id: "eq." + projectId }, order: "created_at.desc" }
    );
  } catch (_) {}
  const now = new Date().toISOString();
  const keys = (Array.isArray(rows) ? rows : []).map((k) => ({
    ...k,
    status: k.revoked_at || (k.expires_at && k.expires_at <= now) ? "revoked" : "active",
  }));

  const expiryOptions = ["1h", "24h", "7d", "30d", "90d", "never"];
  const scopeOptions = ["*", "sandbox", "files", "orchestrate", "integrations", "colab", "universal_api", "admin"];

  const keysHtml = keys
    .map(
      (k) => `
      <tr>
        <td>${escapeHtml(k.name)}</td>
        <td><span class="badge bg-${k.status === "active" ? "success" : "danger"}">${escapeHtml(k.status)}</span></td>
        <td>${escapeHtml(k.scopes || "*")}</td>
        <td>${escapeHtml(k.expires_at || "never")}</td>
        <td>${timeago(k.created_at)}</td>
        <td>
          <form method="POST" action="${projectPrefix}/dashboard/keys/${escapeHtml(k.id)}/revoke" class="d-inline" onsubmit="return confirm('Revoke this key?')">
            <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
            <button type="submit" class="btn btn-sm btn-danger">Revoke</button>
          </form>
        </td>
      </tr>
    `
    )
    .join("");

  let newKeyHtml = "";
  if (newKey) {
    newKeyHtml = `
      <div class="alert alert-success" role="alert">
        <strong>New key created:</strong> <code class="text-break">${escapeHtml(newKey.raw)}</code><br>
        <small>MCP URL: <code>${escapeHtml(newKey.mcpUrl || "")}</code></small>
      </div>
    `;
  }

  const body = `
    ${newKeyHtml}
    <h2>Access Keys</h2>
    <form method="POST" action="${projectPrefix}/dashboard/keys">
      <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
      <div class="row mb-3">
        <div class="col-md-4">
          <input type="text" name="name" class="form-control" placeholder="Key name" required>
        </div>
        <div class="col-md-3">
          <select name="expires_in" class="form-select">
            ${expiryOptions.map((e) => `<option value="${escapeHtml(e)}">${escapeHtml(e)}</option>`).join("")}
          </select>
        </div>
        <div class="col-md-4">
          <select name="scopes" class="form-select" multiple>
            ${scopeOptions.map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`).join("")}
          </select>
        </div>
        <div class="col-md-1">
          <button type="submit" class="btn btn-primary w-100">Create</button>
        </div>
      </div>
    </form>
    <div class="table-responsive mt-3">
      <table class="table">
        <thead><tr><th>Name</th><th>Status</th><th>Scopes</th><th>Expires</th><th>Created</th><th>Actions</th></tr></thead>
        <tbody>${keysHtml || "<tr><td colspan='6'>No keys yet.</td></tr>"}</tbody>
      </table>
    </div>
  `;

  return baseLayout({
    title: "Access Keys",
    currentPage: "keys",
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix,
    body,
    environment,
    staticVersion,
  });
}

function timeago(value) {
  if (!value) return "-";
  const d = new Date(value);
  if (isNaN(d.getTime())) return "-";
  const seconds = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
  if (seconds < 45) return "just now";
  if (seconds < 3600) return Math.floor(seconds / 60) + "m ago";
  if (seconds < 86400) return Math.floor(seconds / 3600) + "h ago";
  if (seconds < 86400 * 30) return Math.floor(seconds / 86400) + "d ago";
  return d.toLocaleDateString();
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
