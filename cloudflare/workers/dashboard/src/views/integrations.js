/** Integrations page (port of app/routers/integrations.py dashboard). */

import { baseLayout, escapeHtml } from "../templates.js";
import { validateCsrf, flash, setEncryptedSessionCookie, clearSessionCookie, fernetEncrypt, fernetDecrypt } from "../auth.js";
import { sbSelect, sbUpdate, sbInsert } from "../supabase.js";

async function redirectWithSession(url, session, env, status = 303) {
  const headers = new Headers({ Location: url });
  if (session) {
    await setEncryptedSessionCookie(headers, env.SECRET_KEY || "default-secret", session, 12 * 60 * 60);
  } else {
    clearSessionCookie(headers);
  }
  return new Response(null, { status, headers });
}

// Default integration catalogue (mirrors app/services/integrations.py)
const DEFAULT_INTEGRATIONS = [
  { key: "github_mcp", name: "GitHub MCP", description: "Repository, release and package tools", endpoint: "https://api.github.com", tools: [{ name: "get_file_contents", description: "Read file contents" }, { name: "list_releases", description: "List releases" }] },
  { key: "google_drive", name: "Google Drive", description: "Files and folders in Drive", endpoint: "https://www.googleapis.com/drive/v3", tools: [{ name: "list_files", description: "List files" }, { name: "read_file", description: "Read file" }] },
  { key: "colab_gpu", name: "Colab GPU", description: "Run Python on Google Colab", endpoint: "https://colaboratory.googleapis.com/mcp", tools: [{ name: "colab_list_runtimes", description: "List runtimes" }, { name: "colab_execute_code", description: "Execute code" }] },
  { key: "universal_api", name: "Universal API", description: "Generic HTTP API access", endpoint: "", tools: [{ name: "call_api", description: "Call API endpoint" }] },
  { key: "package_downloader", name: "Universal Package Downloader", description: "Inspect and download package artifacts", endpoint: "", tools: [{ name: "package_info", description: "Inspect package metadata" }] },
];

