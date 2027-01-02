/* Worker-native owner auth, sessions, Google OAuth and provider connections.
 *
 * Phase 4 of the roadmap: identity and credentials live in Cloudflare D1 and
 * are managed entirely from the edge console. Nothing here prints or returns a
 * client secret, refresh token or access token.
 */

import {
  b64urlEncode,
  decryptSecret,
  encryptSecret,
  hashPassword,
  randomToken,
  sha256Hex,
  timingSafeEqual,
  verifyPassword,
} from './edge_crypto.js';

export const SESSION_COOKIE = 'agentmesh_edge_session';
export const SESSION_TTL_SECONDS = 12 * 60 * 60;
const SESSION_TTL_MS = SESSION_TTL_SECONDS * 1000;
const OAUTH_STATE_TTL_MS = 10 * 60 * 1000;

export const GOOGLE_AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth';
export const GOOGLE_TOKEN_URL = 'https://oauth2.googleapis.com/token';
export const GOOGLE_USERINFO_URL = 'https://openidconnect.googleapis.com/v1/userinfo';
export const COLAB_MCP_URL = 'https://colaboratory.googleapis.com/mcp';

const BASE_SCOPES = [
  'openid',
  'https://www.googleapis.com/auth/userinfo.email',
  'https://www.googleapis.com/auth/colaboratory',
];
const DRIVE_SCOPES = [
  'https://www.googleapis.com/auth/drive.readonly',
  'https://www.googleapis.com/auth/drive.file',
];

export const DEFAULT_GOOGLE_SCOPES = [...BASE_SCOPES, ...DRIVE_SCOPES].join(' ');
export const GOOGLE_OAUTH_NOT_CONFIGURED_MESSAGE =
  'Google OAuth is not configured on the server. Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET as Cloudflare Worker secrets, then try again.';

export function db(env) {
  if (!env || !env.DB) {
    throw new Error('D1 binding `DB` is not configured for this Pages project.');
  }
  return env.DB;
}

export function nowIso() {
  return new Date().toISOString();
}

function futureIso(ms) {
  return new Date(Date.now() + ms).toISOString();
}

// ── Cookies ─────────────────────────────────────────────────────────────────

export function readCookie(request, name) {
  const header = request.headers.get('cookie') || '';
  for (const part of header.split(';')) {
    const index = part.indexOf('=');
    if (index === -1) continue;
    if (part.slice(0, index).trim() === name) return decodeURIComponent(part.slice(index + 1).trim());
  }
  return '';
}

export function sessionCookie(token, maxAge = SESSION_TTL_SECONDS) {
  return `${SESSION_COOKIE}=${encodeURIComponent(token)}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=${maxAge}`;
}

export function clearSessionCookie() {
  return `${SESSION_COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0`;
}

// ── Users ───────────────────────────────────────────────────────────────────

export async function getOwner(env) {
  return db(env).prepare('SELECT * FROM agentmesh_users ORDER BY created_at LIMIT 1').first();
}

export async function findUserByEmail(env, email) {
  const normalized = String(email || '').trim().toLowerCase();
  if (!normalized) return null;
  return db(env).prepare('SELECT * FROM agentmesh_users WHERE lower(email) = ? LIMIT 1').bind(normalized).first();
}

export async function authenticateOwner(env, email, password) {
  const user = await findUserByEmail(env, email);
  if (!user) return null;
  const legacy = isLegacyIterationHash(user.password_hash);
  let verified = legacy ? false : await verifyPassword(password, user.password_hash);
  if (!verified && legacy) {
    // Cloudflare WebCrypto caps PBKDF2 at 100,000 iterations. Accounts created
    // by the Python app used 240,000, so verify once through the legacy backend
    // (while it is still online) and transparently re-hash at the edge limit.
    verified = await verifyWithLegacyBackend(env, email, password);
    if (verified) {
      const upgraded = await hashPassword(password);
      await db(env).prepare('UPDATE agentmesh_users SET password_hash = ? WHERE id = ?').bind(upgraded, user.id).run();
      user.password_hash = upgraded;
    }
  }
  if (!verified) return null;
  const now = nowIso();
  await db(env).prepare('UPDATE agentmesh_users SET last_login_at = ? WHERE id = ?').bind(now, user.id).run();
  return { ...user, last_login_at: now };
}

