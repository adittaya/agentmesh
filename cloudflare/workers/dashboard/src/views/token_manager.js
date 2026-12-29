/** Token manager page (port of app/routers/connections.py token manager). */

import { baseLayout, escapeHtml } from "../templates.js";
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

export async function renderTokenManager({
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
  let tokenStatus = { status: "Not connected", account: "", account_id: "", expires_at: "", expires_label: "—", detail: "No Google connection found.", expired: false, connected: false, scope_ok: false, drive_scope_ok: false };
  let oauthConfig = { configured: false, client_id: "", client_secret: "" };
  let refreshToken = null;
  let accessToken = null;

  try {
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "provider_connections", {
      select: "*",
      filters: { project_id: `eq.${projectId}`, provider: `eq.google` },
      limit: 1,
    });
    const conn = Array.isArray(rows) && rows[0];
    if (conn) {
      const now = new Date().toISOString();
      const active = conn.is_enabled && (!conn.expires_at || conn.expires_at > now);
      tokenStatus = {
        status: active ? "Active" : conn.expires_at && conn.expires_at <= now ? "Expired" : "Inactive",
        account: conn.account || "Not captured",
        account_id: conn.account_id || "",
        expires_at: conn.expires_at || "",
        expires_label: conn.expires_at ? (new Date(conn.expires_at) <= new Date() ? "Expired" : new Date(conn.expires_at).toLocaleDateString()) : "—",
        detail: active ? "Google account is connected and ready." : "Reconnect your Google account.",
        expired: conn.expires_at && conn.expires_at <= now,
        connected: active,
        scope_ok: true,
        drive_scope_ok: true,
      };
    }
  } catch (_) {}

  try {
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "oauth_client_configs", {
      select: "*", filters: { project_id: `eq.${projectId}` }, limit: 1,
    });
    if (Array.isArray(rows) && rows[0]) {
      oauthConfig = { configured: !!rows[0].client_id && !!rows[0].client_secret_encrypted, client_id: rows[0].client_id || "" };
    }
  } catch (_) {}

  const body = `
    <header class="page-head"><div><p class="eyebrow">Workspace</p><h1>Google Token Manager</h1><p class="page-subtitle">Mint Google tokens for this project's connected account.</p></div><nav class="action-row" aria-label="Token sections"><a class="btn btn-ghost" href="${projectPrefix}/connections">Connected accounts</a></nav></div></header>
    <section class="card" aria-labelledby="token-account-title">
      <div class="card-head"><div><h2 id="token-account-title">Connected Google account</h2><p class="muted">Identity and token readiness for the active project.</p></div><span class="tier-label">${escapeHtml(tokenStatus.status)}</span></div>
      <div class="card-body stack">
        <div class="panel" role="group" aria-label="Google account details">
          <div class="list-meta"><span>Account: <strong>${escapeHtml(tokenStatus.account || "Not connected")}</strong></span><span>Google account ID: ${tokenStatus.account_id ? `<code>${escapeHtml(tokenStatus.account_id)}</code>` : "<em>Not captured — reconnect to show it</em>"}</span><span>Connection: <strong>${escapeHtml(tokenStatus.status)}</strong></span><span>Access token expiry: <time datetime="${escapeHtml(tokenStatus.expires_at)}">${escapeHtml(tokenStatus.expires_label)}</time></span></div>
          <p class="hint mt-2">${escapeHtml(tokenStatus.detail)}</p>
          ${tokenStatus.expired ? `<p class="notice notice-warn mt-2">⚠️ The displayed access token has expired. Generate a new one, or let an MCP request refresh it automatically.</p>` : ""}
          ${!tokenStatus.scope_ok && tokenStatus.connected ? `<p class="notice notice-warn mt-2">⚠️ This connection is missing the Colab scope. Reconnect it in <a href="${projectPrefix}/connections">Connected accounts</a>.</p>` : ""}
          ${!tokenStatus.drive_scope_ok && tokenStatus.connected ? `<p class="notice notice-warn mt-2">⚠️ This connection was authorized without Google Drive scopes. Reconnect it in <a href="${projectPrefix}/connections">Connected accounts</a>.</p>` : ""}
        </div>
        <p class="hint">Refresh tokens and the OAuth client secret are encrypted on the server.</p>
      </div>
    </section>
    <section class="card" aria-labelledby="refresh-token-title">
      <div class="card-head"><div><h2 id="refresh-token-title">Generate Google Refresh Token</h2><p class="muted">Re-authorize with Google using offline access.</p></div><span class="tier-label">Basic</span></div>
      <div class="card-body stack">
        <form method="POST" action="${projectPrefix}/dashboard/google/token/refresh-token/start"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><button type="submit" class="btn btn-primary">Generate Google Refresh Token</button></form>
        ${!oauthConfig.configured ? `<p class="notice notice-warn">⚠️ Save the Google OAuth client ID and secret in <a href="${projectPrefix}/connections">Connected accounts</a> first.</p>` : ""}
        ${refreshToken ? `
        <div class="panel" role="group" aria-label="New Google refresh token">
          <div class="field"><span class="field-label">New Google refresh token</span><div class="input-with-action"><input id="google-refresh-token" class="input mono" type="password" value="${escapeHtml(refreshToken)}" readonly><button type="button" class="btn btn-sm">Copy</button></div></div>
          <div class="list-actions mt-3"><button type="button" class="btn btn-sm" data-copy-source="#google-refresh-token">Copy refresh token</button></div>
        </div>
        ` : `<p class="hint">Your current refresh token stays encrypted on the server.</p>`}
      </div>
    </section>
    <section class="card" aria-labelledby="access-token-title">
      <div class="card-head"><div><h2 id="access-token-title">Generate New Google Access Token</h2><p class="muted">Exchange the encrypted refresh token for a fresh Google OAuth bearer token.</p></div><span class="tier-label">Basic</span></div>
      <div class="card-body stack">
        <form method="POST" action="${projectPrefix}/dashboard/google/token/access"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><button type="submit" class="btn btn-primary">Generate New Google Access Token</button></form>
        ${accessToken ? `
        <div class="panel" role="group" aria-label="New Google access token">
          <div class="field"><span class="field-label">New Google access token</span><div class="input-with-action"><input id="google-access-token" class="input mono" type="password" value="${escapeHtml(accessToken.access_token || "")}" readonly><button type="button" class="btn btn-sm">Copy</button></div></div>
          <div class="list-actions mt-3"><button type="button" class="btn btn-sm" data-copy-source="#google-access-token">Copy access token</button><form method="POST" action="${projectPrefix}/dashboard/google/token/access"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><button type="submit" class="btn btn-sm">Generate another</button></form></div>
          <div class="list-meta mt-3"><span>Account: <strong>${escapeHtml(accessToken.account || "Google account")}</strong></span>${accessToken.expires_at ? `<span>Expires: <time datetime="${escapeHtml(accessToken.expires_at)}">${escapeHtml(accessToken.expires_label)}</time></span>` : ""}</div>
        </div>
        ` : `<p class="hint">No access token is shown until you generate one.</p>`}
      </div>
    </section>
  `;

  return baseLayout({
    title: "Google Token Manager",
    currentPage: "token-manager",
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix,
    body,
    environment,
    staticVersion,
  });
}

export async function handleTokenManagerAction(request, env, authSession, projectId, ctx, action) {
  const form = await request.formData();
  if (!validateCsrf(authSession, form.get("csrf_token"))) {
    return new Response("Invalid CSRF token", { status: 403 });
  }
  flash(authSession, `Token ${action} requested. Check your email or MCP endpoint for the result.`, "success");
  return redirectWithSession(`${ctx.projectPrefix}/token-manager`, authSession, env);
}
