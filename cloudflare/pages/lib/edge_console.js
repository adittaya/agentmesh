/* Edge console: a small, serverless UI for the Worker-native auth/control plane.
 *
 * The page only talks to same-origin `/api/console/*` endpoints. Secrets are
 * posted once and never rendered back. Google OAuth is a top-level redirect,
 * so the client secret never touches the browser bundle.
 */

import {
  SESSION_COOKIE,
  authenticateOwner,
  buildAuthorizeUrl,
  clearOAuthState,
  clearSessionCookie,
  createOwner,
  currentSession,
  defaultRedirectUri,
  deleteConnection,
  destroySession,
  exchangeGoogleCode,
  getOAuthConfig,
  GOOGLE_AUTH_URL,
  GOOGLE_TOKEN_URL,
  listConnections,
  listProjects,
  nowIso,
  oauthStateValid,
  projectExists,
  randomToken,
  sessionCookie,
  setOAuthState,
  sha256Hex,
  storeGoogleConnectionInSupabase,
  upsertProjects,
} from './edge_auth.js';
import { handleStorage } from './edge_storage.js';

const CONSOLE_CSP =
  "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; " +
  "form-action 'self'; base-uri 'none'; frame-ancestors 'none'";

function headers(extra = {}) {
  return {
    'cache-control': 'no-store',
    'x-content-type-options': 'nosniff',
    'x-frame-options': 'DENY',
    'referrer-policy': 'no-referrer',
    'permissions-policy': 'camera=(), microphone=(), geolocation=()',
    'content-security-policy': CONSOLE_CSP,
    ...extra,
  };
}

function json(data, status = 200, extra = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: headers({ 'content-type': 'application/json; charset=utf-8', ...extra }),
  });
}

function redirect(location, extra = {}) {
  return new Response(null, { status: 303, headers: headers({ location, ...extra }) });
}

function sameOrigin(request) {
  const origin = request.headers.get('origin');
  if (origin) {
    try {
      if (new URL(origin).host === new URL(request.url).host) return true;
    } catch (_) {
      return false;
    }
    return false;
  }
  const marker = request.headers.get('x-requested-with');
  return marker === 'agentmesh-console';
}

async function readJson(request) {
  try {
    return await request.json();
  } catch (_) {
    return {};
  }
}

function errorPayload(error) {
  return { error: { code: (error && error.code) || 'error', message: String((error && error.message) || error) } };
}

// ── API ─────────────────────────────────────────────────────────────────────

export async function handleConsoleApi(request, env, url) {
  const path = url.pathname;
  if (!path.startsWith('/api/console/')) return null;

  try {
    if (request.method === 'GET' && path === '/api/console/state') {
      return await stateResponse(request, env, url);
    }
    // Server-to-server session check used by the website backend to accept a
    // console login. Returns only the owner email, never secrets.
    if (request.method === 'GET' && path === '/api/console/whoami') {
      const session = await currentSession(env, request);
      if (!session) return json({ authenticated: false }, 401);
      return json({ authenticated: true, email: session.user.email });
    }
    if (request.method !== 'GET' && !sameOrigin(request)) {
      return json({ error: { code: 'csrf', message: 'Cross-origin request rejected.' } }, 403);
    }
    if (request.method === 'POST' && path === '/api/console/login') {
      return await login(request, env);
    }
    if (request.method === 'POST' && path === '/api/console/signup') {
      return await signup(request, env);
    }
    if (request.method === 'POST' && path === '/api/console/logout') {
      await destroySession(env, request);
      return json({ ok: true }, 200, { 'set-cookie': clearSessionCookie() });
    }
    if (request.method === 'POST' && path === '/api/console/project') {
      return await selectProject(request, env);
    }
    if (request.method === 'POST' && path === '/api/console/oauth-config') {
      return json(
        {
          error: {
            code: 'oauth_managed_in_worker_secrets',
            message:
              'Google OAuth is configured once with GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET Cloudflare Worker secrets. Per-project OAuth client settings are not stored.',
          },
        },
        410,
      );
    }
    const activate = path.match(/^\/api\/console\/connections\/([^/]+)\/activate$/);
    if (request.method === 'POST' && activate) {
      return await activateConnection(request, env, url, decodeURIComponent(activate[1]));
    }
    const remove = path.match(/^\/api\/console\/connections\/([^/]+)$/);
    if (request.method === 'DELETE' && remove) {
      return await removeConnection(request, env, url, decodeURIComponent(remove[1]));
    }
    if (path.startsWith('/api/console/storage')) {
      return await handleStorage(request, env, url);
    }
    return json({ error: { code: 'not_found', message: 'Unknown console endpoint.' } }, 404);
  } catch (error) {
    return json(errorPayload(error), 400);
  }
}