function isLegacyIterationHash(encoded) {
  try {
    const [algorithm, iterationsRaw] = String(encoded || '').split('$');
    return algorithm === 'pbkdf2_sha256' && parseInt(iterationsRaw, 10) > 100000;
  } catch (_) {
    return false;
  }
}

function cookieHeaderFromSetCookies(response) {
  const cookies = typeof response.headers.getSetCookie === 'function' ? response.headers.getSetCookie() : [];
  return cookies.map((value) => String(value).split(';')[0].trim()).filter(Boolean).join('; ');
}

async function verifyWithLegacyBackend() {
  return false;
}

export async function createOwner(env, email, password) {
  if (await getOwner(env)) {
    const error = new Error('Owner account already exists.');
    error.code = 'owner_exists';
    throw error;
  }
  const normalized = String(email || '').trim().toLowerCase();
  if (!normalized.includes('@') || normalized.length > 255) {
    const error = new Error('Enter a valid email address.');
    error.code = 'invalid_email';
    throw error;
  }
  if (String(password || '').length < 8) {
    const error = new Error('Password must be at least 8 characters.');
    error.code = 'weak_password';
    throw error;
  }
  const user = {
    id: crypto.randomUUID(),
    email: normalized,
    password_hash: await hashPassword(password),
    is_owner: 1,
    created_at: nowIso(),
    last_login_at: null,
  };
  await db(env)
    .prepare('INSERT INTO agentmesh_users (id, email, password_hash, is_owner, created_at, last_login_at) VALUES (?, ?, ?, ?, ?, ?)')
    .bind(user.id, user.email, user.password_hash, user.is_owner, user.created_at, user.last_login_at)
    .run();
  return user;
}

// ── Sessions ────────────────────────────────────────────────────────────────

export async function createSession(env, userId, request, projectId = 'default') {
  const token = randomToken(32);
  const id = await sha256Hex(token);
  const now = nowIso();
  await db(env)
    .prepare(
      `INSERT INTO edge_sessions (id, user_id, project_id, user_agent, created_at, last_seen_at, expires_at)
       VALUES (?, ?, ?, ?, ?, ?, ?)`,
    )
    .bind(id, userId, projectId, (request.headers.get('user-agent') || '').slice(0, 300), now, now, futureIso(SESSION_TTL_MS))
    .run();
  return token;
}

export async function currentSession(env, request) {
  const token = readCookie(request, SESSION_COOKIE);
  if (!token) return null;
  const id = await sha256Hex(token);
  const row = await db(env)
    .prepare(
      `SELECT s.id AS session_id, s.user_id, s.project_id, s.oauth_state, s.oauth_project, s.oauth_intent,
              s.oauth_state_at, s.last_seen_at, s.expires_at,
              u.email, u.is_owner
         FROM edge_sessions s
         JOIN agentmesh_users u ON u.id = s.user_id
        WHERE s.id = ?`,
    )
    .bind(id)
    .first();
  if (!row) return null;
  if (new Date(row.expires_at).getTime() <= Date.now()) {
    await db(env).prepare('DELETE FROM edge_sessions WHERE id = ?').bind(id).run();
    return null;
  }
  if (!row.last_seen_at || Date.now() - new Date(row.last_seen_at).getTime() > 5 * 60 * 1000) {
    await db(env).prepare('UPDATE edge_sessions SET last_seen_at = ? WHERE id = ?').bind(nowIso(), id).run();
  }
  return {
    id: row.session_id,
    userId: row.user_id,
    projectId: row.project_id || 'default',
    oauthState: row.oauth_state || '',
    oauthProject: row.oauth_project || '',
    oauthIntent: row.oauth_intent || '',
    oauthStateAt: row.oauth_state_at || '',
    user: { id: row.user_id, email: row.email, is_owner: !!row.is_owner },
  };
}

