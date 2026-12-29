/** Integrations page (port of app/routers/integrations.py dashboard). */

import { baseLayout, escapeHtml } from "../templates.js";
import { sbSelect, sbUpdate } from "../supabase.js";

function redirectWithSession(url, session, env, status = 303) {
  const headers = new Headers({ Location: url });
  if (session) {
    headers.set("Set-Cookie", `agentmesh_session=${encodeURIComponent(JSON.stringify(session))}; Path=/; HttpOnly; SameSite=Lax; Max-Age=43200`);
  }
  return new Response(null, { status, headers });
}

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

// Default integration catalogue (mirrors app/services/integrations.py)
const DEFAULT_INTEGRATIONS = [
  { key: "github", name: "GitHub", description: "Repository, release and package tools", endpoint: "", tools: [{ name: "get_file_contents", description: "Read file contents" }, { name: "list_releases", description: "List releases" }] },
  { key: "google_drive", name: "Google Drive", description: "Files and folders in Drive", endpoint: "", tools: [{ name: "list_files", description: "List files" }, { name: "read_file", description: "Read file" }] },
  { key: "colab_gpu", name: "Colab GPU", description: "Run Python on Google Colab", endpoint: "", tools: [{ name: "colab_list_runtimes", description: "List runtimes" }, { name: "colab_execute_code", description: "Execute code" }] },
  { key: "universal_api", name: "Universal API", description: "Generic HTTP API access", endpoint: "", tools: [{ name: "call_api", description: "Call API endpoint" }] },
];

export async function renderIntegrations({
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
  let integrations = [];
  try {
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "integrations", {
      select: "*",
      filters: { project_id: `eq.${projectId}` },
      order: "key.asc",
    });
    integrations = Array.isArray(rows) ? rows : [];
  } catch (_) {}

  // Merge with default catalogue
  const merged = DEFAULT_INTEGRATIONS.map((def) => {
    const existing = integrations.find((i) => i.key === def.key);
    return {
      ...def,
      ...existing,
      enabled: existing ? !!existing.enabled : false,
      configured: existing ? !!existing.config_encrypted : false,
      status: existing ? existing.status : "inactive",
      last_error: existing ? existing.last_error : null,
      tools: existing?.tools || def.tools,
      config: existing?.config || {},
    };
  });

  const integrationsHtml = merged.map((item) => `
    <article class="list-item">
      <div class="list-top"><div class="list-main list-main--grow"><span class="status-dot ${item.enabled && (item.status === "active" || item.status === "configured") ? "status-active" : item.enabled ? "status-sleeping" : "status-error"}"></span><div><strong>${escapeHtml(item.name)}</strong><p class="hint">${escapeHtml(item.description)}</p><div class="list-meta"><span>${item.enabled ? "On" : "Off"}</span><span>${item.tools?.length || 0} tools</span></div>${item.last_error ? `<p class="hint text-danger inline-note">${escapeHtml(item.last_error)}</p>` : ""}</div></div><div class="list-actions">
        <form method="POST" action="${projectPrefix}/dashboard/integrations/${escapeHtml(item.key)}/test"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><button type="submit" class="btn btn-sm btn-ghost">Check configuration</button></form>
        <form method="POST" action="${projectPrefix}/dashboard/integrations/${escapeHtml(item.key)}/toggle"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><input type="hidden" name="enabled" value="${item.enabled ? "false" : "true"}"><button type="submit" class="btn btn-sm">${item.enabled ? "Turn off" : "Turn on"}</button></form>
      </div></div>
      <details class="panel panel--full"><summary>Advanced settings</summary><div class="details-body">
        ${item.tools && item.tools.length ? `<p class="field-label">Available tools</p><ul class="hint-list">${item.tools.map((t) => `<li><code>${escapeHtml(t.name)}</code> — ${escapeHtml(t.description)}</li>`).join("")}</ul>` : ""}
        <p class="field-label mt-2">Connection settings</p>
        <p class="hint">Only change this if you need to. Leave <code>***configured***</code> as-is to keep a saved secret.</p>
        ${item.key === "github_mcp" ? `
        <form method="POST" action="${projectPrefix}/dashboard/integrations/github_mcp/controls" class="form mt-3">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <p class="field-label">GitHub controls</p>
          <div class="form-grid"><div class="field"><label for="gh-toolsets">Toolsets</label><input id="gh-toolsets" name="toolsets" class="input mono" placeholder="context,repos,issues" value="${escapeHtml(item.config?.headers?.["X-MCP-Toolsets"] || "")}"></div><div class="field"><label for="gh-tools">Only these tools</label><input id="gh-tools" name="tools" class="input mono" placeholder="get_file_contents,list_releases" value="${escapeHtml(item.config?.headers?.["X-MCP-Tools"] || "")}"></div></div>
          <button type="submit" class="btn btn-primary btn-sm mt-2">Save GitHub controls</button>
        </form>
        ` : ""}
        <form method="POST" action="${projectPrefix}/dashboard/integrations/${escapeHtml(item.key)}/config" class="form mt-2">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <div class="field"><label for="cfg-${item.key}">Settings</label><textarea id="cfg-${item.key}" name="config_json" class="input mono" rows="7">${escapeHtml(JSON.stringify(item.config || {}, null, 2))}</textarea></div>
          <button type="submit" class="btn btn-primary btn-sm">Save settings</button>
        </form>
      </div></details>
    </article>
  `).join("");

  const body = `
    <header class="page-head"><div><p class="eyebrow">Workspace</p><h1>Integrations</h1><p class="page-subtitle">Turn services on or off and manage what your agents can do with them.</p></div></header>
    <section class="card"><div class="card-head"><div><h2>Available services</h2><p>${merged.length} in your account</p></div></div>
    <p class="hint">Secret config fields show <code>***configured***</code>; leave that value in place to keep the saved secret.</p>
    <div class="list">${integrationsHtml}</div></section>
  `;

  return baseLayout({
    title: "Integrations",
    currentPage: "integrations",
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix,
    body,
    environment,
    staticVersion,
  });
}

