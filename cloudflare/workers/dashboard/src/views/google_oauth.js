/**
 * Native Google OAuth flow for the Cloudflare Dashboard Worker (Supabase-backed).
 * Replaces Render's /auth/google/start and /auth/google/callback routes.
 */

import { fernetDecrypt, fernetEncrypt, flash, setEncryptedSessionCookie, clearSessionCookie } from "../auth.js";
import { sbSelect, sbInsert, sbUpdate } from "../supabase.js";

const GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth";
const GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token";
const GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo";
const OAUTH_SECRET_REENTRY_MESSAGE =
  "Stored Google OAuth client secret could not be decrypted with the current server key. Re-enter the Client secret in Connected accounts and save it again.";

const DEFAULT_SCOPES = [
  "openid",
  "https://www.googleapis.com/auth/userinfo.email",
  "https://www.googleapis.com/auth/userinfo.profile",
  "https://www.googleapis.com/auth/drive",
  "https://www.googleapis.com/auth/colaboratory",
];

function googleAccountIdFromIdToken(idToken) {
  const parts = String(idToken || "").split(".");
  if (parts.length < 2) return "";
  try {
    const b64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    const padded = b64.padEnd(Math.ceil(b64.length / 4) * 4, "=");
    const binary = atob(padded);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    const payload = JSON.parse(new TextDecoder().decode(bytes));
    return String(payload?.sub || "");
  } catch (_) {
    return "";
  }
}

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

function defaultRedirectUri(baseUrl, projectPrefix) {
  return `${baseUrl}${projectPrefix || ""}/auth/google/callback`;
}

export async function handleGoogleOAuthStart(request, env, authSession, projectId, ctx) {
  const pfx = ctx.projectPrefix || "";
  try {
    const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "oauth_client_configs", {
      select: "id,client_id,client_secret_encrypted,redirect_uri,scopes",
      filters: { project_id: `eq.${projectId}` },
      limit: 1,
    });
    const cfg = Array.isArray(rows) ? rows[0] : null;
    if (!cfg || !cfg.client_id || !cfg.client_secret_encrypted) {
      flash(authSession, "Save your Google OAuth client ID and client secret first.", "error");
      return redirectWithSession(`${pfx}/connections#google-config`, authSession, env);
    }

    try {
      await fernetDecrypt(cfg.client_secret_encrypted, env.SECRET_KEY || "default-secret");
    } catch (_) {
      flash(authSession, OAUTH_SECRET_REENTRY_MESSAGE, "error");
      return redirectWithSession(`${pfx}/connections#google-config`, authSession, env);
    }

    const state = crypto.randomUUID().replace(/-/g, "") + crypto.randomUUID().replace(/-/g, "");
    const redirectUri = (cfg.redirect_uri || "").trim() || defaultRedirectUri(ctx.baseUrl, pfx);
    authSession.oauth_state = state;
    authSession.oauth_project_id = projectId;
    authSession.oauth_redirect_uri = redirectUri;
    authSession.oauth_created_at = Date.now();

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
    flash(authSession, `Unable to start Google OAuth: ${String(err?.message || err)}`, "error");
    return redirectWithSession(`${pfx}/connections`, authSession, env);
  }
}