export async function renderIntegrations({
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
  secretKey = "",
}) {
  const pfx = projectPrefix || "";
  let integrations = [];
  try {
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "integrations", {
      select: "*",
      filters: { project_id: `eq.${projectId}` },
      order: "key.asc",
    });
    integrations = Array.isArray(rows) ? rows : [];
  } catch (_) {}

  // Merge default catalogue with any additional DB records for this project.
  const seenKeys = new Set();
  const merged = [];
  for (const def of DEFAULT_INTEGRATIONS) {
    seenKeys.add(def.key);
    const existing = integrations.find((i) => i.key === def.key);
    merged.push({
      ...def,
      ...existing,
      enabled: existing ? Boolean(existing.enabled) : false,
      configured: existing ? Boolean(existing.config_encrypted) : false,
      status: existing ? existing.status : "inactive",
      last_error: existing ? existing.last_error : null,
      last_checked_at: existing ? existing.last_checked_at : null,
      tools: existing?.tools || def.tools,
      config: {},
      config_encrypted: existing?.config_encrypted || null,
    });
  }
  for (const existing of integrations) {
    if (!seenKeys.has(existing.key)) {
      merged.push({
        ...existing,
        enabled: Boolean(existing.enabled),
        configured: Boolean(existing.config_encrypted),
        tools: [],
        config: {},
      });
    }
  }

  if (secretKey) {
    for (const item of merged) {
      if (item.config_encrypted) {
        try { item.config = JSON.parse(await fernetDecrypt(item.config_encrypted, secretKey)); } catch (_) {}
      }
    }
  }

  const integrationsHtml = merged.map((item) => `
    <article class="list-item">
      <div class="list-top">
        <div class="list-main list-main--grow">
          <span class="status-dot ${item.enabled && (item.status === "active" || item.status === "configured") ? "status-active" : item.enabled ? "status-sleeping" : "status-error"}"></span>
          <div>
            <strong>${escapeHtml(item.name)}</strong>
            <p class="hint">${escapeHtml(item.description || "")}</p>
            <div class="list-meta">
              <span>${item.enabled ? "On" : "Off"}</span>
              <span>${escapeHtml(item.status || "inactive")}</span>
              <span>${item.tools?.length || 0} tools</span>
              ${item.last_checked_at ? `<span>checked ${escapeHtml(item.last_checked_at.slice(0, 19).replace("T", " "))}</span>` : ""}
            </div>
            ${item.last_error ? `<p class="hint text-danger inline-note">${escapeHtml(item.last_error)}</p>` : ""}
          </div>
        </div>
        <div class="list-actions">
          <form method="post" action="${escapeHtml(pfx)}/dashboard/integrations/${encodeURIComponent(item.key)}/test"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><button type="submit" class="btn btn-sm btn-ghost">Test live</button></form>
          <form method="post" action="${escapeHtml(pfx)}/dashboard/integrations/${encodeURIComponent(item.key)}/toggle"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><input type="hidden" name="enabled" value="${item.enabled ? "false" : "true"}"><button type="submit" class="btn btn-sm">${item.enabled ? "Turn off" : "Turn on"}</button></form>
        </div>
      </div>
      <details class="panel panel--full"><summary>Advanced settings</summary><div class="details-body">
        ${item.tools && item.tools.length ? `<p class="field-label">Available tools</p><ul class="hint-list">${item.tools.map((t) => `<li><code>${escapeHtml(t.name)}</code> — ${escapeHtml(t.description)}</li>`).join("")}</ul>` : ""}
        <p class="field-label mt-2">Connection settings</p>
        <p class="hint">Only change this if you need to. Leave <code>***configured***</code> as-is to keep a saved secret.</p>
        ${item.key === "github_mcp" ? `
        <form method="post" action="${escapeHtml(pfx)}/dashboard/integrations/github_mcp/controls" class="form mt-3">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <p class="field-label">GitHub controls</p>
          <div class="form-grid"><div class="field"><label for="gh-toolsets">Toolsets</label><input id="gh-toolsets" name="toolsets" class="input mono" placeholder="context,repos,issues" value="${escapeHtml(item.config?.headers?.["X-MCP-Toolsets"] || "")}"></div><div class="field"><label for="gh-tools">Only these tools</label><input id="gh-tools" name="tools" class="input mono" placeholder="get_file_contents,list_releases" value="${escapeHtml(item.config?.headers?.["X-MCP-Tools"] || "")}"></div></div>
          <button type="submit" class="btn btn-primary btn-sm mt-2">Save GitHub controls</button>
        </form>
        ` : ""}
        <form method="post" action="${escapeHtml(pfx)}/dashboard/integrations/${encodeURIComponent(item.key)}/config" class="form mt-2">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <div class="field"><label for="cfg-${escapeHtml(item.key)}">Settings</label><textarea id="cfg-${escapeHtml(item.key)}" name="config_json" class="input mono" rows="7">${escapeHtml(JSON.stringify(item.config || {}, null, 2))}</textarea></div>
          <button type="submit" class="btn btn-primary btn-sm">Save settings</button>
        </form>
      </div></details>
    </article>
  `).join("");

  const body = `
    <header class="page-head"><div><p class="eyebrow">Workspace</p><h1>Integrations</h1><p class="page-subtitle">Turn services on or off and run live configuration checks.</p></div></header>
    <section class="card"><div class="card-head"><div><h2>Available services</h2><p>${merged.length} in your project</p></div></div>
    <p class="hint">Secret config fields show <code>***configured***</code>; leave that value in place to keep the saved secret.</p>
    <div class="list">${integrationsHtml}</div></section>
  `;

  return baseLayout({
    title: "Integrations",
    currentPage: "integrations",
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

async function runIntegrationLiveCheck(env, projectId, key, row) {
  const secretKey = env.SECRET_KEY || "default-secret";
  const checkedAt = new Date().toISOString();
  let config = {};
  if (row?.config_encrypted) {
    try { config = JSON.parse(await fernetDecrypt(row.config_encrypted, secretKey)); } catch (_) {}
  }

  if (key === "github_mcp" || key === "github") {
    const conns = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", {
      select: "id,account,credential_encrypted,is_enabled",
      filters: { project_id: `eq.${projectId}`, provider: "eq.github", is_enabled: "eq.true" },
      order: "is_active.desc,updated_at.desc",
      limit: 1,
    }).catch(() => []);
    const conn = Array.isArray(conns) ? conns[0] : null;
    if (!conn || !conn.credential_encrypted) {
      return { ok: false, status: "disconnected", error: "No enabled GitHub connection found.", checkedAt, health: { state: "missing_credential" } };
    }
    let token = "";
    try {
      const dec = await fernetDecrypt(conn.credential_encrypted, secretKey);
      const parsed = dec.startsWith("{") ? JSON.parse(dec) : { token: dec };
      token = parsed.token || parsed.access_token || dec;
    } catch (_) {
      return {
        ok: false,
        status: "error",
        error: "Stored GitHub credential could not be decrypted with the current server key. Add the GitHub token again in Connected accounts.",
        checkedAt,
        health: { state: "decrypt_error" },
      };
    }
    const resp = await fetch("https://api.github.com/user", {
      headers: {
        authorization: `Bearer ${token}`,
        "user-agent": "AgentMesh-Cloudflare",
        accept: "application/vnd.github+json",
      },
    });
    if (!resp.ok) {
      return { ok: false, status: "error", error: `GitHub API returned HTTP ${resp.status}.`, checkedAt, health: { state: "auth_failed", http_status: resp.status } };
    }
    const user = await resp.json().catch(() => ({}));
    return { ok: true, status: "active", error: null, checkedAt, health: { state: "ok", login: user.login || conn.account || "", http_status: resp.status } };
  }

  if (key === "google_drive" || key === "colab_gpu") {
    const conns = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", {
      select: "id,account,credential_encrypted,expires_at,is_enabled",
      filters: { project_id: `eq.${projectId}`, provider: `in.(google,colab)`, is_enabled: "eq.true" },
      order: "is_active.desc,updated_at.desc",
      limit: 1,
    }).catch(() => []);
    const conn = Array.isArray(conns) ? conns[0] : null;
    if (!conn || !conn.credential_encrypted) {
      return { ok: false, status: "disconnected", error: "No enabled Google connection found.", checkedAt, health: { state: "missing_credential" } };
    }
    try {
      await fernetDecrypt(conn.credential_encrypted, secretKey);
    } catch (_) {
      return {
        ok: false,
        status: "error",
        error: "Stored Google credential could not be decrypted with the current server key. Reconnect the Google account in Connected accounts.",
        checkedAt,
        health: { state: "decrypt_error" },
      };
    }
    if (conn.expires_at && conn.expires_at <= checkedAt) {
      return { ok: false, status: "configured", error: "Access token expired; refresh it in Token Manager.", checkedAt, health: { state: "token_expired", expires_at: conn.expires_at } };
    }
    return { ok: true, status: "active", error: null, checkedAt, health: { state: "ok", account: conn.account || "" } };
  }

  const endpoint = String(config.endpoint || row?.endpoint || "").trim();
  if (endpoint && /^https?:\/\//i.test(endpoint)) {
    const resp = await fetch(endpoint, { method: "HEAD" }).catch((err) => ({ ok: false, status: 0, _err: err }));
    if (resp && resp.status && resp.status < 500) {
      return { ok: true, status: "active", error: null, checkedAt, health: { state: "ok", http_status: resp.status, endpoint } };
    }
    return { ok: false, status: "error", error: `Endpoint probe failed${resp?.status ? ` (HTTP ${resp.status})` : ""}.`, checkedAt, health: { state: "unreachable", endpoint } };
  }

  return {
    ok: Boolean(row?.config_encrypted || row?.enabled),
    status: row?.enabled ? "configured" : "disconnected",
    error: null,
    checkedAt,
    health: { state: row?.enabled ? "configured" : "disabled" },
  };
}

