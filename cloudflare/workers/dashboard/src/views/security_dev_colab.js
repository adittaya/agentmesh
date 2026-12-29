/** Security page, developer page, and Colab workspace page. */

import { baseLayout, escapeHtml } from "../templates.js";
import { sbSelect } from "../supabase.js";

export async function renderSecurity({
  supabaseUrl,
  serviceRoleKey,
  projectId,
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  flashes = [],
  currentProject = null,
  projectChoices = [],
  environment = "production",
  staticVersion = "0000000000",
}) {
  const pfx = projectPrefix || "";
  let keys = [], connections = [], integrations = [];
  try {
    const [keyRows, connRows, intRows] = await Promise.all([
      sbSelect(supabaseUrl, serviceRoleKey, "api_keys", { select: "id,name,prefix,revoked_at,expires_at", filters: { project_id: `eq.${projectId}` } }).catch(() => []),
      sbSelect(supabaseUrl, serviceRoleKey, "provider_connections", { select: "id,provider,label,account,is_active,is_enabled,status", filters: { project_id: `eq.${projectId}` } }).catch(() => []),
      sbSelect(supabaseUrl, serviceRoleKey, "integrations", { select: "id,key,name,enabled,status", filters: { project_id: `eq.${projectId}` } }).catch(() => []),
    ]);
    const now = new Date().toISOString();
    keys = (Array.isArray(keyRows) ? keyRows : []).map((k) => ({
      ...k,
      status: k.revoked_at || (k.expires_at && k.expires_at <= now) ? "revoked" : "active",
    }));
    connections = Array.isArray(connRows) ? connRows : [];
    integrations = Array.isArray(intRows) ? intRows : [];
  } catch (_) {}

  const body = `
    <header class="page-head">
      <div>
        <p class="eyebrow">Settings</p>
        <h1>Security center</h1>
        <p class="page-subtitle">Review access for the active project.</p>
        <p class="status-summary">
          <span class="status-label status-ok">${keys.length} key${keys.length === 1 ? "" : "s"}</span>
          <span class="status-label">${connections.length} account${connections.length === 1 ? "" : "s"}</span>
          <span class="status-label">${integrations.length} service${integrations.length === 1 ? "" : "s"}</span>
        </p>
      </div>
      <div class="action-row">
        <a class="btn" href="${escapeHtml(pfx)}/keys">Access keys</a>
        <a class="btn" href="${escapeHtml(pfx)}/connections">Connected accounts</a>
      </div>
    </header>
    <section class="card" aria-labelledby="sec-keys">
      <div class="card-head"><div><h2 id="sec-keys">1 · Keys with access</h2><p>Revoke a key to cut access immediately.</p></div><span class="badge">${keys.length}</span></div>
      <div class="list">
        ${keys.map((k) => `<article class="list-item"><div class="list-main"><span class="status-dot ${k.status === "active" ? "status-active" : "status-error"}"></span><div><strong>${escapeHtml(k.name)}</strong><code>${escapeHtml(k.prefix || "sc_…")}</code><div class="list-meta"><span>${escapeHtml(k.status)}</span><span>${k.expires_at ? `expires ${escapeHtml(k.expires_at.slice(0, 19).replace("T", " "))}` : "never expires"}</span></div></div></div><div class="list-actions">${k.status === "active" ? `<form method="post" action="${escapeHtml(pfx)}/dashboard/keys/${encodeURIComponent(k.id)}/revoke"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><button type="submit" class="btn btn-danger btn-sm">Revoke</button></form>` : ""}<a class="btn btn-sm btn-ghost" href="${escapeHtml(pfx)}/keys">Details</a></div></article>`).join("") || `<div class="empty"><strong>No keys yet</strong><p>Create one from <a href="${escapeHtml(pfx)}/keys">Access keys</a>.</p><a class="btn btn-sm btn-primary" href="${escapeHtml(pfx)}/keys">Create a key</a></div>`}
      </div>
    </section>
    <section class="card" aria-labelledby="sec-accounts">
      <div class="card-head"><div><h2 id="sec-accounts">2 · Connected accounts</h2><p>Provider credentials stay on the server.</p></div><span class="badge">${connections.length}</span></div>
      <div class="list">
        ${connections.map((c) => `<article class="list-item"><div class="list-main"><span class="status-dot ${c.is_enabled ? "status-active" : "status-error"}"></span><div><strong>${escapeHtml(c.label || c.provider)}</strong><div class="list-meta"><span>${escapeHtml(c.provider)}</span><span>${c.is_enabled ? "Enabled" : "Disabled"}</span><span>${c.is_active ? "Active" : "Inactive"}</span></div></div></div><div class="list-actions"><a class="btn btn-sm btn-ghost" href="${escapeHtml(pfx)}/connections">Manage</a></div></article>`).join("") || `<div class="empty"><strong>No connected accounts</strong><p>Connect Google or GitHub from <a href="${escapeHtml(pfx)}/connections">Connected accounts</a>.</p><a class="btn btn-sm btn-primary" href="${escapeHtml(pfx)}/connections">Connect an account</a></div>`}
      </div>
    </section>
    <section class="card" aria-labelledby="sec-services">
      <div class="card-head"><div><h2 id="sec-services">3 · Services</h2><p>Turn a service off to block all of its tools.</p></div></div>
      <div class="list">
        ${integrations.map((i) => `<article class="list-item"><div class="list-main"><span class="status-dot ${i.enabled ? "status-active" : "status-error"}"></span><div><strong>${escapeHtml(i.name)}</strong><div class="list-meta"><span>${i.enabled ? "On" : "Off"}</span><span>${escapeHtml(i.status || "unknown")}</span></div></div></div><div class="list-actions"><a class="btn btn-sm btn-ghost" href="${escapeHtml(pfx)}/integrations">Manage</a></div></article>`).join("") || `<div class="empty"><strong>No integration records</strong><p>Integrations are created on first use.</p><a class="btn btn-sm btn-primary" href="${escapeHtml(pfx)}/integrations">Review integrations</a></div>`}
      </div>
    </section>
    <section class="card" aria-labelledby="sec-project">
      <div class="card-head"><div><h2 id="sec-project">4 · Project boundary</h2><p>All credentials, tasks, files and settings are scoped to the selected project.</p></div></div>
      <div class="health-grid">
        <div class="health-row"><div><strong>Active project: ${escapeHtml(currentProject?.name || projectId || "Default")}</strong><small>ID <code>${escapeHtml(currentProject?.id || projectId)}</code></small></div></div>
        <div class="health-row"><div><strong>Dashboard base: <code>${escapeHtml(baseUrl)}</code></strong><small>Machine-facing MCP and API URLs stay on the default project unless prefixed.</small></div></div>
      </div>
      <div class="action-row mt-3"><a class="btn" href="${escapeHtml(pfx)}/projects">Review projects</a></div>
    </section>
    <section class="card" aria-labelledby="sec-network">
      <div class="card-head"><div><h2 id="sec-network">5 · Security notes — network</h2><p>Request configuration.</p></div></div>
      <div class="card-body">
        <ul class="hint-list">
          <li>Public dashboard: <code>${escapeHtml(baseUrl)}</code></li>
          <li>Public health check: <code>${escapeHtml(baseUrl)}/healthz</code> (GET or HEAD)</li>
          <li>Management pages require website authentication and CSRF-protected mutations.</li>
        </ul>
        <p class="hint mt-2">For live availability see <a href="${escapeHtml(pfx)}/dashboard">Overview</a>.</p>
      </div>
    </section>
  `;

  return baseLayout({
    title: "Security center",
    currentPage: "security",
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

export function renderDeveloper({
  baseUrl = "",
  projectPrefix = "",
  csrfToken = "",
  flashes = [],
  currentProject = null,
  projectChoices = [],
  integrations = [],
  environment = "production",
  staticVersion = "0000000000",
}) {
  const pfx = projectPrefix || "";
  const body = `
    <header class="page-head">
      <div>
        <p class="eyebrow">Developer</p>
        <h1>Developer tools</h1>
        <p class="page-subtitle">Connection addresses and the tools available to your agents.</p>
      </div>
    </header>
    <section class="card">
      <div class="card-head"><div><h2>Addresses</h2><p>Copy the one you need</p></div></div>
      <div class="card-body stack">
        <div class="field"><span class="field-label">Website</span><div class="copy-field"><code>${escapeHtml(baseUrl)}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(baseUrl)}">Copy</button></div></div>
        <div class="field"><span class="field-label">Agent connection</span><div class="copy-field"><code>${escapeHtml(baseUrl)}/agent.md?token=YOUR_KEY</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(baseUrl)}/agent.md?token=YOUR_KEY">Copy</button></div><p class="hint mt-1">Replace <code>YOUR_KEY</code> with an access key from <a href="${escapeHtml(pfx)}/keys">Access keys</a>.</p></div>
        <div class="field"><span class="field-label">OpenAI-compatible AI Gateway</span><div class="copy-field"><code>${escapeHtml(baseUrl)}/v1</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(baseUrl)}/v1">Copy</button></div></div>
        <div class="field"><span class="field-label">Unified MCP Endpoint</span><div class="copy-field"><code>${escapeHtml(baseUrl + pfx)}/MCP</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(baseUrl + pfx)}/MCP">Copy</button></div></div>
        <div class="field"><span class="field-label">Health Check</span><div class="copy-field"><code>${escapeHtml(baseUrl)}/healthz</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(baseUrl)}/healthz">Copy</button></div></div>
        <div class="action-row mt-2"><a class="btn btn-sm" href="${escapeHtml(pfx)}/mcp">Agent connections</a><a class="btn btn-sm btn-ghost" href="${escapeHtml(baseUrl)}/v1/gateway/supervisor" target="_blank" rel="noreferrer">Supervisor status</a></div>
      </div>
    </section>
    <section class="card">
      <details class="panel panel--full" open>
        <summary>Configured integrations &amp; tools (${integrations.length})</summary>
        <div class="details-body stack">
          ${integrations.length ? integrations.map((item) => `
            <div class="field">
              <span class="field-label">${escapeHtml(item.name || item.key)} <small>(${item.enabled ? "enabled" : "disabled"} · ${escapeHtml(item.status || "unknown")})</small></span>
              ${Array.isArray(item.tools) && item.tools.length ? `<ul class="hint-list">${item.tools.map((t) => `<li><code>${escapeHtml(t.name)}</code>${t.description ? ` — ${escapeHtml(t.description)}` : ""}</li>`).join("")}</ul>` : `<p class="hint">${escapeHtml(item.description || "No tool metadata recorded.")}</p>`}
            </div>
          `).join("") : `<p class="hint">No integrations found for this project yet.</p>`}
          <p class="hint mt-2">Turn tools on or off from <a href="${escapeHtml(pfx)}/integrations">Integrations</a> or <a href="${escapeHtml(pfx)}/connections">Connected accounts</a>.</p>
        </div>
      </details>
    </section>
    <p class="hint mt-3">Looking for task history? It's under Recent activity on the <a href="${escapeHtml(pfx)}/dashboard">Overview</a> page.</p>
  `;

  return baseLayout({
    title: "Developer tools",
    currentPage: "developer",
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

export function renderColab({
  baseUrl = "",
  projectPrefix = "",
  csrfToken = "",
  flashes = [],
  currentProject = null,
  projectChoices = [],
  integration = null,
  tools = [],
  environment = "production",
  staticVersion = "0000000000",
}) {
  const pfx = projectPrefix || "";
  const body = `
    <header class="page-head">
      <div>
        <p class="eyebrow">Compute</p>
        <h1>Colab workspace</h1>
        <p class="page-subtitle">Run Python on Colab with your connected Google account.</p>
        ${integration && integration.enabled && integration.configured ? `<p class="status-summary"><span class="status-label status-ok">Bridge ready</span></p>` : ""}
      </div>
      <div class="action-row">
        <a class="btn" href="${escapeHtml(pfx)}/connections">Connected accounts</a>
        <a class="btn" href="${escapeHtml(pfx)}/token-manager">Access token</a>
        <a class="btn" href="${escapeHtml(pfx)}/integrations">Integration settings</a>
      </div>
    </header>
    <section class="card" aria-labelledby="colab-status-title">
      <div class="card-head"><div><h2 id="colab-status-title">Connection status</h2><p class="muted">Read from the active project's integration and Google connection records.</p></div><span class="tier-label">Basic</span></div>
      <div class="health-grid">
        <div class="health-row"><span class="status-dot ${integration && integration.enabled ? "status-active" : "status-error"}"></span><div><strong>Bridge service: ${integration && integration.enabled ? "Enabled" : "Disabled"}</strong><small>${escapeHtml(integration?.description || "No Colab integration record yet.")}</small></div></div>
        <div class="health-row"><span class="status-dot ${integration && integration.configured ? "status-active" : "status-warn"}"></span><div><strong>Colab OAuth / bridge: ${integration && integration.configured ? "Configured" : "Not configured"}</strong><small>${tools.length} tool${tools.length === 1 ? "" : "s"} registered for agents.</small></div></div>
        <div class="health-row"><div><strong>Google account connection</strong><small>Google sign-in and tokens are managed in <a href="${escapeHtml(pfx)}/connections">Connected accounts</a>.</small></div></div>
        ${integration && integration.last_error ? `<div class="health-row"><span class="status-dot status-error"></span><div><strong>Last error</strong><small class="text-danger">${escapeHtml(integration.last_error)}</small></div></div>` : ""}
      </div>
    </section>
    <section class="card" aria-labelledby="colab-workspace-title">
      <div class="card-head"><div><h2 id="colab-workspace-title">Tool workspace</h2><p class="muted">Dispatches JSON-RPC calls directly to <code>${escapeHtml(pfx)}/Collab/MCP</code>.</p></div><span class="tier-label tier-advanced">Advanced</span></div>
      <div class="card-body stack">
        <form class="stack" data-async data-async-target="#colab-result" data-success="Colab tool finished." action="${escapeHtml(pfx)}/ui/colab/call">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <div class="field"><label for="colab-tool">Tool</label><select class="input" id="colab-tool" name="tool" required>${tools.map((t) => `<option value="${escapeHtml(t.name)}">${escapeHtml(t.name)}${!t.enabled ? " (disabled)" : ""}</option>`).join("") || `<option value="colab_list_runtimes">colab_list_runtimes</option>`}</select></div>
          <div class="field"><label for="colab-args">Arguments (JSON object)</label><textarea class="input mono" id="colab-args" name="raw-json:arguments" rows="5" placeholder='{"runtime_name":"gpu-runtime"}'></textarea></div>
          <button type="submit" class="btn btn-primary">Run tool</button>
        </form>
        <div id="colab-result" data-action-result aria-live="polite"></div>
      </div>
    </section>
    <section class="card" aria-labelledby="colab-quick-title">
      <div class="card-head"><div><h2 id="colab-quick-title">Quick actions</h2><p class="muted">Common no-argument tools.</p></div></div>
      <div class="card-body">
        <div class="action-row">
          <button type="button" class="btn" data-action-url="${escapeHtml(pfx)}/ui/colab/call" data-action-body='{"tool":"colab_list_runtimes","arguments":{}}' data-action-target="#colab-result" data-success="Runtimes loaded.">List runtimes</button>
          <button type="button" class="btn" data-action-url="${escapeHtml(pfx)}/ui/colab/call" data-action-body='{"tool":"colab_list_sessions","arguments":{}}' data-action-target="#colab-result" data-success="Sessions loaded.">List sessions</button>
          <button type="button" class="btn" data-action-url="${escapeHtml(pfx)}/ui/colab/call" data-action-body='{"tool":"colab_check_gpu","arguments":{}}' data-action-target="#colab-result" data-success="GPU check finished.">Check GPU</button>
        </div>
      </div>
    </section>
    <section class="card" aria-labelledby="colab-tools-title">
      <div class="card-head"><div><h2 id="colab-tools-title">Available tools</h2><p class="muted">Permissions are managed in Integrations &amp; Connected accounts.</p></div><span class="tier-label tier-expert">Expert</span></div>
      ${tools.map((t) => `<div class="tool-row"><div class="tool-copy"><strong><code>${escapeHtml(t.name)}</code></strong>${t.description ? `<small>${escapeHtml(t.description)}</small>` : ""}</div><span class="status-label ${t.enabled ? "status-ok" : "status-warn"}">${t.enabled ? "Allowed" : "Blocked"}</span></div>`).join("") || `<div class="empty"><p>No Colab tools recorded yet.</p></div>`}
    </section>
  `;

  return baseLayout({
    title: "Colab workspace",
    currentPage: "colab",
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