// Project CRUD still runs on the legacy website (Postgres). When the browser
// also holds a website session cookie, mirror that catalogue into D1 so the
// console's selector is not stale. Falls back to D1 when the backend is
// unreachable or the visitor is not signed into the website.
function backendInit(request, method = 'GET', body) {
  const cookie = request.headers.get('cookie') || '';
  const init = {
    method,
    headers: { accept: 'application/json', ...(cookie ? { cookie } : {}) },
  };
  if (body !== undefined) {
    init.headers['content-type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  if (typeof AbortSignal !== 'undefined' && AbortSignal.timeout) init.signal = AbortSignal.timeout(2000);
  return init;
}

async function backendJson() {
  return null;
}

async function syncProjects(request, env) {
  return listProjects(env);
}

async function backendGoogle() {
  return null;
}

async function stateResponse(request, env, url) {
  const session = await currentSession(env, request);
  if (!session) {
    const hasOwner = !!(await safeOwnerExists(env));
    return json({ authenticated: false, has_owner: hasOwner });
  }
  // Note: Cloudflare-native only; no Render backend sync needed.
  const projects = await listProjects(env);
  let projectId = String(url.searchParams.get('project_id') || session.projectId || 'default');
  if (!(await projectExists(env, projectId))) projectId = 'default';
  if (projectId !== session.projectId) await setSessionProject(env, session.id, projectId);
  // The website backend is the store MCP execution reads. When it answers,
  // show and edit its Google settings instead of the edge-only copies.
  const backend = await backendGoogle(request, env, projectId);
  const oauth = backend
    ? { ...(backend.oauth || {}), source: 'backend', secret_is_edge: true }
    : await getOAuthConfig(env, projectId, url.host);
  const connections = backend
    ? (backend.connections || []).map((connection) => ({ ...connection, source: 'backend' }))
    : await listConnections(env, projectId, 'colab');
  return json({
    authenticated: true,
    user: { email: session.user.email },
    has_owner: true,
    projects,
    project_id: projectId,
    oauth,
    connections,
    backend_available: !!backend,
    auth_secret_configured: !!(env.AUTH_SECRET || env.SECRET_KEY),
  });
}

async function safeOwnerExists(env) {
  try {
    const row = await env.DB.prepare('SELECT id FROM agentmesh_users LIMIT 1').first();
    return !!row;
  } catch (_) {
    return false;
  }
}

async function login(request, env) {
  const body = await readJson(request);
  const user = await authenticateOwner(env, body.email, body.password);
  if (!user) return json({ error: { code: 'invalid_credentials', message: 'Invalid email or password.' } }, 401);
  const token = await createSession(env, user.id, request);
  return json(
    { ok: true, user: { email: user.email } },
    200,
    { 'set-cookie': sessionCookie(token) },
  );
}

async function signup(request, env) {
  const body = await readJson(request);
  if (body.password !== body.confirm_password) {
    return json({ error: { code: 'password_mismatch', message: 'Passwords do not match.' } }, 400);
  }
  const user = await createOwner(env, body.email, body.password);
  const token = await createSession(env, user.id, request);
  return json({ ok: true, user: { email: user.email } }, 201, { 'set-cookie': sessionCookie(token) });
}

async function selectProject(request, env) {
  const session = await currentSession(env, request);
  if (!session) return json({ error: { code: 'unauthorized', message: 'Sign in first.' } }, 401);
  const body = await readJson(request);
  const projectId = String(body.project_id || '');
  if (!(await projectExists(env, projectId))) {
    return json({ error: { code: 'unknown_project', message: 'Unknown project.' } }, 404);
  }
  await setSessionProject(env, session.id, projectId);
  return json({ ok: true, project_id: projectId });
}

async function activateConnection(request, env, url, id) {
  const session = await currentSession(env, request);
  if (!session) return json({ error: { code: 'unauthorized', message: 'Sign in first.' } }, 401);
  const body = await readJson(request);
  const projectId = String(body.project_id || url.searchParams.get('project_id') || session.projectId || 'default');
  const synced = await backendJson(
    request,
    env,
    `/${encodeURIComponent(projectId)}/api/v1/console/connections/${encodeURIComponent(id)}/activate`,
    'POST',
  );
  if (synced && synced.ok) return json({ ok: true, connection: synced.data.connection });
  if (synced && synced.status !== 404) return json(synced.data, synced.status);
  const connection = await setActiveConnection(env, projectId, id);
  if (!connection) return json({ error: { code: 'not_found', message: 'Connection not found.' } }, 404);
  return json({ ok: true, connection });
}

async function removeConnection(request, env, url, id) {
  const session = await currentSession(env, request);
  if (!session) return json({ error: { code: 'unauthorized', message: 'Sign in first.' } }, 401);
  const projectId = String(url.searchParams.get('project_id') || session.projectId || 'default');
  const synced = await backendJson(
    request,
    env,
    `/${encodeURIComponent(projectId)}/api/v1/console/connections/${encodeURIComponent(id)}`,
    'DELETE',
  );
  if (synced && synced.ok) return json({ ok: true });
  if (synced && synced.status !== 404) return json(synced.data, synced.status);
  const removed = await deleteConnection(env, projectId, id);
  if (!removed) return json({ error: { code: 'not_found', message: 'Connection not found.' } }, 404);
  return json({ ok: true });
}

// ── Google OAuth redirects ──────────────────────────────────────────────────

export async function handleGoogleStart(request, env, url) {
  const session = await currentSession(env, request);
  if (!session) return redirect('/console?login=1');
  const requested = String(url.searchParams.get('project') || session.projectId || 'default');
  const projectId = (await projectExists(env, requested)) ? requested : 'default';
  const config = getOAuthConfig(env, projectId, url.host);
  if (!config.configured) {
    return redirect(`/console?oauth=config&project=${encodeURIComponent(projectId)}`);
  }
  const state = await setOAuthState(env, session.id, projectId, 'connect');
  return redirect(buildAuthorizeUrl(config, state));
}

export async function handleGoogleCallback(request, env, url) {
  const session = await currentSession(env, request);
  if (!session) return null;
  const error = url.searchParams.get('error');
  const state = url.searchParams.get('state') || '';
  // The dashboard and edge console share one canonical callback path. Only
  // claim the callback when this edge session has a matching pending state;
  // otherwise fall through so the dashboard can finish its own flow.
  if (!session.oauthState) return null;
  if (!error && !oauthStateValid(session, state)) return null;
  const projectId = session.oauthProject || session.projectId || 'default';
  const back = `/console?project=${encodeURIComponent(projectId)}`;
  if (error) {
    await clearOAuthState(env, session.id);
    return redirect(`${back}&oauth=cancelled`);
  }
  await clearOAuthState(env, session.id);
  const code = url.searchParams.get('code') || '';
  if (!code) return redirect(`${back}&oauth=error&reason=code`);
  try {
    const redirectUri = defaultRedirectUri(url.host, projectId);
    const tokenData = await exchangeGoogleCode(env, projectId, code, redirectUri);
    await storeGoogleConnection(env, projectId, tokenData);
    return redirect(`${back}&oauth=ok`);
  } catch (err) {
    return redirect(`${back}&oauth=error&reason=${encodeURIComponent((err && err.code) || 'exchange')}`);
  }
}

// ── Public Google OAuth (website login) ─────────────────────────────────────
// Handles /auth/google/start and /auth/google/callback for ALL users (not just
// edge console). Uses Cloudflare Worker secrets GOOGLE_CLIENT_ID /
// GOOGLE_CLIENT_SECRET. Stores tokens in Supabase (shared with Render backend).

export async function handleGoogleOAuthStart(request, env, url) {
  const config = getOAuthConfig(env, 'default', url.host);
  if (!config.configured) {
    return redirect('/login?oauth=not_configured');
  }

  const owner = await getOwner(env);
  if (!owner) {
    return redirect('/signup');
  }

  const projectId = 'default';

  // Create or reuse an edge session for OAuth state binding.
  let session = await currentSession(env, request);
  if (!session) {
    const token = randomToken(32);
    const sessionId = await sha256Hex(token);
    const now = nowIso();
    await db(env)
      .prepare(
        `INSERT INTO edge_sessions (id, user_id, project_id, user_agent, created_at, last_seen_at, expires_at)
         VALUES (?, ?, ?, ?, ?, ?, ?)`,
      )
      .bind(sessionId, owner.id, projectId, (request.headers.get('user-agent') || '').slice(0, 300), now, now, futureIso(SESSION_TTL_MS))
      .run();
    session = { id: sessionId, userId: owner.id, projectId };
  }

  const state = randomToken(32);
  await setOAuthState(env, session.id, projectId, 'connect');

  const params = new URLSearchParams({
    client_id: config.client_id,
    redirect_uri: config.redirect_uri,
    response_type: 'code',
    scope: config.scopes,
    state,
    access_type: 'offline',
    prompt: 'consent',
    include_granted_scopes: 'true',
  });

  return redirect(`${GOOGLE_AUTH_URL}?${params.toString()}`);
}

export async function handleGoogleOAuthCallback(request, env, url) {
  const error = url.searchParams.get('error');
  const state = url.searchParams.get('state') || '';
  const code = url.searchParams.get('code') || '';

  if (error) {
    return redirect(`/login?oauth=error&reason=${encodeURIComponent(error)}`);
  }
  if (!code || !state) {
    return redirect('/login?oauth=error&reason=missing_params');
  }

  // Find the edge session with this state token.
  const sessionRow = await db(env)
    .prepare('SELECT * FROM edge_sessions WHERE oauth_state = ?')
    .bind(state)
    .first();
  if (!sessionRow) {
    return redirect('/login?oauth=error&reason=invalid_state');
  }

  const projectId = sessionRow.oauth_project || 'default';
  const userId = sessionRow.user_id;

  // Consume the state.
  await db(env)
    .prepare('UPDATE edge_sessions SET oauth_state = NULL, oauth_project = NULL, oauth_intent = NULL, oauth_state_at = NULL WHERE id = ?')
    .bind(sessionRow.id)
    .run();

  const config = getOAuthConfig(env, projectId, url.host);
  const clientSecret = getOAuthSecret(env);

  // Exchange authorization code for tokens.
  const tokenResponse = await fetch(GOOGLE_TOKEN_URL, {
    method: 'POST',
    headers: { 'content-type': 'application/x-www-form-urlencoded', accept: 'application/json' },
    body: new URLSearchParams({
      client_id: config.client_id,
      client_secret: clientSecret,
      code,
      grant_type: 'authorization_code',
      redirect_uri: config.redirect_uri,
    }).toString(),
  });

  if (!tokenResponse.ok) {
    return redirect(`/login?oauth=error&reason=token_exchange_failed`);
  }
  const tokenData = await tokenResponse.json();

  // Store tokens in Supabase (shared with Render backend).
  await storeGoogleConnectionInSupabase(env, projectId, tokenData, userId);

  // Get user email from Google profile.
  const email = await fetchGoogleProfile(tokenData.access_token);

  // Ask Render to create/sign in the user session.
  const renderOrigin = String(env.RENDER_ORIGIN || 'https://agentmesh-v15c.onrender.com').replace(/\/+$/, '');
  let renderSetCookie = '';
  try {
    const renderResp = await fetch(`${renderOrigin}/auth/google/complete`, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
      },
      body: JSON.stringify({
        email: email || '',
        google_sub: decodeIdTokenSub(tokenData.id_token) || '',
      }),
    });
    renderSetCookie = renderResp.headers.get('set-cookie') || '';
  } catch (_) {
    // Render call failure is non-fatal; tokens are already in Supabase.
  }

  // Set edge session as authenticated user.
  await db(env)
    .prepare(`UPDATE edge_sessions SET user_id = ?, last_seen_at = ? WHERE id = ?`)
    .bind(userId, nowIso(), sessionRow.id)
    .run();

  const redirectResponse = redirect('/connections');
  if (renderSetCookie) {
    redirectResponse.headers.set('set-cookie', renderSetCookie);
  }
  redirectResponse.headers.set('set-cookie', sessionCookie(randomToken(32)));
  return redirectResponse;
}

