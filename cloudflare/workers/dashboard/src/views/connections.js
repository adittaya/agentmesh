/** Connections page (port of app/routers/connections.py). */

import { baseLayout, escapeHtml, timeago } from "../templates.js";
import { validateCsrf, flash, setEncryptedSessionCookie, clearSessionCookie, fernetDecrypt } from "../auth.js";
import { sbSelect, sbInsert, sbUpdate, sbDelete } from "../supabase.js";

async function redirectWithSession(url, session, env, status = 303) {
  const headers = new Headers({ Location: url });
  if (session) {
    await setEncryptedSessionCookie(headers, env.SECRET_KEY || "default-secret", session, 12 * 60 * 60);
  } else {
    clearSessionCookie(headers);
  }
  return new Response(null, { status, headers });
}

export async function renderConnections({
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
  let googleConnections = [];
  let githubConnections = [];
  let oauthConfig = {
    client_id: "",
    client_secret: "",
    redirect_uri: "",
    scopes: "",
    secret_configured: false,
    secret_stored: false,
    secret_readable: false,
    needs_reentry: false,
    configured: false,
  };

  try {
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "provider_connections", {
      select: "*",
      filters: { project_id: `eq.${projectId}` },
      order: "created_at.desc",
    });
    const now = new Date().toISOString();
    for (const c of Array.isArray(rows) ? rows : []) {
      const entry = {
        ...c,
        is_active: Boolean(c.is_active && c.is_enabled && (!c.expires_at || c.expires_at > now)),
        is_enabled: !!c.is_enabled,
        needs_reconnect: false,
      };
      if (c.credential_encrypted) {
        try {
          await fernetDecrypt(c.credential_encrypted, secretKey);
        } catch (_) {
          entry.needs_reconnect = true;
        }
      }
      if (c.provider === "google" || c.provider === "colab") googleConnections.push(entry);
      else if (c.provider === "github") githubConnections.push(entry);
    }
  } catch (_) {}

  try {
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "oauth_client_configs", {
      select: "*", filters: { project_id: `eq.${projectId}` }, limit: 1,
    });
    if (Array.isArray(rows) && rows[0]) {
      oauthConfig = rows[0];
      oauthConfig.secret_stored = Boolean(oauthConfig.client_secret_encrypted);
      let secretReadable = false;
      if (oauthConfig.secret_stored) {
        try {
          await fernetDecrypt(oauthConfig.client_secret_encrypted, secretKey);
          secretReadable = true;
        } catch (_) {}
      }
      oauthConfig.secret_readable = secretReadable;
      oauthConfig.needs_reentry = oauthConfig.secret_stored && !secretReadable;
      oauthConfig.secret_configured = secretReadable;
      oauthConfig.configured = Boolean(oauthConfig.client_id && secretReadable);
    }
  } catch (_) {}

  let googleStatus;
  const googleNeedsReconnect = googleConnections.some((c) => c.needs_reconnect);
  if (oauthConfig.needs_reentry) {
    googleStatus = {
      tone: "warn",
      label: "Needs secret re-entry",
      account: googleConnections.find((c) => c.is_active)?.account || googleConnections[0]?.account || "",
      detail: "The saved Google Client secret can't be decrypted with the current server key. Paste it again below and save it.",
    };
  } else if (!oauthConfig.configured) {
    googleStatus = {
      tone: "warn",
      label: "Not configured",
      account: googleConnections.find((c) => c.is_active)?.account || googleConnections[0]?.account || "",
      detail: "Save Google client ID and secret to enable connections.",
    };
  } else if (googleConnections.length === 0) {
    googleStatus = {
      tone: "warn",
      label: "Not connected",
      account: "",
      detail: "Google OAuth client is configured. Connect a Google account.",
    };
  } else if (googleNeedsReconnect) {
    googleStatus = {
      tone: "warn",
      label: "Needs reconnect",
      account: googleConnections.find((c) => c.is_active)?.account || googleConnections[0]?.account || "",
      detail: "One or more saved Google accounts can't be decrypted with the current server key. Reconnect them below.",
    };
  } else {
    googleStatus = {
      tone: "ok",
      label: "Configured",
      account: googleConnections.find((c) => c.is_active)?.account || googleConnections[0]?.account || "",
      detail: "Google OAuth client is configured.",
    };
  }

  const activeGh =
    githubConnections.find((c) => !c.needs_reconnect && c.is_active && c.is_enabled) ||
    githubConnections.find((c) => !c.needs_reconnect && c.is_enabled) ||
    null;
  const githubNeedsReconnect = githubConnections.some((c) => c.needs_reconnect);
  const githubStatus = activeGh
    ? {
        tone: "ok",
        label: "Connected",
        account: activeGh.account || "",
        detail: "GitHub token is active and encrypted.",
      }
    : {
        tone: "warn",
        label: githubNeedsReconnect ? "Reconnect required" : "Not connected",
        account: githubConnections[0]?.account || "",
        detail: githubNeedsReconnect
          ? "The saved GitHub token can't be decrypted with the current server key. Add the token again below."
          : "Add a GitHub personal access token to enable repository tools.",
      };

  const connectionStatus = (item) => {
    if (item.needs_reconnect) {
      return { label: "Reconnect required", badge: "status-bad", dot: "status-error" };
    }
    const attention = item.status && ["error", "expired", "disconnected"].includes(item.status);
    return {
      label: attention ? "Needs attention" : item.is_active ? "In use" : "Saved",
      badge: attention ? "status-bad" : item.is_active ? "status-ok" : "",
      dot: item.is_active ? "status-active" : item.is_enabled ? "status-sleeping" : "status-error",
    };
  };

  const body = `
    <header class="page-head">
      <div>
        <p class="eyebrow">Workspace</p>
        <h1>Connected accounts</h1>
        <p class="page-subtitle">Google and GitHub accounts for your tools. Encrypted, never shown again.</p>
      </div>
    </header>

    <section class="card" id="google-config">
      <div class="card-head"><div><h2>Google sign-in</h2><p>Used to connect Google Colab and Google Drive</p></div><span class="status-label ${googleStatus.tone === "ok" ? "status-ok" : "status-warn"}">${escapeHtml(googleStatus.label)}</span></div>
      <div class="card-body stack">
        <div class="connections-intro">
          ${googleStatus.account ? `<p class="status-line">✅ <span>Connected as <strong>${escapeHtml(googleStatus.account)}</strong></span></p>` : ""}
          <p class="hint">${escapeHtml(googleStatus.detail)}</p>
        </div>
        <form method="POST" action="${projectPrefix}/dashboard/oauth/config">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <div class="connections-context">
            <div class="connections-context-head"><span class="badge badge-active">Editing: ${projectId}</span><a href="${projectPrefix}/projects" class="btn btn-sm btn-ghost">Switch project</a></div>
            <p class="hint">Project ID: <code>${escapeHtml(projectId)}</code>. These values are loaded from this project only.</p>
          </div>
          <div class="field-group">
            <p class="field-group-title">OAuth client</p>
        <div class="field"><label for="client_id">Client ID</label><div class="input-with-action"><textarea id="client_id" name="client_id" class="input mono" rows="2">${escapeHtml(oauthConfig.client_id || "")}</textarea><button type="button" class="btn btn-sm" data-copy="${escapeHtml(oauthConfig.client_id || "")}">Copy</button></div></div>
            <div class="field"><label for="client_secret">Client secret</label><div class="input-with-action"><input id="client_secret" name="client_secret" type="password" class="input mono" autocomplete="new-password" ${oauthConfig.secret_configured ? "" : "required"} placeholder="${oauthConfig.secret_configured ? "***configured***" : oauthConfig.needs_reentry ? "Paste client secret again" : "Paste client secret"}"></div><p class="hint"><span class="status-label ${oauthConfig.secret_configured ? "status-ok" : oauthConfig.needs_reentry ? "status-bad" : ""}">${oauthConfig.secret_configured ? "Saved" : oauthConfig.needs_reentry ? "Needs re-entry" : "Not set"}</span> ${oauthConfig.needs_reentry ? "The saved secret can't be decrypted with the current server key. Paste it again to re-encrypt it." : "Leave empty to keep the saved value."}</p></div>
          </div>
          <div class="field-group">
            <p class="field-group-title">Redirect and permissions</p>
            <div class="field"><label for="redirect_uri">Redirect address</label><div class="input-with-action"><textarea id="redirect_uri" name="redirect_uri" class="input mono" rows="2">${escapeHtml(oauthConfig.redirect_uri || "")}</textarea><button type="button" class="btn btn-sm" data-copy="${escapeHtml(oauthConfig.redirect_uri || "")}">Copy</button></div></div>
            <div class="field"><label for="scopes">Permissions</label><div class="input-with-action"><textarea id="scopes" name="scopes" class="input mono" rows="3">${escapeHtml(oauthConfig.scopes || "")}</textarea></div><p class="hint">Separate scopes with spaces.</p></div>
          </div>
          <button type="submit" class="btn btn-primary">Save Google settings</button>
        </form>
        <div class="list-actions mt-3">
          ${oauthConfig.configured ? `<a href="${projectPrefix}/auth/google/start" class="btn btn-primary">Connect Google account</a>` : `<button type="button" class="btn btn-primary" disabled>Connect Google account</button><p class="hint">${oauthConfig.needs_reentry ? "Re-enter the Google Client secret above to enable Google sign-in." : "Save a Google client ID and client secret above."}</p>`}
        </div>
      </div>
    </section>

    <section class="card">
      <div class="card-head"><div><h2>Google accounts</h2><p>${googleConnections.length} saved</p></div><div class="list-actions"><a class="btn btn-sm" href="${projectPrefix}/token-manager">Token Manager</a></div></div>
      <div class="list">
        ${googleConnections.map((item) => {
          const st = connectionStatus(item);
          return `
        <article class="list-item">
          <div class="list-main"><span class="status-dot ${st.dot}"></span><div><strong>${escapeHtml(item.label || item.account || "Google account")}</strong><code>${escapeHtml(item.account || "Waiting for Google")}</code><div class="list-meta"><span class="status-label ${st.badge}">${st.label}</span>${item.expires_at ? `<span>expires ${item.expires_at}</span>` : ""}</div>${item.needs_reconnect ? `<p class="hint text-danger inline-note">Stored credential can't be decrypted. Click Reconnect.</p>` : ""}</div></div>
          <div class="list-actions">
            <a class="btn btn-sm" href="${projectPrefix}/auth/google/start">Reconnect</a>
            ${!item.is_active && !item.needs_reconnect ? `<form method="POST" action="${projectPrefix}/dashboard/connections/${escapeHtml(item.id)}/activate"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><button type="submit" class="btn btn-sm">Use this</button></form>` : ""}
            <form method="POST" action="${projectPrefix}/dashboard/connections/${escapeHtml(item.id)}/toggle"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><input type="hidden" name="enabled" value="${item.is_enabled ? "false" : "true"}"><button type="submit" class="btn btn-sm btn-ghost">${item.is_enabled ? "Turn off" : "Turn on"}</button></form>
            <form method="POST" action="${projectPrefix}/dashboard/connections/${escapeHtml(item.id)}/delete"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><button type="submit" class="btn btn-sm btn-ghost">Remove</button></form>
          </div>
        </article>
        `;
        }).join("") || `<div class="empty"><strong>No Google accounts yet</strong><p>Connect one above to use Colab and Drive through AgentMesh.</p><a class="btn btn-sm btn-primary" href="#google-config">Connect Google</a></div>`}
      </div>
    </section>

    <section class="card" id="github-config">
      <div class="card-head"><div><h2>GitHub account</h2><p>Repository, release and package tools</p></div><span class="status-label ${githubStatus.tone === "ok" ? "status-ok" : "status-warn"}">${escapeHtml(githubStatus.label)}</span></div>
      <div class="card-body stack">
        <details class="panel" ${githubConnections.length ? "" : "open"}>
          <summary>Add a GitHub account</summary>
          <div class="details-body">
            <form method="POST" action="${projectPrefix}/dashboard/connections/github">
              <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
              <div class="form-grid"><div class="field"><label for="gh_label">Name</label><input id="gh_label" name="label" class="input" placeholder="My GitHub"></div><div class="field"><label for="gh_token">Token</label><input id="gh_token" name="token" type="password" class="input mono" required></div></div>
              <button type="submit" class="btn btn-primary mt-2">Add GitHub account</button>
            </form>
          </div>
        </details>
      </div>
      <div class="list">
        ${githubConnections.map((item) => {
          const st = connectionStatus(item);
          return `
        <article class="list-item">
          <div class="list-main"><span class="status-dot ${st.dot}"></span><div><strong>${escapeHtml(item.label)}</strong><code>${escapeHtml(item.account || "Not verified yet")}</code><div class="list-meta"><span class="status-label ${st.badge}">${st.label}</span></div>${item.needs_reconnect ? `<p class="hint text-danger inline-note">Stored token can't be decrypted. Add the token again below.</p>` : ""}</div></div>
          <div class="list-actions">
            ${item.needs_reconnect ? `<a class="btn btn-sm" href="#github-config">Reconnect</a>` : ""}
            ${!item.is_active && !item.needs_reconnect ? `<form method="POST" action="${projectPrefix}/dashboard/connections/${escapeHtml(item.id)}/activate"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><button type="submit" class="btn btn-sm">Use this</button></form>` : ""}
            <form method="POST" action="${projectPrefix}/dashboard/connections/${escapeHtml(item.id)}/toggle"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><input type="hidden" name="enabled" value="${item.is_enabled ? "false" : "true"}"><button type="submit" class="btn btn-sm btn-ghost">${item.is_enabled ? "Turn off" : "Turn on"}</button></form>
            <form method="POST" action="${projectPrefix}/dashboard/connections/${escapeHtml(item.id)}/delete"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><button type="submit" class="btn btn-sm btn-ghost">Remove</button></form>
          </div>
        </article>
        `;
        }).join("") || `<div class="empty"><strong>No GitHub accounts yet</strong><p>Add one above to use GitHub through AgentMesh.</p><a class="btn btn-sm btn-primary" href="#github-config">Add GitHub account</a></div>`}
      </div>
    </section>
  `;

  return baseLayout({
    title: "Connected accounts",
    currentPage: "connections",
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix,
    currentProject,
    projectChoices,
    body,
    environment,
    staticVersion,
  });
}

export async function handleConnectionAction(request, env, authSession, projectId, ctx, action, id) {
  const form = await request.formData();
  if (!validateCsrf(authSession, form.get("csrf_token"))) {
    return new Response("Invalid CSRF token", { status: 403 });
  }
  try {
    switch (action) {
      case "activate":
        await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", id, { is_active: true });
        flash(authSession, "Connection activated.", "success");
        break;
      case "toggle": {
        const enabled = form.get("enabled") === "true";
        await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", id, { is_enabled: enabled });
        flash(authSession, `Connection ${enabled ? "enabled" : "disabled"}.`, "success");
        break;
      }
      case "delete":
        await sbDelete(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", id);
        flash(authSession, "Connection removed.", "success");
        break;
    }
  } catch (_) {
    flash(authSession, `Failed to ${action} connection.`, "error");
  }
  return redirectWithSession(`${ctx.projectPrefix}/connections`, authSession, env);
}
