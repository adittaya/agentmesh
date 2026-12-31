/** Connections page (port of app/routers/connections.py). */

import { baseLayout, escapeHtml, timeago } from "../templates.js";
import { validateCsrf, flash, setEncryptedSessionCookie, clearSessionCookie, fernetDecrypt } from "../auth.js";
import { sbSelect, sbInsert, sbUpdate, sbDelete } from "../supabase.js";
import { defaultGoogleRedirectUri, GOOGLE_SCOPE_STRING } from "../google_config.js";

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
  sharedOAuthConfigured = false,
  sharedOAuthClientId = "",
}) {
  let googleConnections = [];
  let githubConnections = [];
  const oauthConfig = {
    configured: Boolean(sharedOAuthConfigured),
    client_id: sharedOAuthClientId || "",
    redirect_uri: defaultGoogleRedirectUri(baseUrl),
    scopes: GOOGLE_SCOPE_STRING,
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

  let googleStatus;
  const googleNeedsReconnect = googleConnections.some((c) => c.needs_reconnect);
  if (!oauthConfig.configured) {
    googleStatus = {
      tone: "warn",
      label: "Not configured",
      account: googleConnections.find((c) => c.is_active)?.account || googleConnections[0]?.account || "",
      detail: "Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET as Cloudflare Worker secrets for the Dashboard Worker, then reload this page.",
    };
  } else if (googleConnections.length === 0) {
    googleStatus = {
      tone: "warn",
      label: "Not connected",
      account: "",
      detail: "Google OAuth is configured on the server. Connect a Google account.",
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
      detail: "Using the shared Google OAuth client configured in Cloudflare Worker secrets.",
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
    <div class="connections-page">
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
        <div class="connections-context">
          <div class="connections-context-head"><span class="badge badge-active">Project: ${escapeHtml(projectId)}</span><a href="${projectPrefix}/projects" class="btn btn-sm btn-ghost">Switch project</a></div>
          <p class="hint">Project ID: <code>${escapeHtml(projectId)}</code>. One Google OAuth client is configured for the whole deployment in Cloudflare Worker secrets. No project-level client ID or secret is needed.</p>
        </div>
        <div class="field-group">
          <p class="field-group-title">Shared OAuth client</p>
          <p class="hint">Client ID and Client secret are stored once as <code>GOOGLE_CLIENT_ID</code> and <code>GOOGLE_CLIENT_SECRET</code> in Cloudflare Worker secrets.</p>
        </div>
        <div class="field-group">
          <p class="field-group-title">Redirect and permissions</p>
          <div class="field"><label for="redirect_uri">Authorized redirect URI (all projects)</label><div class="input-with-action"><textarea id="redirect_uri" class="input mono" rows="2" readonly>${escapeHtml(oauthConfig.redirect_uri)}</textarea><button type="button" class="btn btn-sm" data-copy="${escapeHtml(oauthConfig.redirect_uri)}">Copy</button></div><p class="hint">Add this exact URI once to the shared Google Cloud OAuth client. It works for every project — creating a new project does not require changing Google Cloud. The project is routed through the signed OAuth session.</p></div>
          <div class="field"><span class="field-label">Required scopes</span><div class="input-with-action"><textarea id="scopes" class="input mono" rows="3" readonly>${escapeHtml(oauthConfig.scopes)}</textarea><button type="button" class="btn btn-sm" data-copy="${escapeHtml(oauthConfig.scopes)}">Copy</button></div><p class="hint">These fixed scopes match the app's Google verification request.</p></div>
        </div>
        <div class="list-actions mt-3">
          ${oauthConfig.configured ? `<a href="${projectPrefix}/auth/google/start" class="btn btn-primary">Connect Google account</a>` : `<button type="button" class="btn btn-primary" disabled>Connect Google account</button><p class="hint">Add <code>GOOGLE_CLIENT_ID</code> and <code>GOOGLE_CLIENT_SECRET</code> to Cloudflare Worker secrets to enable Google sign-in.</p>`}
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
    </div>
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