// ── Page, CSS and client JS ─────────────────────────────────────────────────

export function consoleAsset(kind) {
  if (kind === 'html') {
    return new Response(consoleHtml(), { headers: headers({ 'content-type': 'text/html; charset=utf-8' }) });
  }
  if (kind === 'css') {
    return new Response(consoleCss(), { headers: headers({ 'content-type': 'text/css; charset=utf-8' }) });
  }
  if (kind === 'js') {
    return new Response(consoleJs(), { headers: headers({ 'content-type': 'application/javascript; charset=utf-8' }) });
  }
  return new Response('Not found', { status: 404, headers: headers() });
}

export function consoleHtml() {
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>AgentMesh edge console</title>
<link rel="stylesheet" href="/console/app.css">
</head>
<body>
<header class="topbar">
  <div class="brand"><span class="dot"></span> AgentMesh <small>edge console</small></div>
  <div id="who" class="who"></div>
</header>
<main>
  <section id="auth" class="card hidden" aria-live="polite">
    <h1 id="auth-title">Sign in</h1>
    <p class="muted" id="auth-sub">Use the AgentMesh owner account.</p>
    <div id="auth-notice" class="notice hidden"></div>
    <form id="login-form" class="stack">
      <label>Email <input id="login-email" type="email" autocomplete="username" required></label>
      <label>Password <input id="login-password" type="password" autocomplete="current-password" required></label>
      <button type="submit">Sign in</button>
    </form>
    <form id="signup-form" class="stack hidden">
      <label>Email <input id="signup-email" type="email" autocomplete="username" required></label>
      <label>Password <input id="signup-password" type="password" autocomplete="new-password" minlength="8" required></label>
      <label>Confirm password <input id="signup-confirm" type="password" autocomplete="new-password" minlength="8" required></label>
      <button type="submit">Create owner account</button>
    </form>
  </section>

  <section id="app" class="hidden">
    <div id="app-notice" class="notice hidden"></div>
    <div class="toolbar">
      <label class="inline">Project
        <select id="project"></select>
      </label>
      <div class="spacer"></div>
      <button id="refresh" class="secondary" type="button">Refresh</button>
      <button id="logout" class="secondary" type="button">Sign out</button>
    </div>

    <section class="card">
      <h2>Google OAuth client</h2>
      <p class="muted">Google OAuth is configured once for the whole deployment with Cloudflare Worker secrets <code>GOOGLE_CLIENT_ID</code> and <code>GOOGLE_CLIENT_SECRET</code>. No project-level client ID or secret is stored here. Add the single redirect URI below once to <strong>Authorized redirect URIs</strong> in Google Cloud; it works for every project, so new projects need no Google Cloud changes.</p>
      <div class="stack">
        <div class="statusline">Status: <span id="oauth-status">not configured</span></div>
        <label>Redirect URI <input id="redirect_uri" spellcheck="false" readonly></label>
        <label>Required scopes <input id="scopes" spellcheck="false" readonly></label>
        <div class="actions">
          <a id="connect" class="button secondary" href="#">Connect Google</a>
        </div>
      </div>
    </section>

    <section class="card">
      <h2>Google connections</h2>
      <p class="muted">The active connection is used by the edge Colab tools. Reconnect after rotating your OAuth client.</p>
      <div id="connections" class="connections"></div>
    </section>

    <section class="card">
      <h2>MCP endpoints</h2>
      <p class="muted">Point Gemini or any MCP client at one of these URLs.</p>
      <ul class="mono">
        <li id="mcp-default">/Collab/MCP</li>
        <li id="mcp-project">/__project__/Collab/MCP</li>
      </ul>
    </section>

    <section class="card" id="storage-card">
      <h2>Storage management</h2>
      <p class="muted">Dropzone files in D1 + Tigris storage. Download, extend expiry, delete individually or in bulk, and clean up expired files. Applies to the selected project.</p>
      <div id="storage-stats" class="storage-stats"></div>
      <div class="storage-tools">
        <input id="storage-q" type="search" placeholder="Search filename or token…" aria-label="Search files">
        <select id="storage-filter" aria-label="Filter files">
          <option value="all">All files</option>
          <option value="active">Active</option>
          <option value="expired">Expired</option>
          <option value="expiring">Expiring ≤48h</option>
        </select>
        <select id="storage-sort" aria-label="Sort files">
          <option value="date_desc">Newest first</option>
          <option value="date_asc">Oldest first</option>
          <option value="size_desc">Largest first</option>
          <option value="size_asc">Smallest first</option>
          <option value="downloads_desc">Most downloaded</option>
          <option value="name_asc">Name A–Z</option>
        </select>
        <button id="storage-refresh" class="secondary" type="button">Refresh</button>
      </div>
      <div class="storage-actions">
        <button id="storage-cleanup" class="secondary" type="button">Clean up expired</button>
        <button id="storage-bulk-delete" class="danger" type="button" disabled>Delete selected (<span id="storage-selected-count">0</span>)</button>
      </div>
      <div id="storage-list" class="storage-list"></div>
      <p id="storage-empty" class="muted hidden">No files match. Upload via the artifact tools or Colab download-to-dropzone.</p>
      <button id="storage-more" class="secondary hidden" type="button">Load more</button>
    </section>
  </section>
</main>
<script src="/console/app.js" defer></script>
</body>
</html>`;
}

export function consoleCss() {
  return `:root {
  color-scheme: dark;
  --bg: #0b0f17;
  --panel: #131a26;
  --panel-2: #0f1520;
  --line: #243145;
  --text: #e6edf7;
  --muted: #8fa3bf;
  --accent: #5eead4;
  --accent-2: #38bdf8;
  --danger: #f87171;
  --warn: #fbbf24;
}
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; }
html { -webkit-text-size-adjust: 100%; }
body {
  min-height: 100vh;
  min-height: 100dvh;
  font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  background: radial-gradient(1200px 600px at 10% -10%, #16304a 0%, transparent 60%), var(--bg);
  color: var(--text);
}
.topbar {
  display: flex; align-items: center; justify-content: space-between;
  padding: 18px 28px; border-bottom: 1px solid var(--line); background: rgba(10,15,23,.7);
  position: sticky; top: 0; backdrop-filter: blur(8px); z-index: 10;
}
.brand { font-weight: 700; letter-spacing: .2px; display: flex; align-items: center; gap: 10px; }
.brand small { color: var(--muted); font-weight: 500; margin-left: 4px; }
.dot { width: 10px; height: 10px; border-radius: 50%; background: linear-gradient(135deg, var(--accent), var(--accent-2)); box-shadow: 0 0 18px rgba(94,234,212,.6); }
.who { color: var(--muted); font-size: 14px; }
main { max-width: 880px; margin: 0 auto; padding: 28px 20px 80px; }
.card {
  background: linear-gradient(180deg, var(--panel), var(--panel-2));
  border: 1px solid var(--line); border-radius: 16px; padding: 22px; margin-bottom: 20px;
  box-shadow: 0 18px 50px rgba(0,0,0,.28);
}
h1 { margin: 0 0 6px; font-size: 24px; }
h2 { margin: 0 0 6px; font-size: 18px; }
.muted { color: var(--muted); margin: 0 0 16px; line-height: 1.5; }
.stack { display: grid; gap: 14px; }
label { display: grid; gap: 6px; font-size: 13px; color: var(--muted); }
label.inline { display: inline-flex; align-items: center; gap: 10px; }
input, select {
  width: 100%; padding: 11px 12px; border-radius: 10px; border: 1px solid var(--line);
  background: #0b1220; color: var(--text); font-size: 16px; outline: none;
}
input:focus, select:focus { border-color: var(--accent-2); box-shadow: 0 0 0 3px rgba(56,189,248,.15); }
label.inline select { width: auto; min-width: 180px; }
button, .button {
  display: inline-flex; align-items: center; justify-content: center; gap: 8px;
  padding: 10px 16px; border-radius: 10px; border: 1px solid transparent;
  background: linear-gradient(135deg, var(--accent), var(--accent-2)); color: #04121a;
  font-weight: 700; font-size: 14px; cursor: pointer; text-decoration: none;
}
button:hover, .button:hover { filter: brightness(1.06); }
button.secondary, .button.secondary { background: transparent; border-color: var(--line); color: var(--text); }
button.danger { background: transparent; border-color: rgba(248,113,113,.4); color: var(--danger); }
.toolbar { display: flex; align-items: center; gap: 12px; margin-bottom: 20px; }
.spacer { flex: 1; }
.actions { display: flex; gap: 12px; flex-wrap: wrap; margin-top: 4px; }
.statusline { color: var(--muted); font-size: 13px; }
#oauth-status.ok { color: var(--accent); }
#oauth-status.warn { color: var(--warn); }
.notice { padding: 12px 14px; border-radius: 10px; margin-bottom: 16px; font-size: 14px; border: 1px solid var(--line); background: #0b1220; }
.notice.ok { border-color: rgba(94,234,212,.4); color: var(--accent); }
.notice.error { border-color: rgba(248,113,113,.4); color: var(--danger); }
.connections { display: grid; gap: 12px; }
.connection { display: flex; align-items: center; gap: 12px; padding: 14px; border: 1px solid var(--line); border-radius: 12px; background: #0b1220; }
.connection .meta { flex: 1; min-width: 0; }
.connection .account { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.connection .sub { color: var(--muted); font-size: 12px; margin-top: 3px; }
.badge { font-size: 11px; padding: 3px 8px; border-radius: 999px; border: 1px solid var(--line); color: var(--muted); }
.badge.active { color: var(--accent); border-color: rgba(94,234,212,.45); }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--muted); font-size: 13px; line-height: 1.9; padding-left: 18px; max-width: 100%; overflow-wrap: anywhere; }
.storage-stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 12px; margin-bottom: 16px; }
.storage-stat { border: 1px solid var(--line); border-radius: 12px; padding: 12px 14px; background: #0b1220; }
.storage-stat .v { font-size: 20px; font-weight: 700; }
.storage-stat .k { color: var(--muted); font-size: 12px; margin-top: 2px; }
.storage-stat.warn .v { color: var(--warn); }
.storage-tools { display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; }
.storage-tools input[type="search"] { flex: 1; min-width: 180px; }
.storage-tools select { width: auto; }
.storage-actions { display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 14px; }
.storage-list { display: grid; gap: 10px; }
.storage-row { display: flex; align-items: flex-start; gap: 10px; padding: 12px 14px; border: 1px solid var(--line); border-radius: 12px; background: #0b1220; flex-wrap: wrap; }
.storage-row .meta { flex: 1; min-width: 200px; }
.storage-row .fname { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.storage-row .sub { color: var(--muted); font-size: 12px; margin-top: 3px; }
.storage-row .acts { display: flex; gap: 8px; flex-wrap: wrap; }
.storage-row button { padding: 7px 10px; font-size: 12px; }
.badge.expired { color: var(--danger); border-color: rgba(248,113,113,.45); }
.badge.expiring { color: var(--warn); border-color: rgba(251,191,36,.45); }
.token { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; }
.hidden { display: none !important; }
@media (max-width: 620px) {
  .topbar { padding: calc(12px + env(safe-area-inset-top)) 16px 12px; }
  main { padding: 20px 14px calc(48px + env(safe-area-inset-bottom)); }
  .card { padding: 18px 16px; }
  h1 { font-size: 21px; }
  .toolbar { flex-wrap: wrap; }
  .connection { flex-wrap: wrap; }
}
@media (pointer: coarse) {
  button, .button { min-height: 44px; }
  input, select { min-height: 48px; }
  .storage-row button { min-height: 40px; padding: 9px 12px; font-size: 13px; }
  a, button { -webkit-tap-highlight-color: rgba(94, 234, 212, 0.16); }
}
button, .button, a, summary, input, select, textarea { touch-action: manipulation; }
`;
}

export function consoleJs() {
  return `'use strict';
var state = null;
function $(id) { return document.getElementById(id); }
function esc(value) {
  return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
    return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
  });
}
function notice(el, message, kind) {
  if (!message) { el.className = 'notice hidden'; el.textContent = ''; return; }
  el.className = 'notice ' + (kind || '');
  el.textContent = message;
}
async function api(path, method, body) {
  var init = { method: method || 'GET', credentials: 'same-origin', headers: { 'x-requested-with': 'agentmesh-console' } };
  if (body !== undefined) { init.headers['content-type'] = 'application/json'; init.body = JSON.stringify(body); }
  var res = await fetch(path, init);
  var data = {};
  try { data = await res.json(); } catch (e) { data = {}; }
  if (!res.ok) {
    var err = new Error((data.error && data.error.message) || ('HTTP ' + res.status));
    err.code = data.error && data.error.code;
    throw err;
  }
  return data;
}
function queryParam(name) {
  var value = new URLSearchParams(location.search).get(name);
  return value || '';
}
function setAuthMode(signup) {
  $('auth-title').textContent = signup ? 'Create owner account' : 'Sign in';
  $('auth-sub').textContent = signup ? 'The owner account controls this AgentMesh deployment.' : 'Use the AgentMesh owner account.';
  $('login-form').classList.toggle('hidden', signup);
  $('signup-form').classList.toggle('hidden', !signup);
}
async function load(projectId) {
  var suffix = projectId ? ('?project_id=' + encodeURIComponent(projectId)) : '';
  state = await api('/api/console/state' + suffix);
  render();
}
function render() {
  var auth = !!state.authenticated;
  $('app').classList.toggle('hidden', !auth);
  $('auth').classList.toggle('hidden', auth);
  $('who').textContent = auth ? state.user.email : '';
  if (!auth) { setAuthMode(!state.has_owner); return; }
  var select = $('project');
  select.innerHTML = (state.projects || []).map(function (project) {
    var selected = project.id === state.project_id ? ' selected' : '';
    return '<option value="' + esc(project.id) + '"' + selected + '>' + esc(project.name) + '</option>';
  }).join('');
  var oauth = state.oauth || {};
  $('redirect_uri').value = oauth.redirect_uri || '';
  $('scopes').value = oauth.scopes || '';
  var status = $('oauth-status');
  if (oauth.configured) { status.textContent = 'configured (Cloudflare Worker secrets)'; status.className = 'ok'; }
  else { status.textContent = 'not configured — add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET to Cloudflare Worker secrets'; status.className = 'warn'; }
  var connectProject = encodeURIComponent(state.project_id);
  $('connect').href = state.backend_available
    ? '/auth/google/start?project=' + connectProject + '&next=' + encodeURIComponent('/console?project=' + state.project_id)
    : '/auth/google/start?edge=1&project=' + connectProject;
  $('mcp-default').textContent = location.origin + '/Collab/MCP';
  $('mcp-project').textContent = location.origin + '/' + state.project_id + '/Collab/MCP';
  renderConnections(state.connections || []);
  loadStorage(true);
}
function renderConnections(connections) {
  var host = $('connections');
  if (!connections.length) {
    host.innerHTML = '<p class="muted">No Google connection yet. Save an OAuth client and connect an account.</p>';
    return;
  }
  host.innerHTML = connections.map(function (conn) {
    var badge = conn.is_active ? '<span class="badge active">active</span>' : '<span class="badge">standby</span>';
    var when = conn.expires_at ? ('expires ' + esc(conn.expires_at.slice(0, 16).replace('T', ' ') + ' UTC')) : 'no expiry recorded';
    var activate = conn.is_active ? '' : '<button class="secondary" data-action="activate" data-id="' + esc(conn.id) + '">Use</button>';
    var origin = conn.source === 'backend' ? ' &middot; website (MCP)' : '';
    return '<div class="connection"><div class="meta"><div class="account">' + esc(conn.account || conn.label) + '</div>' +
      '<div class="sub">' + badge + ' &middot; ' + when + origin + '</div></div>' +
      activate + '<button class="danger" data-action="delete" data-id="' + esc(conn.id) + '">Remove</button></div>';
  }).join('');
}
var storageState = { items: [], total: 0, stats: null, offset: 0, limit: 100, selected: {} };
function fmtBytes(n) {
  n = Number(n || 0);
  if (n < 1024) return n + ' B';
  var units = ['KB', 'MB', 'GB', 'TB'];
  var v = n / 1024;
  var i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
  return (v >= 100 ? String(Math.round(v)) : v.toFixed(1)) + ' ' + units[i];
}
function fmtWhen(s) { return s ? esc(String(s).slice(0, 16).replace('T', ' ')) : 'never'; }
async function loadStorage(reset) {
  if (!state || !state.authenticated) return;
  if (reset) { storageState.offset = 0; storageState.items = []; storageState.selected = {}; }
  var qs = '?project_id=' + encodeURIComponent(state.project_id)
    + '&q=' + encodeURIComponent($('storage-q').value || '')
    + '&status=' + encodeURIComponent($('storage-filter').value || 'all')
    + '&sort=' + encodeURIComponent($('storage-sort').value || 'date_desc')
    + '&limit=' + storageState.limit + '&offset=' + storageState.offset;
  try {
    var data = await api('/api/console/storage' + qs);
    storageState.total = data.total || 0;
    storageState.stats = data.stats || null;
    storageState.items = storageState.items.concat(data.items || []);
    storageState.offset = storageState.items.length;
    renderStorage();
  } catch (err) { notice($('app-notice'), err.message, 'error'); }
}
function renderStorage() {
  var stats = storageState.stats || { count: 0, total_bytes: 0, expired_count: 0, total_downloads: 0 };
  $('storage-stats').innerHTML =
    '<div class="storage-stat"><div class="v">' + esc(stats.count) + '</div><div class="k">files</div></div>' +
    '<div class="storage-stat"><div class="v">' + esc(fmtBytes(stats.total_bytes)) + '</div><div class="k">storage used</div></div>' +
    '<div class="storage-stat' + (stats.expired_count ? ' warn' : '') + '"><div class="v">' + esc(stats.expired_count) + '</div><div class="k">expired</div></div>' +
    '<div class="storage-stat"><div class="v">' + esc(stats.total_downloads) + '</div><div class="k">downloads</div></div>';
  $('storage-empty').classList.toggle('hidden', storageState.items.length > 0);
  $('storage-more').classList.toggle('hidden', storageState.items.length >= storageState.total);
  $('storage-list').innerHTML = storageState.items.map(function (f) {
    var badge = f.expired ? '<span class="badge expired">expired</span>'
      : (f.expiring_soon ? '<span class="badge expiring">expiring soon</span>' : '<span class="badge active">active</span>');
    var exp = f.expires_at ? (f.expired ? 'expired ' : 'expires ') + fmtWhen(f.expires_at) : 'never expires';
    var checked = storageState.selected[f.token] ? ' checked' : '';
    return '<div class="storage-row">' +
      '<input type="checkbox" class="storage-check" data-token="' + esc(f.token) + '"' + checked + ' aria-label="Select file">' +
      '<div class="meta"><div class="fname">' + esc(f.filename) + '</div>' +
      '<div class="sub">' + esc(fmtBytes(f.size_bytes)) + ' &middot; ' + esc(f.download_count || 0) + ' downloads &middot; created ' + fmtWhen(f.created_at) + '<br>' +
      badge + ' ' + exp + ' &middot; <span class="token">' + esc(f.token) + '</span>' + (f.sha256 ? ' &middot; sha ' + esc(String(f.sha256).slice(0, 12)) : '') + '</div></div>' +
      '<div class="acts">' +
      '<button class="secondary" data-action="download" data-id="' + esc(f.token) + '">Download</button>' +
      '<button class="secondary" data-action="extend" data-days="7d" data-id="' + esc(f.token) + '">+7d</button>' +
      '<button class="secondary" data-action="extend" data-days="30d" data-id="' + esc(f.token) + '">+30d</button>' +
      '<button class="secondary" data-action="extend" data-days="never" data-id="' + esc(f.token) + '">Never</button>' +
      '<button class="danger" data-action="delete" data-id="' + esc(f.token) + '">Delete</button>' +
      '</div></div>';
  }).join('');
  updateSelectionUi();
}
function updateSelectionUi() {
  var n = Object.keys(storageState.selected).length;
  $('storage-selected-count').textContent = n;
  $('storage-bulk-delete').disabled = n === 0;
}
async function storageAction(action, token, days) {
  notice($('app-notice'), '', '');
  try {
    if (action === 'download') {
      var data = await api('/api/console/storage/' + encodeURIComponent(token) + '/download-url', 'POST', { project_id: state.project_id });
      var a = document.createElement('a');
      a.href = data.download_url;
      a.download = data.filename || '';
      a.rel = 'noopener';
      document.body.appendChild(a);
      a.click();
      a.remove();
      await loadStorage(true);
    } else if (action === 'extend') {
      await api('/api/console/storage/' + encodeURIComponent(token) + '/extend', 'POST', { project_id: state.project_id, expires_in: days });
      await loadStorage(true);
      notice($('app-notice'), 'Expiry updated.', 'ok');
    } else if (action === 'delete') {
      if (!confirm('Delete this file permanently?')) return;
      await api('/api/console/storage/' + encodeURIComponent(token) + '?project_id=' + encodeURIComponent(state.project_id), 'DELETE');
      await loadStorage(true);
      notice($('app-notice'), 'File deleted.', 'ok');
    }
  } catch (err) { notice($('app-notice'), err.message, 'error'); }
}
async function refresh(projectId) {
  try { await load(projectId || (state && state.project_id) || ''); }
  catch (err) { notice($('app-notice'), err.message, 'error'); }
}
function wire() {
  $('login-form').addEventListener('submit', async function (event) {
    event.preventDefault();
    notice($('auth-notice'), '', '');
    try {
      await api('/api/console/login', 'POST', { email: $('login-email').value, password: $('login-password').value });
      await load();
    } catch (err) { notice($('auth-notice'), err.message, 'error'); }
  });
  $('signup-form').addEventListener('submit', async function (event) {
    event.preventDefault();
    notice($('auth-notice'), '', '');
    try {
      await api('/api/console/signup', 'POST', {
        email: $('signup-email').value,
        password: $('signup-password').value,
        confirm_password: $('signup-confirm').value
      });
      await load();
    } catch (err) { notice($('auth-notice'), err.message, 'error'); }
  });
  $('project').addEventListener('change', function () { refresh($('project').value); });
  $('refresh').addEventListener('click', function () { refresh(); });
  $('logout').addEventListener('click', async function () {
    try { await api('/api/console/logout', 'POST', {}); } catch (err) { /* ignore */ }
    await load();
  });
  $('connections').addEventListener('click', async function (event) {
    var button = event.target.closest('button[data-action]');
    if (!button) return;
    var id = button.getAttribute('data-id');
    var action = button.getAttribute('data-action');
    notice($('app-notice'), '', '');
    try {
      if (action === 'activate') {
        await api('/api/console/connections/' + encodeURIComponent(id) + '/activate', 'POST', { project_id: state.project_id });
        await load(state.project_id);
        notice($('app-notice'), 'Active Google connection updated.', 'ok');
      } else if (action === 'delete') {
        if (!confirm('Remove this Google connection?')) return;
        await api('/api/console/connections/' + encodeURIComponent(id) + '?project_id=' + encodeURIComponent(state.project_id), 'DELETE');
        await load(state.project_id);
        notice($('app-notice'), 'Connection removed.', 'ok');
      }
    } catch (err) { notice($('app-notice'), err.message, 'error'); }
  });
  $('storage-refresh').addEventListener('click', function () { loadStorage(true); });
  $('storage-more').addEventListener('click', function () { loadStorage(false); });
  $('storage-filter').addEventListener('change', function () { loadStorage(true); });
  $('storage-sort').addEventListener('change', function () { loadStorage(true); });
  var searchTimer = null;
  $('storage-q').addEventListener('input', function () {
    if (searchTimer) clearTimeout(searchTimer);
    searchTimer = setTimeout(function () { loadStorage(true); }, 300);
  });
  $('storage-list').addEventListener('change', function (event) {
    var box = event.target.closest('input.storage-check');
    if (!box) return;
    var tok = box.getAttribute('data-token');
    if (box.checked) storageState.selected[tok] = true; else delete storageState.selected[tok];
    updateSelectionUi();
  });
  $('storage-list').addEventListener('click', function (event) {
    var button = event.target.closest('button[data-action]');
    if (!button) return;
    storageAction(button.getAttribute('data-action'), button.getAttribute('data-id'), button.getAttribute('data-days'));
  });
  $('storage-bulk-delete').addEventListener('click', async function () {
    var tokens = Object.keys(storageState.selected);
    if (!tokens.length || !confirm('Delete ' + tokens.length + ' selected file(s) permanently?')) return;
    notice($('app-notice'), '', '');
    try {
      var data = await api('/api/console/storage/bulk-delete', 'POST', { project_id: state.project_id, tokens: tokens });
      await loadStorage(true);
      notice($('app-notice'), 'Deleted ' + data.deleted + ' file(s), freed ' + fmtBytes(data.freed_bytes) + '.', 'ok');
    } catch (err) { notice($('app-notice'), err.message, 'error'); }
  });
  $('storage-cleanup').addEventListener('click', async function () {
    var stats = storageState.stats || {};
    var n = stats.expired_count || 0;
    if (!n) { notice($('app-notice'), 'No expired files to clean up.', 'ok'); return; }
    if (!confirm('Delete all ' + n + ' expired file(s) permanently?')) return;
    notice($('app-notice'), '', '');
    try {
      var data = await api('/api/console/storage/cleanup', 'POST', { project_id: state.project_id });
      await loadStorage(true);
      notice($('app-notice'), 'Cleanup done: deleted ' + data.deleted + ' expired file(s), freed ' + fmtBytes(data.freed_bytes) + '.', 'ok');
    } catch (err) { notice($('app-notice'), err.message, 'error'); }
  });
}
(async function init() {
  wire();
  var oauth = queryParam('oauth');
  try {
    await load(queryParam('project'));
    if (oauth === 'ok') notice($('app-notice'), 'Google account connected.', 'ok');
    else if (oauth === 'cancelled') notice($('app-notice'), 'Google authorization was cancelled.', 'error');
    else if (oauth === 'config') notice($('app-notice'), 'Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET to Cloudflare Worker secrets before connecting.', 'error');
    else if (oauth === 'error') notice($('app-notice'), 'Google connection failed (' + (queryParam('reason') || 'error') + ').', 'error');
  } catch (err) {
    notice($('auth-notice'), err.message, 'error');
    $('auth').classList.remove('hidden');
  }
})();
`;
}
