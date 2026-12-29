/**
 * Native Google OAuth flow for the Cloudflare Dashboard Worker (Supabase-backed).
 * Replaces Render's /auth/google/start and /auth/google/callback routes.
 */

import { fernetDecrypt, fernetEncrypt, flash, setEncryptedSessionCookie, clearSessionCookie } from "../auth.js";
import { sbSelect, sbInsert, sbUpdate } from "../supabase.js";

const GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth";
const GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token";
const GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo";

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

    const clientSecret = await fernetDecrypt(cfg.client_secret_encrypted, env.SECRET_KEY || "default-secret");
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
      flash(authSession, `Google token exchange failed (${tokenResp.status}).`, "error");
      return redirectWithSession(`${pfx}/connections`, authSession, env);
    }

    let account = "";
    try {
      const uiResp = await fetch(GOOGLE_USERINFO_URL, {
        headers: { authorization: `Bearer ${tokenData.access_token}` },
      });
      if (uiResp.ok) {
        const ui = await uiResp.json();
        account = String(ui.email || ui.name || "");
      }
    } catch (_) {}

    const payload = JSON.stringify({
      access_token: tokenData.access_token,
      refresh_token: tokenData.refresh_token || null,
      scope: tokenData.scope || "",
      token_type: tokenData.token_type || "Bearer",
      expires_in: tokenData.expires_in || null,
      obtained_at: new Date().toISOString(),
    });
    const encrypted = await fernetEncrypt(payload, env.SECRET_KEY || "default-secret");
    const expiresAt = tokenData.expires_in
      ? new Date(Date.now() + Number(tokenData.expires_in) * 1000).toISOString()
      : null;

    const existing = account
      ? await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", {
          select: "id",
          filters: { project_id: `eq.${targetProject}`, provider: "in.(google,colab)", account: `eq.${account}` },
          limit: 1,
        }).catch(() => [])
      : [];

    const now = new Date().toISOString();
    if (Array.isArray(existing) && existing[0]) {
      await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", existing[0].id, {
        credential_encrypted: encrypted,
        is_enabled: true,
        is_active: true,
        status: "connected",
        expires_at: expiresAt,
        updated_at: now,
      });
    } else {
      await sbInsert(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", {
        id: crypto.randomUUID(),
        project_id: targetProject,
        provider: "google",
        label: account || "Google account",
        account,
        credential_encrypted: encrypted,
        is_enabled: true,
        is_active: true,
        status: "connected",
        expires_at: expiresAt,
        created_at: now,
        updated_at: now,
      });
    }

    flash(authSession, account ? `Connected Google account ${account}.` : "Google account connected.", "success");
  } catch (err) {
    flash(authSession, `Google callback failed: ${String(err?.message || err)}`, "error");
  }
  return redirectWithSession(returnPath, authSession, env);
}