export async function destroySession(env, request) {
  const token = readCookie(request, SESSION_COOKIE);
  if (!token) return;
  await db(env).prepare('DELETE FROM edge_sessions WHERE id = ?').bind(await sha256Hex(token)).run();
}

export async function setSessionProject(env, sessionId, projectId) {
  await db(env).prepare('UPDATE edge_sessions SET project_id = ? WHERE id = ?').bind(projectId, sessionId).run();
}

export async function setOAuthState(env, sessionId, projectId, intent = 'connect') {
  const state = randomToken(32);
  await db(env)
    .prepare('UPDATE edge_sessions SET oauth_state = ?, oauth_project = ?, oauth_intent = ?, oauth_state_at = ? WHERE id = ?')
    .bind(state, projectId, intent, nowIso(), sessionId)
    .run();
  return state;
}

export async function clearOAuthState(env, sessionId) {
  await db(env)
    .prepare('UPDATE edge_sessions SET oauth_state = NULL, oauth_project = NULL, oauth_intent = NULL, oauth_state_at = NULL WHERE id = ?')
    .bind(sessionId)
    .run();
}

export function oauthStateValid(session, state) {
  if (!session || !session.oauthState || !state) return false;
  if (Date.now() - new Date(session.oauthStateAt).getTime() > OAUTH_STATE_TTL_MS) return false;
  return timingSafeEqual(session.oauthState, state);
}

// ── Projects ────────────────────────────────────────────────────────────────

export async function listProjects(env) {
  const result = await db(env).prepare('SELECT id, name, is_default FROM agentmesh_projects ORDER BY is_default DESC, name').all();
  return (result.results || []).map((row) => ({ id: row.id, name: row.name, is_default: !!row.is_default }));
}

export async function projectExists(env, projectId) {
  const row = await db(env).prepare('SELECT id FROM agentmesh_projects WHERE id = ?').bind(projectId).first();
  return !!row;
}

export async function upsertProjects(env, projects) {
  const now = nowIso();
  for (const project of projects || []) {
    const id = String((project && project.id) || '').trim();
    if (!id) continue;
    const name = String((project && project.name) || id);
    const isDefault = project && project.is_default ? 1 : 0;
    try {
      await db(env)
        .prepare(
          `INSERT INTO agentmesh_projects (id, name, description, is_default, created_at, updated_at)
           VALUES (?, ?, '', ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET name = excluded.name, updated_at = excluded.updated_at`,
        )
        .bind(id, name, isDefault, now, now)
        .run();
    } catch (_) {
      // The partial unique index allows one default project. If a different
      // row is already marked default, keep this project non-default.
      try {
        await db(env)
          .prepare(
            `INSERT INTO agentmesh_projects (id, name, description, is_default, created_at, updated_at)
             VALUES (?, ?, '', 0, ?, ?)
             ON CONFLICT(id) DO UPDATE SET name = excluded.name, updated_at = excluded.updated_at`,
          )
          .bind(id, name, now, now)
          .run();
      } catch (_) {
        // Best effort: the console still falls back to the D1 catalogue.
      }
    }
  }
}

// ── Google OAuth application config ────────────────────────────────────────