export async function handleGoogleOAuthCallback(request, env, authSession, projectId, ctx) {
  const url = new URL(request.url);
  const pfx = ctx.projectPrefix || "";
  const errorParam = url.searchParams.get("error");
  if (errorParam) {
    flash(authSession, `Google sign-in failed: ${errorParam}`, "error");
    return redirectWithSession(`${pfx}/connections`, authSession, env);
  }

  const code = url.searchParams.get("code") || "";
  const state = url.searchParams.get("state") || "";
  const expectedState = authSession.oauth_state || "";
  const createdAt = Number(authSession.oauth_created_at || 0);
  const targetProject = authSession.oauth_project_id || projectId;
  const redirectUri = authSession.oauth_redirect_uri || defaultRedirectUri(ctx.baseUrl, pfx);

  const returnPath = authSession.oauth_return_path || `${pfx}/connections`;
  delete authSession.oauth_state;
  delete authSession.oauth_project_id;
  delete authSession.oauth_redirect_uri;
  delete authSession.oauth_created_at;
  delete authSession.oauth_return_path;

  if (!code || !state || !expectedState || state !== expectedState || (Date.now() - createdAt > 10 * 60 * 1000)) {
    flash(authSession, "Invalid or expired Google OAuth state. Please try again.", "error");
    return redirectWithSession(returnPath, authSession, env);
  }

  try {
    const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "oauth_client_configs", {
      select: "client_id,client_secret_encrypted,redirect_uri",
      filters: { project_id: `eq.${targetProject}` },
      limit: 1,
    });
    const cfg = Array.isArray(rows) ? rows[0] : null;
    if (!cfg || !cfg.client_id || !cfg.client_secret_encrypted) {
      flash(authSession, "Google OAuth client configuration is missing.", "error");
      return redirectWithSession(`${pfx}/connections`, authSession, env);
    }

    const secretKey = env.SECRET_KEY || "default-secret";
    let clientSecret;
    try {
      clientSecret = await fernetDecrypt(cfg.client_secret_encrypted, secretKey);
    } catch (_) {
      flash(authSession, OAUTH_SECRET_REENTRY_MESSAGE, "error");
      return redirectWithSession(`${pfx}/connections#google-config`, authSession, env);
    }
    const tokenResp = await fetch(GOOGLE_TOKEN_URL, {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        code,
        client_id: cfg.client_id.trim(),
        client_secret: clientSecret,
        redirect_uri: redirectUri,
        grant_type: "authorization_code",
      }).toString(),
    });
    const tokenData = await tokenResp.json().catch(() => ({}));
    if (!tokenResp.ok || !tokenData.access_token) {
      const oauthError = String(tokenData.error || "");
      if (oauthError === "invalid_client") {
        flash(
          authSession,
          "Google rejected this OAuth client (invalid_client). Re-enter the current Client ID and Client secret in Connected accounts and save them again.",
          "error"
        );
        return redirectWithSession(`${pfx}/connections#google-config`, authSession, env);
      }
      if (oauthError === "redirect_uri_mismatch") {
        flash(
          authSession,
          "Google rejected the redirect address. Copy the exact redirect URI from Connected accounts into your Google Cloud OAuth client.",
          "error"
        );
        return redirectWithSession(`${pfx}/connections#google-config`, authSession, env);
      }
      if (oauthError === "invalid_grant") {
        flash(authSession, "Google rejected the sign-in code. Please try connecting the account again.", "error");
        return redirectWithSession(returnPath, authSession, env);
      }
      flash(
        authSession,
        `Google token exchange failed (${tokenResp.status}${oauthError ? `: ${oauthError}` : ""}).`,
        "error"
      );
      return redirectWithSession(returnPath, authSession, env);
    }

    let account = "";
    let accountId = "";
    try {
      const uiResp = await fetch(GOOGLE_USERINFO_URL, {
        headers: { authorization: `Bearer ${tokenData.access_token}` },
      });
      if (uiResp.ok) {
        const ui = await uiResp.json();
        account = String(ui.email || ui.name || "");
        accountId = String(ui.sub || "");
      }
    } catch (_) {}
    accountId = accountId || googleAccountIdFromIdToken(tokenData.id_token);
    const accountValue = account || accountId;

    const now = new Date().toISOString();
    const expiresAt = tokenData.expires_in
      ? new Date(Date.now() + Number(tokenData.expires_in) * 1000).toISOString()
      : null;
    const payload = JSON.stringify({
      access_token: tokenData.access_token,
      refresh_token: tokenData.refresh_token || "",
      scope: tokenData.scope || "",
      token_type: tokenData.token_type || "Bearer",
      expires_in: tokenData.expires_in || null,
      expires_at: expiresAt || "",
      account_id: accountId,
      obtained_at: now,
    });
    const encrypted = await fernetEncrypt(payload, secretKey);

    // A project has one active Google connection. Fetch all Google rows so
    // reconnecting an existing account updates its row in place and never
    // trips uq_provider_connections_active when legacy duplicate rows exist.
    const connRows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", {
      select: "id,provider,label,account,is_active,is_enabled,updated_at",
      filters: { project_id: `eq.${targetProject}`, provider: "in.(google,colab)" },
    });
    const connectionRows = Array.isArray(connRows) ? connRows : [];
    const matches = accountValue ? connectionRows.filter((row) => row.account === accountValue) : [];
    matches.sort(
      (a, b) =>
        Number(Boolean(b.is_active)) - Number(Boolean(a.is_active)) ||
        String(b.updated_at || "").localeCompare(String(a.updated_at || ""))
    );
    const target = matches[0] || null;
    const activeOthers = connectionRows.filter((row) => row.is_active && (!target || row.id !== target.id));
    await Promise.all(
      activeOthers.map((row) =>
        sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", row.id, {
          is_active: false,
          updated_at: now,
        })
      )
    );

    const connectionFields = {
      provider: "colab",
      label: accountValue || "Google account",
      account: accountValue,
      credential_encrypted: encrypted,
      is_enabled: true,
      status: "connected",
      expires_at: expiresAt,
      updated_at: now,
    };
    if (target) {
      await Promise.all(
        matches.map((row) =>
          sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", row.id, {
            ...connectionFields,
            label: row.label || connectionFields.label,
            account: row.account || connectionFields.account,
            is_active: row.id === target.id,
            updated_at: now,
          })
        )
      );
    } else {
      await sbInsert(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", {
        id: crypto.randomUUID(),
        project_id: targetProject,
        ...connectionFields,
        is_active: true,
        created_at: now,
      });
    }

    flash(authSession, accountValue ? `Connected Google account ${accountValue}.` : "Google account connected.", "success");
  } catch (err) {
    console.error("Google OAuth callback failed:", err?.message || err);
    flash(
      authSession,
      "Google sign-in failed while finishing the connection. Check your OAuth Client ID and secret in Connected accounts and try again.",
      "error"
    );
  }
  return redirectWithSession(returnPath, authSession, env);
}
