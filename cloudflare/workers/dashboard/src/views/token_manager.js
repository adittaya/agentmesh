/** Token manager page (port of app/routers/connections.py token manager). */

import { baseLayout, escapeHtml } from "../templates.js";
import { validateCsrf, flash, setEncryptedSessionCookie, clearSessionCookie, fernetDecrypt, fernetEncrypt } from "../auth.js";
import { sbSelect, sbUpdate } from "../supabase.js";

const GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token";
const GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth";
const OAUTH_SECRET_REENTRY_MESSAGE =
  "Stored Google OAuth client secret could not be decrypted with the current server key. Re-enter the Client secret in Connected accounts and save it again.";
const GOOGLE_CONNECTION_RECONNECT_MESSAGE =
  "Stored Google account credential could not be decrypted with the current server key. Reconnect the account in Connected accounts.";
const DEFAULT_SCOPES = [
  "openid",
  "https://www.googleapis.com/auth/userinfo.email",
  "https://www.googleapis.com/auth/userinfo.profile",
  "https://www.googleapis.com/auth/drive",
  "https://www.googleapis.com/auth/colaboratory",
];

async function redirectWithSession(url, session, env, status = 303) {
  const headers = new Headers({ Location: url });
  if (session) {
    await setEncryptedSessionCookie(headers, env.SECRET_KEY || "default-secret", session, 12 * 60 * 60);
  } else {
    clearSessionCookie(headers);
  }
  return new Response(null, { status, headers });
}

function mergeScopes(raw) {
  const set = new Set(DEFAULT_SCOPES);
  for (const part of String(raw || "").split(/[\s,]+/)) {
    const s = part.trim();
    if (s) set.add(s);
  }
  return [...set].join(" ");
}