export function normalizeClientId(value) {
  let cleaned = String(value || '').trim();
  while (/^https?:\/\//i.test(cleaned)) cleaned = cleaned.replace(/^https?:\/\//i, '');
  return cleaned.replace(/\/+$/, '').trim();
}

export function mergeGoogleScopes(_saved) {
  // The app requests this fixed scope set for every project so it matches the
  // Google OAuth verification request. Saved project-level scopes cannot widen
  // or narrow it (in particular, full auth/drive is never requested).
  return DEFAULT_GOOGLE_SCOPES;
}

export function defaultRedirectUri(host, _projectId) {
  // One canonical callback URL for every project. Google requires exact
  // redirect URI matching and does not support wildcards; the project is
  // stored server-side in the edge session/state and restored after callback.
  return `https://${host}/auth/google/callback`;
}

export function getOAuthConfig(env, projectId, host = '') {
  const clientId = normalizeClientId(env && env.GOOGLE_CLIENT_ID);
  const clientSecret = String((env && env.GOOGLE_CLIENT_SECRET) || '').trim();
  return {
    id: '',
    project_id: projectId,
    client_id: clientId,
    redirect_uri: defaultRedirectUri(host || 'agentmesh-aoq.pages.dev', projectId),
    scopes: DEFAULT_GOOGLE_SCOPES,
    secret_configured: !!clientSecret,
    secret_is_edge: true,
    configured: !!(clientId && clientSecret),
    shared: true,
  };
}

export function getOAuthSecret(env) {
  const clientSecret = String((env && env.GOOGLE_CLIENT_SECRET) || '').trim();
  if (!clientSecret) {
    const error = new Error(GOOGLE_OAUTH_NOT_CONFIGURED_MESSAGE);
    error.code = 'google_oauth_not_configured';
    throw error;
  }
  return clientSecret;
}

// ── Google OAuth flow ───────────────────────────────────────────────────────

export function buildAuthorizeUrl(config, state) {
  const params = new URLSearchParams({
    client_id: config.client_id,
    redirect_uri: config.redirect_uri,
    response_type: 'code',
    scope: mergeGoogleScopes(config.scopes),
    state,
    access_type: 'offline',
    prompt: 'consent',
    include_granted_scopes: 'true',
  });
  return `${GOOGLE_AUTH_URL}?${params.toString()}`;
}

async function tokenRequest(body) {
  const response = await fetch(GOOGLE_TOKEN_URL, {
    method: 'POST',
    headers: { 'content-type': 'application/x-www-form-urlencoded', accept: 'application/json' },
    body: new URLSearchParams(body).toString(),
  });
  let data = {};
  try {
    data = await response.json();
  } catch (_) {
    data = {};
  }
  if (!response.ok) {
    const error = new Error(`Google token request failed (${response.status}${data && data.error ? `, ${data.error}` : ''}).`);
    error.code = (data && data.error) || 'google_token_failed';
    error.status = response.status;
    throw error;
  }
  return data;
}

export async function exchangeGoogleCode(env, projectId, code, redirectUri) {
  const config = getOAuthConfig(env, projectId);
  const clientSecret = getOAuthSecret(env);
  return tokenRequest({
    code,
    client_id: config.client_id,
    client_secret: clientSecret,
    redirect_uri: redirectUri || config.redirect_uri,
    grant_type: 'authorization_code',
  });
}

export async function fetchGoogleProfile(accessToken) {
  try {
    const response = await fetch(GOOGLE_USERINFO_URL, {
      headers: { authorization: `Bearer ${accessToken}`, accept: 'application/json' },
    });
    if (!response.ok) return '';
    const data = await response.json();
    return String(data.email || data.sub || '');
  } catch (_) {
    return '';
  }
}

function decodeIdTokenSub(idToken) {
  try {
    const parts = String(idToken || '').split('.');
    if (parts.length < 2) return '';
    const payload = JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(parts[1].replace(/-/g, '+').replace(/_/g, '/')), (c) => c.charCodeAt(0))));
    return String(payload.sub || '');
  } catch (_) {
    return '';
  }
}

function expiryIso(tokenData) {
  const seconds = Number(tokenData && tokenData.expires_in);
  if (!Number.isFinite(seconds) || seconds <= 0) return '';
  return new Date(Date.now() + seconds * 1000).toISOString();
}