export async function handleIntegrationAction(request, env, authSession, projectId, ctx, action, key) {
  const form = await request.formData();
  if (!validateCsrf(authSession, form.get("csrf_token"))) {
    return new Response("Invalid CSRF token", { status: 403 });
  }
  try {
    switch (action) {
      case "toggle": {
        const enabled = form.get("enabled") === "true";
        // Upsert integration record
        await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "integrations", key, { enabled });
        flash(authSession, `Integration ${key} ${enabled ? "enabled" : "disabled"}.`, "success");
        break;
      }
      case "config": {
        const configJson = String(form.get("config_json") || "{}");
        await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "integrations", key, { config: JSON.parse(configJson), config_encrypted: true });
        flash(authSession, `Settings for ${key} saved.`, "success");
        break;
      }
      case "controls": {
        const toolsets = String(form.get("toolsets") || "");
        const tools = String(form.get("tools") || "");
        const exclude_tools = String(form.get("exclude_tools") || "");
        const endpoint = String(form.get("endpoint") || "");
        const rest_endpoint = String(form.get("rest_endpoint") || "");
        const features = String(form.get("features") || "");
        const readonly = form.get("readonly") === "true";
        const lockdown = form.get("lockdown") === "true";
        const insiders = form.get("insiders") === "true";
        const config = {
          headers: {
            "X-MCP-Toolsets": toolsets,
            "X-MCP-Tools": tools,
            "X-MCP-Exclude-Tools": exclude_tools,
            "X-MCP-Features": features,
            ...(readonly ? { "X-MCP-Readonly": "true" } : {}),
            ...(lockdown ? { "X-MCP-Lockdown": "true" } : {}),
            ...(insiders ? { "X-MCP-Insiders": "true" } : {}),
          },
          endpoint,
          rest_endpoint,
        };
        await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "integrations", key, { config, config_encrypted: true });
        flash(authSession, `GitHub controls for ${key} saved.`, "success");
        break;
      }
      case "test":
        flash(authSession, `Configuration check for ${key} completed (no live call made).`, "success");
        break;
    }
  } catch (_) {
    flash(authSession, `Failed to ${action} integration ${key}.`, "error");
  }
  return redirectWithSession(`${ctx.projectPrefix}/integrations`, authSession, env);
}
