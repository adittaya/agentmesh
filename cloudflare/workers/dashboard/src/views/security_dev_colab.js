/** Security page, developer page, colab page (port of templates). */

import { baseLayout, escapeHtml, timeago } from "../templates.js";
import { encryptSession, setSessionCookie, clearSessionCookie } from "../auth.js";
import { sbSelect } from "../supabase.js";

function validateCsrf(session, supplied) {
  if (!session || !session.csrf || !supplied) return false;
  const a = new TextEncoder().encode(session.csrf);
  const b = new TextEncoder().encode(supplied);
  if (a.length !== b.length) return false;
  let result = 0;
  for (let i = 0; i < a.length; i++) result |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return result === 0;
}

function flash(session, message, category = "success") {
  if (!session.flashes) session.flashes = [];
  session.flashes.push({ message, category });
  session.flashes = session.flashes.slice(-10);
}

async function redirectWithSession(url, session, env, status = 303) {
  const headers = new Headers({ Location: url });
  if (session) {
    const token = await encryptSession(env.SECRET_KEY || "default-secret", session);
    setSessionCookie(headers, token, 12 * 60 * 60);
  } else {
    clearSessionCookie(headers);
  }
  return new Response(null, { status, headers });
}

export async function renderSecurity({
  supabaseUrl,
  serviceRoleKey,
  projectId,
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  flashes = [],
  currentProject = null,
  environment = "production",
  staticVersion = "0000000000",
}) {
  let keys = [], connections = [], integrations = [];
  try {
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "api_keys", { select: "*", filters: { project_id: `eq.${projectId}` } });
    const now = new Date().toISOString();
    keys = (Array.isArray(rows) ? rows : []).map((k) => ({ ...k, status: k.revoked_at || (k.expires_at && k.expires_at <= now) ? "revoked" : "active" }));
  } catch (_) {}
  try {
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "provider_connections", { select: "*", filters: { project_id: `eq.${projectId}` } });
    connections = Array.isArray(rows) ? rows : [];
  } catch (_) {}
  try {
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "integrations", { select: "*", filters: { project_id: `eq.${projectId}` } });
    integrations = Array.isArray(rows) ? rows : [];
  } catch (_) {}

  const body = `
    <header class="page-head"><div><p class="eyebrow">Settings</p><h1>Security center</h1><p class="page-subtitle">Review access for the active project.</p><p class="status-summary"><span class="status-label status-ok">${keys.length} key${keys.length === 1 ? "" : "s"}</span><span class="status-label">${connections.length} account${connections.length === 1 ? "" : "s"}</span><span class="status-label">${integrations.length} service${integrations.length === 1 ? "" : "s"}</span></p></div><div class="action-row"><a class="btn" href="${projectPrefix}/keys">Access keys</a><a class="btn" href="${projectPrefix}/connections">Connected accounts</a></div></header>
    <section class="card" aria-labelledby="sec-keys"><div class="card-head"><div><h2 id="sec-keys">1 · Keys with access</h2><p>Revoke a key to cut access immediately.</p></div><span class="badge">${keys.length}</span></div><div class="list">${keys.map((k) => `<article class="list-item"><div class="list-main"><span class="status-dot ${k.status === "active" ? "status-active" : "status-error"}"></span><div><strong>${escapeHtml(k.name)}</strong><code>sc_…</code><div class="list-meta"><span>${k.status}</span><span>${k.expires_at ? `expires ${k.expires_at}` : "never expires"}</span></div></div></div><div class="list-actions">${k.status === "active" ? `<form method="POST" action="${projectPrefix}/dashboard/keys/${escapeHtml(k.id)}/revoke"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><button type="submit" class="btn btn-danger btn-sm">Revoke</button></form>` : ""}<a class="btn btn-sm btn-ghost" href="${projectPrefix}/keys">Details</a></div></article>`).join("") || `<div class="empty"><strong>No keys yet</strong><p>Create one from <a href="${projectPrefix}/keys">Access keys</a>.</p><a class="btn btn-sm btn-primary" href="${projectPrefix}/keys">Create a key</a></div>`}</div></section>
    <section class="card" aria-labelledby="sec-accounts"><div class="card-head"><div><h2 id="sec-accounts">2 · Connected accounts</h2><p>Provider credentials stay on the server.</p></div><span class="badge">${connections.length}</span></div><div class="list">${connections.map((c) => `<article class="list-item"><div class="list-main"><span class="status-dot ${c.is_enabled ? "status-active" : "status-error"}"></span><div><strong>${escapeHtml(c.label || c.provider)}</strong><div class="list-meta"><span>${escapeHtml(c.provider)}</span><span>${c.is_enabled ? "Enabled" : "Disabled"}</span><span>${c.is_active ? "Active" : "Inactive"}</span></div></div></div><div class="list-actions"><a class="btn btn-sm btn-ghost" href="${projectPrefix}/connections">Manage</a></div></article>`).join("") || `<div class="empty"><strong>No connected accounts</strong><p>Connect Google or GitHub from <a href="${projectPrefix}/connections">Connected accounts</a>.</p><a class="btn btn-sm btn-primary" href="${projectPrefix}/connections">Connect an account</a></div>`}</div></section>
    <section class="card" aria-labelledby="sec-services"><div class="card-head"><div><h2 id="sec-services">3 · Services</h2><p>Turn a service off to block all of its tools.</p></div></div><div class="list">${integrations.map((i) => `<article class="list-item"><div class="list-main"><span class="status-dot ${i.enabled ? "status-active" : "status-error"}"></span><div><strong>${escapeHtml(i.name)}</strong><div class="list-meta"><span>${i.enabled ? "On" : "Off"}</span><span>${escapeHtml(i.status || "unknown")}</span></div></div></div><div class="list-actions"><a class="btn btn-sm btn-ghost" href="${projectPrefix}/integrations">Manage</a></div></article>`).join("") || `<div class="empty"><strong>No integration records</strong><p>Integrations are created on first use.</p><a class="btn btn-sm btn-primary" href="${projectPrefix}/integrations">Review integrations</a></div>`}</div></section>
    <section class="card" aria-labelledby="sec-project"><div class="card-head"><div><h2 id="sec-project">5 · Project boundary</h2><p>All credentials, tasks, files and settings are scoped to the selected project.</p></div></div><div class="health-grid"><div class="health-row"><div><strong>Active project: ${escapeHtml(currentProject?.name || "Default")}</strong><small>${currentProject ? `ID <code>${escapeHtml(currentProject.id)}</code>` : "No project record is loaded."}</small></div></div><div class="health-row"><div><strong>Dashboard base: <code>${escapeHtml(baseUrl)}</code></strong><small>Machine-facing MCP and API URLs stay on the default project unless prefixed.</small></div></div></div><div class="action-row mt-3"><a class="btn" href="${projectPrefix}/projects">Review projects</a></div></section>
    <section class="card" aria-labelledby="sec-network"><div class="card-head"><div><h2 id="sec-network">6 · Security notes — network</h2><p>Request configuration.</p></div></div><div class="hint-list"><li>Public dashboard: <code>${escapeHtml(baseUrl)}</code></li><li>Public health check: <code>${escapeHtml(baseUrl)}/healthz</code> (GET or HEAD)</li><li>Management pages require website authentication and CSRF-protected mutations.</li></div><p class="hint">For live availability see <a href="${projectPrefix}/">System health</a>; for the full model see the <a href="/docs">API docs</a>.</p></section>
  `;

  return baseLayout({
    title: "Security center",
    currentPage: "security",
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix,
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
  integrations = [],
  environment = "production",
  staticVersion = "0000000000",
}) {
  const body = `
    <header class="page-head"><div><p class="eyebrow">Developer</p><h1>Developer tools</h1><p class="page-subtitle">Connection addresses and the tools available to your agents.</p></div></header>
    <section class="card"><div class="card-head"><div><h2>Addresses</h2><p>Copy the one you need</p></div></div><div class="card-body">
      <div class="field"><span class="field-label">Website</span><div class="copy-field"><code>${escapeHtml(baseUrl)}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(baseUrl)}">Copy</button></div></div>
      <div class="field mt-2"><span class="field-label">Agent connection</span><div class="copy-field"><code>${escapeHtml(baseUrl)}/agent.md?token=YOUR_KEY</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(baseUrl)}/agent.md?token=YOUR_KEY">Copy</button></div><p class="hint mt-1">Replace <code>YOUR_KEY</code> with an access key from <a href="${projectPrefix}/keys">Access keys</a>.</p></div>
      <div class="field mt-2"><span class="field-label">API docs</span><div class="copy-field"><code>${escapeHtml(baseUrl)}/docs</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(baseUrl)}/docs">Copy</button></div></div>
      <div class="list-actions mt-3"><a class="btn btn-sm" href="${projectPrefix}/mcp">Agent connections</a><a class="btn btn-sm btn-ghost" href="/docs" target="_blank" rel="noreferrer">Open API docs</a></div>
    </div></section>
    <section class="card"><details class="panel panel--full"><summary>Available tools</summary><div class="details-body">${integrations.map((item) => item.tools ? `<div class="field"><span class="field-label">${escapeHtml(item.name)}</span><ul class="hint-list">${item.tools.map((t) => `<li><code>${escapeHtml(t.name)}</code> — ${escapeHtml(t.description)}</li>`).join("")}</ul></div>` : "").join("")}<p class="hint mt-2">Turn tools on or off from <a href="${projectPrefix}/connections">Connected accounts</a>.</p></div></details></section>
    <p class="hint mt-3">Looking for task history? It's under Activity on the <a href="${projectPrefix}/">Overview</a> page.</p>
  `;

  return baseLayout({
    title: "Developer tools",
    currentPage: "developer",
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix,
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
  integration = null,
  tools = [],
  environment = "production",
  staticVersion = "0000000000",
}) {
  const body = `
    <header class="page-head"><div><p class="eyebrow">Compute</p><h1>Colab workspace</h1><p class="page-subtitle">Run Python on Colab with your connected Google account.</p>${integration && integration.enabled && integration.configured ? `<p class="status-summary"><span class="status-label status-ok">Bridge ready</span></p>` : ""}</div><div class="action-row"><a class="btn" href="${projectPrefix}/connections">Connected accounts</a><a class="btn" href="${projectPrefix}/token-manager">Access token</a><a class="btn" href="${projectPrefix}/integrations">Advanced integration settings</a>${! (integration && integration.enabled && integration.configured) ? `<a class="btn btn-primary" href="${projectPrefix}/integrations">Configure Colab bridge</a>` : ""}</div></div></header>
    <section class="card" aria-labelledby="colab-status-title"><div class="card-head"><div><h2 id="colab-status-title">Connection status</h2><p class="muted">Read from the active project's integration record.</p></div><span class="tier-label">Basic</span></div><div class="health-grid"><div class="health-row"><span class="status-dot ${integration && integration.enabled ? "status-active" : "status-error"}"></span><div><strong>Bridge service: ${integration && integration.enabled ? "Enabled" : "Disabled"}</strong><small>${escapeHtml(integration?.description || "No Colab integration record.")}</small></div></div><div class="health-row"><span class="status-dot ${integration && integration.configured ? "status-active" : "status-warn"}"></span><div><strong>Legacy bridge config: ${integration && integration.configured ? "Configured" : "Not configured"}</strong><small>${integration?.tools?.length || 0} tools are exposed to agents.</small></div></div><div class="health-row"><div><strong>Website Google connection</strong><small>Google sign-in and its PAT/token are managed in <a href="${projectPrefix}/connections">Connected accounts</a>.</small></div></div>${integration && integration.last_error ? `<div class="health-row"><span class="status-dot status-error"></span><div><strong>Last error</strong><small class="danger-text">${escapeHtml(integration.last_error)}</small></div></div>` : ""}</div></section>
    <section class="card" aria-labelledby="colab-workspace-title"><div class="card-head"><div><h2 id="colab-workspace-title">Tool workspace</h2><p class="muted">Choose a tool and pass real arguments.</p></div><span class="tier-label tier-advanced">Advanced</span></div><form class="stack" data-async data-async-target="#colab-result" data-success="Colab tool finished." action="${projectPrefix}/ui/colab/call"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><div class="field"><label for="colab-tool">Tool</label><select class="input" id="colab-tool" name="tool" required>${tools.map((t) => `<option value="${escapeHtml(t.name)}">${escapeHtml(t.name)}${!t.enabled ? " (disabled)" : ""}</option>`).join("")}</select></div><div class="field"><label for="colab-args">Arguments (JSON object)</label><textarea class="input mono" id="colab-args" name="raw-json:arguments" rows="5" placeholder='{"runtime_name":"gpu-runtime"}"></textarea></div><button type="submit" class="btn btn-primary">Run tool</button></form><div id="colab-result" data-action-result aria-live="polite"></div></section>
    <section class="card" aria-labelledby="colab-quick-title"><div class="card-head"><div><h2 id="colab-quick-title">Quick actions</h2><p class="muted">Common no-argument tools.</p></div></div><div class="action-row"><button type="button" class="btn" data-action-url="${projectPrefix}/ui/colab/call" data-action-body='{"tool":"colab_list_runtimes","arguments":{}}' data-action-target="#colab-result" data-success="Runtimes loaded.">List runtimes</button><button type="button" class="btn" data-action-url="${projectPrefix}/ui/colab/call" data-action-body='{"tool":"colab_list_sessions","arguments":{}}' data-action-target="#colab-result" data-success="Sessions loaded.">List sessions</button><button type="button" class="btn" data-action-url="${projectPrefix}/ui/colab/call" data-action-body='{"tool":"colab_check_gpu","arguments":{}}' data-action-target="#colab-result" data-success="GPU check finished.">Check GPU</button></div></section>
    <section class="card" aria-labelledby="colab-tools-title"><div class="card-head"><div><h2 id="colab-tools-title">Available tools</h2><p class="muted">Permissions are managed in Connected accounts.</p></div><span class="tier-label tier-expert">Expert</span></div>${tools.map((t) => `<div class="tool-row"><div class="tool-copy"><strong><code>${escapeHtml(t.name)}</code></strong></div><span class="status-label ${t.enabled ? "status-ok" : "status-warn"}">${t.enabled ? "Allowed" : "Blocked"}</span></div>`).join("")}<p class="hint mt-3">Managed in <a href="${projectPrefix}/connections">Connected accounts</a>.</p></section>
  `;

  return baseLayout({
    title: "Colab workspace",
    currentPage: "colab",
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix,
    body,
    environment,
    staticVersion,
  });
}