export async function storeGoogleConnection(env, projectId, tokenData) {
  const accessToken = String((tokenData && tokenData.access_token) || '').trim();
  if (!accessToken) {
    const error = new Error('Google did not return an access token.');
    error.code = 'google_token_missing';
    throw error;
  }
  const email = await fetchGoogleProfile(accessToken);
  const account = email || decodeIdTokenSub(tokenData.id_token) || 'Google account';
  const expiresAt = expiryIso(tokenData);
  const stored = {
    access_token: accessToken,
    refresh_token: String(tokenData.refresh_token || ''),
    token_type: tokenData.token_type || 'Bearer',
    scope: tokenData.scope || DEFAULT_GOOGLE_SCOPES,
    account_id: decodeIdTokenSub(tokenData.id_token) || email,
    expires_at: expiresAt,
  };
  const credential = await encryptSecret(env, JSON.stringify(stored));
  const id = crypto.randomUUID();
  const now = nowIso();
  await db(env).prepare('UPDATE provider_connections SET is_active = 0, updated_at = ? WHERE project_id = ? AND provider = ?').bind(now, projectId, 'colab').run();
  await db(env)
    .prepare(
      `INSERT INTO provider_connections
         (id, project_id, provider, label, account, credential_encrypted, is_active, is_enabled, status, expires_at, last_used_at, created_at, updated_at)
       VALUES (?, ?, 'colab', ?, ?, ?, 1, 1, 'connected', ?, NULL, ?, ?)`,
    )
    .bind(id, projectId, email || account, account, credential, expiresAt || null, now, now)
    .run();
  await ensureIntegration(env, projectId, 'colab_gpu', true);
  const scopes = String(stored.scope || '');
  if (DRIVE_SCOPES.every((scope) => scopes.split(/\s+/).includes(scope))) {
    await ensureIntegration(env, projectId, 'google_drive', true);
  }
  return { id, project_id: projectId, account, label: email || account, expires_at: expiresAt };
}

async function ensureIntegration(env, projectId, key, enabled) {
  const existing = await db(env).prepare('SELECT id FROM integrations WHERE project_id = ? AND key = ?').bind(projectId, key).first();
  const now = nowIso();
  if (existing) {
    await db(env)
      .prepare('UPDATE integrations SET enabled = ?, status = ?, updated_at = ? WHERE id = ?')
      .bind(enabled ? 1 : 0, enabled ? 'connected' : 'disabled', now, existing.id)
      .run();
    return;
  }
  const names = { colab_gpu: 'Google Colab', google_drive: 'Google Drive', github_mcp: 'GitHub' };
  const endpoints = { colab_gpu: COLAB_MCP_URL, google_drive: 'https://drivemcp.googleapis.com/mcp/v1', github_mcp: 'https://api.githubcopilot.com/mcp/' };
  await db(env)
    .prepare(
      `INSERT INTO integrations
         (id, project_id, key, name, type, description, endpoint, enabled, status, config_encrypted,
          permissions_json, health_json, last_error, last_checked_at, created_at, updated_at)
       VALUES (?, ?, ?, ?, 'mcp', '', ?, ?, ?, NULL, '{}', '{}', NULL, NULL, ?, ?)`,
    )
    .bind(crypto.randomUUID(), projectId, key, names[key] || key, endpoints[key] || '', enabled ? 1 : 0, enabled ? 'connected' : 'disabled', now, now)
    .run();
}

// ── Provider connections ────────────────────────────────────────────────────

function publicConnection(row) {
  return {
    id: row.id,
    project_id: row.project_id,
    provider: row.provider,
    label: row.label,
    account: row.account,
    is_active: !!row.is_active,
    is_enabled: !!row.is_enabled,
    status: row.status,
    expires_at: row.expires_at || '',
    edge_managed: String(row.credential_encrypted || '').startsWith('v1:'),
  };
}