export async function handleIntegrationAction(request, env, authSession, projectId, ctx, action, key) {
  const form = await request.formData();
  if (!validateCsrf(authSession, form.get("csrf_token"))) {
    return new Response("Invalid CSRF token", { status: 403 });
  }
  try {
    const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "integrations", {
      select: "id,key,name,type,description,endpoint,enabled,config_encrypted",
      filters: { project_id: `eq.${projectId}`, key: `eq.${key}` },
      limit: 1,
    });
    const row = Array.isArray(rows) && rows[0] ? rows[0] : null;
    let rowId = row?.id || null;
    const savePatch = async (patch) => {
      if (rowId) {
        await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "integrations", rowId, {
          ...patch,
          updated_at: new Date().toISOString(),
        });
      } else {
        const def = DEFAULT_INTEGRATIONS.find((d) => d.key === key) || { name: key, description: "", endpoint: "" };
        const created = await sbInsert(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "integrations", {
          id: crypto.randomUUID(),
          project_id: projectId,
          key,
          name: def.name,
          type: "api",
          description: def.description || "",
          endpoint: def.endpoint || "",
          status: "disconnected",
          permissions_json: JSON.stringify({ tools: def.tools || [] }),
          health_json: JSON.stringify({ state: "unknown" }),
          updated_at: new Date().toISOString(),
          ...patch,
        });
        rowId = created?.id || rowId;
      }
    };
    switch (action) {
      case "toggle": {
        const enabled = form.get("enabled") === "true";
        await savePatch({ enabled: enabled ? 1 : 0 });
        flash(authSession, `Integration ${key} ${enabled ? "enabled" : "disabled"}.`, "success");
        break;
      }
      case "config": {
        const configJson = String(form.get("config_json") || "{}");
        const parsed = JSON.parse(configJson);
        const encrypted = await fernetEncrypt(JSON.stringify(parsed), env.SECRET_KEY || "default-secret");
        await savePatch({ config_encrypted: encrypted, status: "configured" });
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
        const encryptedControls = await fernetEncrypt(JSON.stringify(config), env.SECRET_KEY || "default-secret");
        await savePatch({ config_encrypted: encryptedControls, status: "configured" });
        flash(authSession, `GitHub controls for ${key} saved.`, "success");
        break;
      }
      case "test": {
        const check = await runIntegrationLiveCheck(env, projectId, key, row);
        await savePatch({
          status: check.status,
          last_error: check.error,
          last_checked_at: check.checkedAt,
          health_json: JSON.stringify(check.health),
        });
        flash(
          authSession,
          check.ok
            ? `Live check for ${key} passed (${check.status}).`
            : `Live check for ${key} reported: ${check.error || check.status}`,
          check.ok ? "success" : "error"
        );
        break;
      }
    }
  } catch (err) {
    flash(authSession, `Failed to ${action} integration ${key}: ${String(err?.message || err)}`, "error");
  }
  return redirectWithSession(`${ctx.projectPrefix}/integrations`, authSession, env);
}