export async function renderTokenManager({
  supabaseUrl,
  serviceRoleKey,
  projectId,
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  currentProject = null,
  projectChoices = [],
  flashes = [],
  refreshToken = null,
  accessToken = null,
  environment = "production",
  staticVersion = "0000000000",
  secretKey = "",
}) {
  const pfx = projectPrefix || "";
  let tokenStatus = {
    status: "Not connected",
    account: "",
    account_id: "",
    expires_at: "",
    expires_label: "—",
    detail: "No Google connection found.",
    expired: false,
    connected: false,
    scope_ok: false,
    drive_scope_ok: false,
    has_refresh_token: false,
    needs_reconnect: false,
  };
  let oauthConfig = { configured: false, client_id: "", needs_reentry: false };

  try {
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "provider_connections", {
      select: "*",
      filters: { project_id: `eq.${projectId}`, provider: `in.(google,colab)` },
      order: "is_active.desc,updated_at.desc",
      limit: 1,
    });
    const conn = Array.isArray(rows) && rows[0];
    if (conn) {
      const now = new Date().toISOString();
      const expired = Boolean(conn.expires_at && conn.expires_at <= now);
      const active = Boolean(conn.is_enabled && !expired);
      let scopeStr = "";
      let hasRefresh = false;
      let credentialReadable = Boolean(conn.credential_encrypted && secretKey);
      if (conn.credential_encrypted && secretKey) {
        try {
          const decoded = JSON.parse(await fernetDecrypt(conn.credential_encrypted, secretKey));
          scopeStr = String(decoded.scope || "");
          hasRefresh = Boolean(decoded.refresh_token);
        } catch (_) {
          credentialReadable = false;
        }
      }
      const needsReconnect = Boolean(conn.credential_encrypted) && !credentialReadable;
      const scopeOk = !scopeStr || scopeStr.includes("colaboratory");
      const driveScopeOk = !scopeStr || scopeStr.includes("/drive");
      tokenStatus = {
        status: needsReconnect ? "Needs reconnect" : active ? "Active" : expired ? "Expired" : "Inactive",
        account: conn.account || conn.label || "Not captured",
        account_id: conn.account_id || "",
        expires_at: conn.expires_at || "",
        expires_label: conn.expires_at
          ? (expired ? `Expired (${conn.expires_at.slice(0, 19).replace("T", " ")})` : conn.expires_at.slice(0, 19).replace("T", " "))
          : "—",
        detail: needsReconnect
          ? "Stored Google credential can't be decrypted with the current server key. Reconnect your Google account in Connected accounts."
          : active
            ? "Google account is connected and ready."
            : hasRefresh
              ? "Access token expired; click Generate New Google Access Token to refresh it."
              : "Reconnect your Google account to capture a refresh token.",
        expired,
        connected: Boolean(conn.is_enabled),
        scope_ok: scopeOk,
        drive_scope_ok: driveScopeOk,
        has_refresh_token: hasRefresh,
        needs_reconnect: needsReconnect,
      };
    }
  } catch (_) {}

  try {
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "oauth_client_configs", {
      select: "id,client_id,client_secret_encrypted",
      filters: { project_id: `eq.${projectId}` },
      limit: 1,
    });
    if (Array.isArray(rows) && rows[0]) {
      const stored = Boolean(rows[0].client_id && rows[0].client_secret_encrypted);
      let readable = false;
      if (rows[0].client_secret_encrypted && secretKey) {
        try {
          await fernetDecrypt(rows[0].client_secret_encrypted, secretKey);
          readable = true;
        } catch (_) {}
      }
      oauthConfig = {
        configured: Boolean(rows[0].client_id && readable),
        client_id: rows[0].client_id || "",
        needs_reentry: Boolean(rows[0].client_secret_encrypted) && !readable,
      };
    }
  } catch (_) {}

  const body = `
    <header class="page-head">
      <div>
        <p class="eyebrow">Workspace</p>
        <h1>Google Token Manager</h1>
        <p class="page-subtitle">Mint Google tokens for this project's connected account.</p>
      </div>
      <nav class="action-row" aria-label="Token sections">
        <a class="btn btn-ghost" href="${escapeHtml(pfx)}/connections">Connected accounts</a>
      </nav>
    </header>
    <section class="card" aria-labelledby="token-account-title">
      <div class="card-head"><div><h2 id="token-account-title">Connected Google account</h2><p class="muted">Identity and token readiness for the active project.</p></div><span class="tier-label">${escapeHtml(tokenStatus.status)}</span></div>
      <div class="card-body stack">
        <div class="panel" role="group" aria-label="Google account details">
          <div class="list-meta">
            <span>Account: <strong>${escapeHtml(tokenStatus.account || "Not connected")}</strong></span>
            <span>Connection: <strong>${escapeHtml(tokenStatus.status)}</strong></span>
            <span>Access token expiry: <time datetime="${escapeHtml(tokenStatus.expires_at)}">${escapeHtml(tokenStatus.expires_label)}</time></span>
            <span>Refresh token: <strong>${tokenStatus.has_refresh_token ? "Stored" : "Missing"}</strong></span>
          </div>
          <p class="hint mt-2">${escapeHtml(tokenStatus.detail)}</p>
          ${tokenStatus.needs_reconnect ? `<p class="notice notice-warn mt-2">The stored Google credential can't be decrypted with the current server key. Reconnect the account in <a href="${escapeHtml(pfx)}/connections">Connected accounts</a>.</p>` : ""}
          ${tokenStatus.expired ? `<p class="notice notice-warn mt-2">The displayed access token has expired. Generate a new one below or reconnect Google.</p>` : ""}
          ${!tokenStatus.scope_ok && tokenStatus.connected ? `<p class="notice notice-warn mt-2">This connection is missing the Colab scope. Reconnect it in <a href="${escapeHtml(pfx)}/connections">Connected accounts</a>.</p>` : ""}
          ${!tokenStatus.drive_scope_ok && tokenStatus.connected ? `<p class="notice notice-warn mt-2">This connection was authorized without Google Drive scopes. Reconnect it in <a href="${escapeHtml(pfx)}/connections">Connected accounts</a>.</p>` : ""}
        </div>
        <p class="hint">Refresh tokens and the OAuth client secret are Fernet-encrypted on the server.</p>
      </div>
    </section>
    <section class="card" aria-labelledby="refresh-token-title">
      <div class="card-head"><div><h2 id="refresh-token-title">Generate Google Refresh Token</h2><p class="muted">Re-authorize with Google using offline access.</p></div><span class="tier-label">Basic</span></div>
      <div class="card-body stack">
        <form method="post" action="${escapeHtml(pfx)}/dashboard/google/token/refresh-token/start">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <button type="submit" class="btn btn-primary">Generate Google Refresh Token</button>
        </form>
        ${oauthConfig.needs_reentry ? `<p class="notice notice-warn">The stored Google OAuth client secret can't be decrypted with the current server key. Re-enter it in <a href="${escapeHtml(pfx)}/connections#google-config">Connected accounts</a> first.</p>` : !oauthConfig.configured ? `<p class="notice notice-warn">Save the Google OAuth client ID and secret in <a href="${escapeHtml(pfx)}/connections">Connected accounts</a> first.</p>` : ""}
        ${refreshToken ? `
        <div class="panel" role="group" aria-label="New Google refresh token">
          <div class="field"><span class="field-label">New Google refresh token</span><div class="copy-field"><code>${escapeHtml(refreshToken)}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(refreshToken)}">Copy</button></div></div>
        </div>
        ` : `<p class="hint">Your current refresh token stays encrypted on the server.</p>`}
      </div>
    </section>
    <section class="card" aria-labelledby="access-token-title">
      <div class="card-head"><div><h2 id="access-token-title">Generate New Google Access Token</h2><p class="muted">Exchange the encrypted refresh token for a fresh Google OAuth bearer token.</p></div><span class="tier-label">Basic</span></div>
      <div class="card-body stack">
        <form method="post" action="${escapeHtml(pfx)}/dashboard/google/token/access">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <button type="submit" class="btn btn-primary">Generate New Google Access Token</button>
        </form>
        ${accessToken ? `
        <div class="panel" role="group" aria-label="New Google access token">
          <div class="field"><span class="field-label">New Google access token (shown once)</span><div class="copy-field"><code>${escapeHtml(accessToken.access_token || "")}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(accessToken.access_token || "")}">Copy</button></div></div>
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
    projectPrefix: pfx,
    currentProject,
    projectChoices,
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
  const pfx = ctx.projectPrefix || "";
  const secretKey = env.SECRET_KEY || "default-secret";

  if (action === "refresh-token") {
    try {
      const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "oauth_client_configs", {
        select: "id,client_id,client_secret_encrypted,redirect_uri,scopes",
        filters: { project_id: `eq.${projectId}` },
        limit: 1,
      });
      const cfg = Array.isArray(rows) ? rows[0] : null;
      if (!cfg || !cfg.client_id || !cfg.client_secret_encrypted) {
        flash(authSession, "Save your Google OAuth client ID and client secret in Connected accounts first.", "error");
        return redirectWithSession(`${pfx}/connections#google-config`, authSession, env);
      }
      try {
        await fernetDecrypt(cfg.client_secret_encrypted, secretKey);
      } catch (_) {
        flash(authSession, OAUTH_SECRET_REENTRY_MESSAGE, "error");
        return redirectWithSession(`${pfx}/connections#google-config`, authSession, env);
      }
      const state = crypto.randomUUID().replace(/-/g, "") + crypto.randomUUID().replace(/-/g, "");
      const redirectUri = (cfg.redirect_uri || "").trim() || `${ctx.baseUrl}${pfx}/auth/google/callback`;
      authSession.oauth_state = state;
      authSession.oauth_project_id = projectId;
      authSession.oauth_redirect_uri = redirectUri;
      authSession.oauth_created_at = Date.now();
      authSession.oauth_return_path = `${pfx}/token-manager`;
      const params = new URLSearchParams({
        client_id: cfg.client_id.trim(),
        redirect_uri: redirectUri,
        response_type: "code",
        scope: mergeScopes(cfg.scopes),
        access_type: "offline",
        prompt: "consent",
        include_granted_scopes: "true",
        state,
      });
      return redirectWithSession(`${GOOGLE_AUTH_URL}?${params.toString()}`, authSession, env, 302);
    } catch (err) {
      flash(authSession, `Unable to start Google re-authorization: ${String(err?.message || err)}`, "error");
      return redirectWithSession(`${pfx}/token-manager`, authSession, env);
    }
  }

  if (action === "access-token") {
    try {
      const [cfgRows, connRows] = await Promise.all([
        sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "oauth_client_configs", {
          select: "client_id,client_secret_encrypted",
          filters: { project_id: `eq.${projectId}` },
          limit: 1,
        }),
        sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", {
          select: "id,account,label,credential_encrypted,is_enabled",
          filters: { project_id: `eq.${projectId}`, provider: `in.(google,colab)` },
          order: "is_active.desc,updated_at.desc",
          limit: 1,
        }),
      ]);
      const cfg = Array.isArray(cfgRows) ? cfgRows[0] : null;
      const conn = Array.isArray(connRows) ? connRows[0] : null;
      if (!cfg || !cfg.client_id || !cfg.client_secret_encrypted) {
        flash(authSession, "Google OAuth client configuration is missing for this project.", "error");
        return redirectWithSession(`${pfx}/token-manager`, authSession, env);
      }
      if (!conn || !conn.credential_encrypted) {
        flash(authSession, "No Google connection found. Connect a Google account first.", "error");
        return redirectWithSession(`${pfx}/token-manager`, authSession, env);
      }
      let clientSecret;
      try {
        clientSecret = await fernetDecrypt(cfg.client_secret_encrypted, secretKey);
      } catch (_) {
        flash(authSession, OAUTH_SECRET_REENTRY_MESSAGE, "error");
        return redirectWithSession(`${pfx}/connections#google-config`, authSession, env);
      }
      let cred;
      try {
        cred = JSON.parse(await fernetDecrypt(conn.credential_encrypted, secretKey));
      } catch (_) {
        flash(authSession, GOOGLE_CONNECTION_RECONNECT_MESSAGE, "error");
        return redirectWithSession(`${pfx}/connections`, authSession, env);
      }
      if (!cred.refresh_token) {
        flash(authSession, "Stored Google connection has no refresh token. Click Generate Google Refresh Token to reconnect.", "error");
        return redirectWithSession(`${pfx}/token-manager`, authSession, env);
      }
      const resp = await fetch(GOOGLE_TOKEN_URL, {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          client_id: cfg.client_id.trim(),
          client_secret: clientSecret,
          refresh_token: cred.refresh_token,
          grant_type: "refresh_token",
        }).toString(),
      });
      const tokenData = await resp.json().catch(() => ({}));
      if (!resp.ok || !tokenData.access_token) {
        flash(authSession, `Google token refresh failed (${resp.status}): ${tokenData.error_description || tokenData.error || "unknown error"}`, "error");
        return redirectWithSession(`${pfx}/token-manager`, authSession, env);
      }
      const expiresAt = tokenData.expires_in
        ? new Date(Date.now() + Number(tokenData.expires_in) * 1000).toISOString()
        : null;
      const updatedCred = {
        ...cred,
        access_token: tokenData.access_token,
        scope: tokenData.scope || cred.scope || "",
        token_type: tokenData.token_type || "Bearer",
        expires_in: tokenData.expires_in || null,
        expires_at: expiresAt || cred.expires_at || "",
        obtained_at: new Date().toISOString(),
      };
      await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", conn.id, {
        credential_encrypted: await fernetEncrypt(JSON.stringify(updatedCred), secretKey),
        status: "connected",
        expires_at: expiresAt,
        updated_at: new Date().toISOString(),
      });
      const html = await renderTokenManager({
        ...ctx,
        supabaseUrl: env.SUPABASE_URL,
        serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
        projectId,
        secretKey,
        accessToken: {
          access_token: tokenData.access_token,
          account: conn.account || conn.label || "Google account",
          expires_at: expiresAt || "",
          expires_label: expiresAt ? expiresAt.slice(0, 19).replace("T", " ") : "—",
        },
      });
      const headers = new Headers({
        "content-type": "text/html; charset=utf-8",
        "cache-control": "no-store",
      });
      await setEncryptedSessionCookie(headers, secretKey, authSession, 12 * 60 * 60);
      return new Response(html, { status: 200, headers });
    } catch (err) {
      flash(authSession, `Failed to generate access token: ${String(err?.message || err)}`, "error");
      return redirectWithSession(`${pfx}/token-manager`, authSession, env);
    }
  }

  flash(authSession, "Unknown token manager action.", "error");
  return redirectWithSession(`${pfx}/token-manager`, authSession, env);
}