export async function listConnections(env, projectId, provider = '') {
  const sql = provider
    ? 'SELECT * FROM provider_connections WHERE project_id = ? AND provider = ? ORDER BY created_at'
    : 'SELECT * FROM provider_connections WHERE project_id = ? ORDER BY created_at';
  const statement = provider ? db(env).prepare(sql).bind(projectId, provider) : db(env).prepare(sql).bind(projectId);
  const result = await statement.all();
  return (result.results || []).map(publicConnection);
}

export async function getConnection(env, projectId, id) {
  const row = await db(env).prepare('SELECT * FROM provider_connections WHERE id = ? AND project_id = ?').bind(id, projectId).first();
  return row || null;
}

export async function setActiveConnection(env, projectId, id) {
  const row = await getConnection(env, projectId, id);
  if (!row) return null;
  const now = nowIso();
  await db(env).prepare('UPDATE provider_connections SET is_active = 0, updated_at = ? WHERE project_id = ? AND provider = ?').bind(now, projectId, row.provider).run();
  await db(env)
    .prepare("UPDATE provider_connections SET is_active = 1, is_enabled = 1, status = 'connected', updated_at = ? WHERE id = ?")
    .bind(now, id)
    .run();
  return publicConnection({ ...row, is_active: 1, is_enabled: 1, status: 'connected' });
}

export async function deleteConnection(env, projectId, id) {
  const row = await getConnection(env, projectId, id);
  if (!row) return false;
  await db(env).prepare('DELETE FROM provider_connections WHERE id = ?').bind(id).run();
  return true;
}

export async function getActiveConnection(env, projectId, provider) {
  return db(env)
    .prepare('SELECT * FROM provider_connections WHERE project_id = ? AND provider = ? AND is_active = 1 AND is_enabled = 1 ORDER BY created_at DESC LIMIT 1')
    .bind(projectId, provider)
    .first();
}

export async function accessTokenForConnection(env, projectId, connection) {
  let stored;
  try {
    stored = JSON.parse(await decryptSecret(env, connection.credential_encrypted));
  } catch (err) {
    const error = new Error('This connection was migrated from the Python app. Reconnect Google in the edge console.');
    error.code = 'connection_reconnect_required';
    throw error;
  }
  let accessToken = String(stored.access_token || '');
  const expiresAt = stored.expires_at ? new Date(stored.expires_at).getTime() : 0;
  if (!accessToken || (expiresAt && expiresAt <= Date.now() + 60000)) {
    accessToken = await refreshGoogleToken(env, projectId, connection, stored);
  }
  await db(env).prepare('UPDATE provider_connections SET last_used_at = ? WHERE id = ?').bind(nowIso(), connection.id).run();
  return accessToken;
}

export async function refreshGoogleToken(env, projectId, connection, storedInput) {
  const stored = storedInput || JSON.parse(await decryptSecret(env, connection.credential_encrypted));
  const refreshToken = String(stored.refresh_token || '');
  if (!refreshToken) {
    const error = new Error('Google connection expired and has no refresh token. Reconnect the account.');
    error.code = 'google_reconnect_required';
    throw error;
  }
  const config = getOAuthConfig(env, projectId);
  const clientSecret = getOAuthSecret(env);
  const data = await tokenRequest({
    client_id: config.client_id,
    client_secret: clientSecret,
    refresh_token: refreshToken,
    grant_type: 'refresh_token',
  });
  const accessToken = String(data.access_token || '');
  if (!accessToken) {
    const error = new Error('Google did not return a refreshed token.');
    error.code = 'google_token_missing';
    throw error;
  }
  stored.access_token = accessToken;
  stored.refresh_token = String(data.refresh_token || refreshToken);
  const expiresAt = expiryIso(data);
  if (expiresAt) stored.expires_at = expiresAt;
  const now = nowIso();
  await db(env)
    .prepare("UPDATE provider_connections SET credential_encrypted = ?, expires_at = ?, status = 'connected', updated_at = ? WHERE id = ?")
    .bind(await encryptSecret(env, JSON.stringify(stored)), expiresAt || connection.expires_at || null, now, connection.id)
    .run();
  return accessToken;
}

