/** Access keys page (port of app/routers/dashboard.py GET /keys). */

import { baseLayout, escapeHtml, timeago } from "../templates.js";
import { sbSelect } from "../supabase.js";

export async function renderKeys({
  supabaseUrl,
  serviceRoleKey,
  projectId,
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  currentProject = null,
  projectChoices = [],
  flashes = [],
  newKey = null,
  environment = "production",
  staticVersion = "0000000000",
}) {
  const pfx = projectPrefix || "";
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
  const activeCount = keys.filter((k) => k.status === "active").length;

  const expiryOptions = [
    ["1h", "1 hour"],
    ["24h", "24 hours"],
    ["7d", "7 days"],
    ["30d", "30 days"],
    ["90d", "90 days"],
    ["never", "Never expires"],
  ];
  const scopeOptions = ["*", "sandbox", "files", "orchestrate", "integrations", "colab", "universal_api", "ai_gateway", "admin"];

  const keysHtml = keys.map((k) => `
    <tr>
      <td data-label="Name"><strong>${escapeHtml(k.name)}</strong><br><code>${escapeHtml(k.prefix || "sc_…")}</code></td>
      <td data-label="Status"><span class="status-label ${k.status === "active" ? "status-ok" : "status-bad"}">${escapeHtml(k.status)}</span></td>
      <td data-label="Scopes"><code>${escapeHtml(k.scopes || "*")}</code></td>
      <td data-label="Expires">${k.expires_at ? escapeHtml(k.expires_at.slice(0, 19).replace("T", " ")) : "never"}</td>
      <td data-label="Created">${escapeHtml(timeago(k.created_at))}</td>
      <td data-label="Actions">
        ${k.status === "active" ? `
          <form method="post" action="${escapeHtml(pfx)}/dashboard/keys/${encodeURIComponent(k.id)}/revoke" onsubmit="return confirm('Revoke this key?')">
            <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
            <button type="submit" class="btn btn-sm btn-danger">Revoke</button>
          </form>
        ` : `<span class="hint">—</span>`}
      </td>
    </tr>
  `).join("");

  const newKeyHtml = newKey ? `
    <section class="card">
      <div class="card-head">
        <div>
          <h2>New key created</h2>
          <p>Copy this secret now — it will not be displayed again.</p>
        </div>
        <span class="status-label status-ok">Active</span>
      </div>
      <div class="card-body stack">
        <div class="field">
          <span class="field-label">Access key</span>
          <div class="copy-field">
            <code>${escapeHtml(newKey.raw)}</code>
            <button type="button" class="btn btn-sm" data-copy="${escapeHtml(newKey.raw)}">Copy</button>
          </div>
        </div>
        <div class="field">
          <span class="field-label">AI profile base URLs</span>
          <p class="hint">Each AI profile exposes its own base URL at <code>${escapeHtml(baseUrl)}/${escapeHtml(projectId)}/p/{profile-slug}/v1</code>. Open <a href="${escapeHtml(pfx)}/ai/profiles">AI profiles</a> to copy a profile base URL and mint a bearer token for it.</p>
        </div>
      </div>
    </section>
  ` : "";

  const body = `
    <header class="page-head">
      <div>
        <p class="eyebrow">Agent &amp; API</p>
        <h1>Access keys</h1>
        <p class="page-subtitle">Least-privilege bearer credentials for AI infrastructure for <code>${escapeHtml(projectId)}</code>. Tokens authenticate against AI profile base URLs — MCP endpoints are public and need no key.</p>
        <p class="status-summary">
          <span class="status-label status-ok">${activeCount} active</span>
          <span class="status-label">${keys.length} total</span>
        </p>
      </div>
      <div class="action-row">
        <a class="btn btn-sm" href="${escapeHtml(pfx)}/mcp">MCP setup</a>
        <a class="btn btn-sm btn-ghost" href="${escapeHtml(pfx)}/security">Security</a>
      </div>
    </header>

    ${newKeyHtml}

    <section class="card">
      <div class="card-head">
        <div>
          <h2>Create access key</h2>
          <p>Keys are SHA-256 hashed in Supabase and can be revoked immediately.</p>
        </div>
      </div>
      <div class="card-body">
        <form method="post" action="${escapeHtml(pfx)}/keys" class="form">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <div class="form-grid">
            <div class="field">
              <label for="key-name">Key name</label>
              <input id="key-name" type="text" name="name" class="input" placeholder="e.g. Claude Code / Codex" required>
            </div>
            <div class="field">
              <label for="key-expiry">Expiration</label>
              <select id="key-expiry" name="expires_in" class="input">
                ${expiryOptions.map(([val, label]) => `<option value="${escapeHtml(val)}"${val === "30d" ? " selected" : ""}>${escapeHtml(label)}</option>`).join("")}
              </select>
            </div>
            <div class="field">
              <label for="key-scopes">Scopes</label>
              <select id="key-scopes" name="scopes" class="input" multiple>
                ${scopeOptions.map((s) => `<option value="${escapeHtml(s)}"${s === "*" ? " selected" : ""}>${escapeHtml(s)}</option>`).join("")}
              </select>
              <p class="hint">Hold Ctrl/Cmd to pick multiple scopes, or leave <code>*</code> for full project access.</p>
            </div>
          </div>
          <div class="action-row mt-3">
            <button type="submit" class="btn btn-primary">Create key</button>
          </div>
        </form>
      </div>
    </section>

    <section class="card">
      <div class="card-head">
        <div>
          <h2>Issued keys</h2>
          <p>Revoking a key blocks AI infrastructure API access immediately.</p>
        </div>
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th>Name</th><th>Status</th><th>Scopes</th><th>Expires</th><th>Created</th><th>Actions</th></tr></thead>
          <tbody>${keysHtml || '<tr><td colspan="6">No keys yet. Create one above.</td></tr>'}</tbody>
        </table>
      </div>
    </section>
  `;

  return baseLayout({
    title: "Access keys",
    currentPage: "keys",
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