// ── Supabase token storage (shared with Render backend) ─────────────────────
// Google OAuth tokens are stored in Supabase so both Cloudflare Pages (OAuth
// exchange) and Render (API calls) can access them without sharing Google
// credentials. Render reads tokens using SUPABASE_SERVICE_ROLE_KEY.

function supabaseHeaders(env) {
  const serviceRoleKey = String(env.SUPABASE_SERVICE_ROLE_KEY || '').trim();
  return {
    'apikey': serviceRoleKey,
    'Authorization': `Bearer ${serviceRoleKey}`,
    'Content-Type': 'application/json',
    'Prefer': 'return=representation',
  };
}

function supabaseUrl(env, path) {
  const base = String(env.SUPABASE_URL || '').replace(/\/+$/, '');
  return `${base}/rest/v1/${path.replace(/^\//, '')}`;
}

async function supabaseRequest(env, method, path, body = null) {
  const url = supabaseUrl(env, path);
  const init = {
    method,
    headers: supabaseHeaders(env),
  };
  if (body !== null) init.body = JSON.stringify(body);
  const response = await fetch(url, init);
  if (!response.ok) {
    const error = new Error(`Supabase request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

export async function storeGoogleConnectionInSupabase(env, projectId, tokenData, userId) {
  const serviceRoleKey = String(env.SUPABASE_SERVICE_ROLE_KEY || '').trim();
  const supabaseUrlEnv = String(env.SUPABASE_URL || '').trim();
  if (!serviceRoleKey || !supabaseUrlEnv) {
    const error = new Error('Supabase is not configured on Cloudflare Pages. Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY.');
    error.code = 'supabase_not_configured';
    throw error;
  }

  const accessToken = String((tokenData && tokenData.access_token) || '').trim();
  if (!accessToken) {
    const error = new Error('Google did not return an access token.');
    error.code = 'google_token_missing';
    throw error;
  }

  // Fetch Google user profile to get email.
  let email = '';
  try {
    const profileResp = await fetch(GOOGLE_USERINFO_URL, {
      headers: { authorization: `Bearer ${accessToken}`, accept: 'application/json' },
    });
    if (profileResp.ok) {
      const profileData = await profileResp.json();
      email = String(profileData.email || profileData.sub || '');
    }
  } catch (_) {
    // Ignore profile fetch errors; fall back to id_token sub.
  }
  const accountId = decodeIdTokenSub(tokenData.id_token) || email;
  const expiresAt = expiryIso(tokenData);

  const stored = {
    access_token: accessToken,
    refresh_token: String(tokenData.refresh_token || ''),
    token_type: tokenData.token_type || 'Bearer',
    scope: tokenData.scope || DEFAULT_GOOGLE_SCOPES,
    account_id: accountId,
    expires_at: expiresAt || null,
  };

  const now = new Date().toISOString();

  // Deactivate any existing active connection for this (project_id, provider)
  // to satisfy the unique partial index uq_provider_connections_active.
  try {
    await supabaseRequest(env, 'PATCH', `provider_connections?project_id=eq.${encodeURIComponent(projectId)}&provider=eq.colab&is_active=eq.true`, {
      is_active: false,
      updated_at: now,
    });
  } catch (_) {
    // Non-fatal: if there are no existing active rows, the PATCH still succeeds
    // (affects 0 rows). Ignore errors here and proceed to insert.
  }

  // Insert provider connection in Supabase (id is always unique).
  await supabaseRequest(env, 'POST', `provider_connections`, {
    id: crypto.randomUUID(),
    project_id: projectId,
    provider: 'colab',
    label: email || accountId || 'Google account',
    account: email || accountId,
    credential_encrypted: await encryptSecret(env, JSON.stringify(stored)),
    is_active: true,
    is_enabled: true,
    status: 'connected',
    expires_at: expiresAt || null,
    created_at: now,
    updated_at: now,
  });

  // Upsert or create user in Supabase agentmesh_users.
  // Non-fatal if the user doesn't exist yet — Render's /auth/google/complete
  // handles user creation in the shared database.
  if (email) {
    try {
      await supabaseRequest(env, 'POST', 'agentmesh_users?on_conflict=email', {
        email: email.toLowerCase(),
        google_sub: accountId || null,
        last_login_at: now,
      });
    } catch (_) {
      // User may not exist yet; Render will create it on /auth/google/complete.
    }
  }

  return { id: crypto.randomUUID(), project_id: projectId, account: email || accountId, label: email || accountId, expires_at: expiresAt || null };
}

export async function getGoogleConnectionFromSupabase(env, projectId) {
  const serviceRoleKey = String(env.SUPABASE_SERVICE_ROLE_KEY || '').trim();
  const supabaseUrlEnv = String(env.SUPABASE_URL || '').trim();
  if (!serviceRoleKey || !supabaseUrlEnv) return null;

  try {
    const data = await supabaseRequest(env, 'GET', `provider_connections?project_id=eq.${projectId}&provider=eq.colab&is_active=eq.true&select=*`);
    if (data && data.length > 0) {
      return data[0];
    }
  } catch (_) {
    return null;
  }
  return null;
}

export async function refreshGoogleTokenFromSupabase(env, projectId, connection) {
  const stored = JSON.parse(await decryptSecret(env, connection.credential_encrypted));
  const refreshToken = String(stored.refresh_token || '');
  if (!refreshToken) return null;

  const config = getOAuthConfig(env, projectId);
  const clientSecret = getOAuthSecret(env);

  const tokenResponse = await fetch(GOOGLE_TOKEN_URL, {
    method: 'POST',
    headers: { 'content-type': 'application/x-www-form-urlencoded', accept: 'application/json' },
    body: new URLSearchParams({
      client_id: config.client_id,
      client_secret: clientSecret,
      refresh_token: refreshToken,
      grant_type: 'refresh_token',
    }).toString(),
  });

  if (!tokenResponse.ok) return null;
  const data = await tokenResponse.json();
  const accessToken = String(data.access_token || '');
  if (!accessToken) return null;

  stored.access_token = accessToken;
  stored.refresh_token = String(data.refresh_token || refreshToken);
  const expiresAt = expiryIso(data);
  if (expiresAt) stored.expires_at = expiresAt;

  await supabaseRequest(env, 'PATCH', `provider_connections?id=eq.${connection.id}`, {
    credential_encrypted: await encryptSecret(env, JSON.stringify(stored)),
    expires_at: expiresAt || null,
    status: 'connected',
    updated_at: nowIso(),
  });

  return accessToken;
}

export async function accessTokenForConnectionFromSupabase(env, projectId, connection) {
  let stored;
  try {
    stored = JSON.parse(await decryptSecret(env, connection.credential_encrypted));
  } catch (err) {
    const error = new Error('This connection was migrated from the Python app. Reconnect Google in the edge console.');
    error.code = 'connection_reconnect_required';
    throw error;
  }
  let accessToken = String(stored.access_token || '');
  const expiresAt = stored.expires_at ? new Date(stored.expires_at).getTime() : 0;
  if (!accessToken || (expiresAt && expiresAt <= Date.now() + 60000)) {
    accessToken = await refreshGoogleTokenFromSupabase(env, projectId, connection, stored);
  }
  return accessToken;
}

export { b64urlEncode, decodeIdTokenSub, sha256Hex, randomToken };
