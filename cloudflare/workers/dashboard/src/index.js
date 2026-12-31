/**
 * AgentMesh Dashboard Worker — Cloudflare Worker.
 *
 * Serves all human-facing dashboard HTML pages and session-based auth.
 * Fetches data directly from Supabase REST (shared with the Gateway Worker).
 * The website has no Render runtime dependency.
 *
 * Routes handled:
 *   /auth/verify — API token verification
 *   /login, /signup, /logout, /account, /account/password
 *   /, /dashboard, /keys, /mcp, /files, /agent-guide, /agent.md
 *   /connections, /projects, /integrations, /token-manager, /security, /developer, /colab
 *   /dashboard/keys/{id}/revoke, /dashboard/files/upload, /dashboard/files/{token}/delete
 *   /dashboard/connections/{id}/activate|toggle|delete
 *   /dashboard/oauth/config
 *   /dashboard/connections/github
 *   /projects, /projects/{id}/select|rename|delete
 *   /dashboard/integrations/{key}/toggle|config|controls|test
 *   /dashboard/google/token/refresh-token/start, /dashboard/google/token/access
 *   Plus project-prefixed variants: /{project_id}/*
 */

import {
  deriveKeys,
  encryptSession,
  decryptSession,
  getSession,
  setSessionCookie,
  clearSessionCookie,
  getCsrfToken,
  validateCsrf,
  flash,
  popFlashes,
  safeCompare,
  hashPassword,
  verifyPassword,
  setEncryptedSessionCookie,
  fernetEncrypt,
} from "./auth.js";
import { sbSelect, sbInsert, sbUpdate, sbDelete, sbGetById, sbCount } from "./supabase.js";
import { baseLayout, projectUrlPrefix, APP_NAME, CURRENT_YEAR, escapeHtml, timeago } from "./templates.js";
import { renderLogin } from "./views/login.js";
import { renderSignup } from "./views/signup.js";
import { renderDashboard } from "./views/dashboard.js";
import { renderKeys } from "./views/keys.js";
import { renderAccount } from "./views/account.js";
import { renderMcp } from "./views/mcp.js";
import { renderFiles, handleFileUpload, handleFileComplete, handleFileDelete } from "./views/files.js";
import { renderAgentGuide, renderAgentMd } from "./views/agent_guide.js";
import { renderConnections, handleConnectionAction } from "./views/connections.js";
import { renderProjects, handleProjectAction } from "./views/projects.js";
import { renderIntegrations, handleIntegrationAction } from "./views/integrations.js";
import { renderTokenManager, handleTokenManagerAction } from "./views/token_manager.js";
import { renderSecurity, renderDeveloper, renderColab } from "./views/security_dev_colab.js";
import { renderAiPage, handleAiAction, matchAiSection } from "./views/ai.js";
import { renderWorkspacePage } from "./views/workspace.js";
import { handleGoogleOAuthStart, handleGoogleOAuthCallback } from "./views/google_oauth.js";
import { renderPublicHome, renderPrivacyPolicy, renderTermsOfService } from "./views/public_pages.js";
import { getSharedGoogleClient } from "./google_config.js";
import { handleColabMcpCall, handleColabJobStatusHttp, runPendingColabJobs } from "./colab_mcp.js";
import { handleDriveMcpCall, handleDriveJobStatusHttp, runPendingDriveJobs } from "./drive_mcp.js";

const SESSION_COOKIE_NAME = "agentmesh_session";
const SESSION_TTL_SECONDS = 12 * 60 * 60;
const DEFAULT_PROJECT_ID = "default";

const RESERVED_ROOT_SEGMENTS = new Set([
  "api", "v1", "v1beta", "p", "ai", "AI", "ui", "auth", "dashboard",
  "keys", "mcp", "files", "account", "agent-guide", "connections",
  "projects", "integrations", "token-manager", "developer", "security",
  "colab", "sandboxes", "orchestration", "github", "universal-api",
  "packages", "login", "signup", "logout", "static", "console", "docs",
  "privacy", "terms",
]);

function getProjectId(path, session) {
  const segments = path.split("/").filter(Boolean);
  if (segments.length >= 2 && !RESERVED_ROOT_SEGMENTS.has(segments[0])) {
    return segments[0];
  }
  return (session && session.project_id) || DEFAULT_PROJECT_ID;
}

function getBaseUrl(request) {
  const forwardedHost = request.headers.get("x-forwarded-host");
  if (forwardedHost) {
    const proto = (request.headers.get("x-forwarded-proto") || "https").replace(/:$/, "");
    return `${proto}://${forwardedHost}`;
  }
  const url = new URL(request.url);
  return `${url.protocol}//${url.host}`;
}

// Per-request session registry: buildContext may generate a CSRF token or
// pop flashes on the decrypted session object; the outer fetch wrapper
// re-encrypts and re-sets the cookie so those mutations persist.
const sessionByRequest = new WeakMap();

async function buildContext(request, env, session, path, extra = {}) {
  const projectId = getProjectId(path, session);
  const projectPrefix = projectUrlPrefix(projectId);
  const baseUrl = getBaseUrl(request);
  if (session) sessionByRequest.set(request, session);
  const csrfToken = session ? getCsrfToken(session) : "";
  const flashes = session ? popFlashes(session) : [];
  let projectChoices = [];
  let currentProject = null;
  if (session && session.user_id && env.SUPABASE_URL && env.SUPABASE_SERVICE_ROLE_KEY) {
    try {
      const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agentmesh_projects", {
        select: "id,name,is_default",
        order: "is_default.desc,created_at.asc",
        limit: 50,
      });
      const list = Array.isArray(rows) ? rows : [];
      projectChoices = list.map((p) => ({ ...p, active: p.id === projectId }));
      currentProject = projectChoices.find((p) => p.active) || { id: projectId, name: projectId };
    } catch (_) {
      currentProject = { id: projectId, name: projectId };
    }
  }
  return {
    csrfToken,
    baseUrl,
    projectPrefix,
    projectId,
    currentProject,
    projectChoices,
    activePath: path,
    flashes,
    environment: env.ENVIRONMENT || "production",
    staticVersion: env.STATIC_VERSION || "0000000000",
    ...extra,
  };
}

async function requireAuth(request, env, path) {
  const session = await getSession(request, env.SECRET_KEY || "default-secret");
  if (!session || !session.user_id) {
    const loginUrl = new URL("/login", getBaseUrl(request));
    loginUrl.searchParams.set("next", path);
    return { redirect: Response.redirect(loginUrl.toString(), 303) };
  }
  return { session, projectId: getProjectId(path, session) };
}

async function parseForm(request) {
  const form = await request.formData();
  const data = {};
  for (const [key, value] of form.entries()) {
    if (Array.isArray(data[key])) data[key].push(value);
    else if (data[key] !== undefined) data[key] = [data[key], value];
    else data[key] = value;
  }
  return data;
}

async function redirectWithSession(url, session, env, status = 303) {
  const headers = new Headers({ Location: url });
  if (session) {
    await setEncryptedSessionCookie(headers, env.SECRET_KEY || "default-secret", session, SESSION_TTL_SECONDS);
  } else {
    clearSessionCookie(headers);
  }
  return new Response(null, { status, headers });
}

async function handleDashboard(request, env, _executionCtx) {
    const url = new URL(request.url);
    const path = url.pathname;
    const method = request.method;

    // ── Health check ──────────────────────────────────────────────
    if (path === "/healthz") {
      return new Response(JSON.stringify({ status: "ok", worker: "dashboard" }), {
        headers: { "content-type": "application/json" },
      });
    }

    // ── Static assets: fall through to Pages ──────────────────────
    if (path.startsWith("/static/") || path === "/favicon.ico" || path === "/robots.txt") {
      return new Response(null, { status: 404 });
    }

    // ── Session ───────────────────────────────────────────────────
    const session = await getSession(request, env.SECRET_KEY || "default-secret");

    // ── Public pages required for Google OAuth verification ───────
    if (method === "GET" && (path === "/privacy" || path === "/terms")) {
      const staticVersion = env.STATIC_VERSION || "0000000000";
      const html = path === "/privacy"
        ? renderPrivacyPolicy({ staticVersion })
        : renderTermsOfService({ staticVersion });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }
    if (path === "/" && method === "GET") {
      if (session && session.user_id) {
        return Response.redirect(`${getBaseUrl(request)}/dashboard`, 303);
      }
      return new Response(renderPublicHome({ staticVersion: env.STATIC_VERSION || "0000000000" }), {
        headers: { "content-type": "text/html; charset=utf-8" },
      });
    }

    // ── /auth/verify — machine-facing API token verification ──────
    if (path === "/auth/verify" || path === "/api/v1/auth/verify") {
      if (method !== "POST") {
        return new Response(JSON.stringify({ error: "Method not allowed" }), { status: 405, headers: { "content-type": "application/json" } });
      }
      const auth = request.headers.get("authorization") || request.headers.get("x-api-key") || "";
      const token = auth.replace(/^Bearer\s/i, "").trim();
      if (!token) {
        return new Response(JSON.stringify({ valid: false, error: { message: "Missing bearer token.", code: "missing_token" } }), { status: 401, headers: { "content-type": "application/json" } });
      }
      if (env.CONTROL_API_TOKEN && safeCompare(token, env.CONTROL_API_TOKEN)) {
        return new Response(JSON.stringify({ valid: true, kind: "static", scopes: ["*"], key_id: null }), { status: 200, headers: { "content-type": "application/json" } });
      }
      try {
        const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "api_keys", {
          select: "id,name,scopes,key_hash,revoked_at,expires_at,project_id",
          limit: 100,
        });
        const now = new Date().toISOString();
        const keyHash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(token));
        const hashHex = Array.from(new Uint8Array(keyHash)).map((b) => b.toString(16).padStart(2, "0")).join("");
        const match = (Array.isArray(rows) ? rows : []).find((k) => k.key_hash === hashHex && !k.revoked_at && (!k.expires_at || k.expires_at > now));
        if (match) {
          return new Response(JSON.stringify({ valid: true, kind: "api_key", scopes: [match.scopes || "*"], key_id: match.id, key_name: match.name, profile_id: null }), { status: 200, headers: { "content-type": "application/json" } });
        }
        // Profile-scoped bearer tokens (ai_profile_tokens, sha256 key_hash,
        // deleted to revoke; no expiry column).
        const ptRows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "ai_profile_tokens", {
          select: "id,profile_id,key_hash,name",
          limit: 200,
        }).catch(() => []);
        const ptMatch = (Array.isArray(ptRows) ? ptRows : []).find((k) => k.key_hash === hashHex);
        if (ptMatch) {
          return new Response(JSON.stringify({ valid: true, kind: "profile_token", scopes: ["ai_gateway"], key_id: ptMatch.id, key_name: ptMatch.name || null, profile_id: ptMatch.profile_id }), { status: 200, headers: { "content-type": "application/json" } });
        }
      } catch (_) {}
      return new Response(JSON.stringify({ valid: false, error: { message: "Invalid or missing API token.", code: "invalid_token" } }), { status: 401, headers: { "content-type": "application/json" } });
    }

    // ── Public Colab MCP bridge (called by Cloudflare Pages /Collab/MCP) ──
    // No AgentMesh authorization token is required. The project's connected
    // Google account (Supabase provider_connections) authorizes Colab calls.
    if (path === "/internal/colab/mcp" && method === "POST") {
      return await handleColabMcpCall(request, env);
    }
    // ── Public Google Drive MCP bridge (called by Cloudflare Pages /Drive/MCP) ──
    // No AgentMesh authorization token is required. The project's connected
    // Google account (Supabase provider_connections) authorizes Drive calls.
    if (path === "/internal/drive/mcp" && method === "POST") {
      return await handleDriveMcpCall(request, env);
    }
    // Plain HTTP status polling for background Drive jobs (public, read-only).
    const driveJobStatusMatch = path.match(/^\/internal\/drive\/jobs\/([^/]+)$/);
    if (driveJobStatusMatch && method === "GET") {
      return await handleDriveJobStatusHttp(request, env, decodeURIComponent(driveJobStatusMatch[1]));
    }
    // Plain HTTP status polling for background Colab jobs (public, read-only).
    const colabJobStatusMatch = path.match(/^\/internal\/colab\/jobs\/([^/]+)$/);
    if (colabJobStatusMatch && method === "GET") {
      return await handleColabJobStatusHttp(request, env, decodeURIComponent(colabJobStatusMatch[1]));
    }

    // ── Public AI instance MCP info endpoint (/AI/:slug/MCP) ──────
    const aiMcpMatch = path.match(/^\/(?:[^/]+\/)?AI\/([^/]+)\/MCP\/?$/i);
    if (aiMcpMatch) {
      const slug = decodeURIComponent(aiMcpMatch[1]);
      if (method === "GET") {
        return new Response(JSON.stringify({
          status: "ok",
          name: `AgentMesh AI MCP (${slug})`,
          transport: "streamable-http-stateless",
          endpoint: path,
          runtime: "cloudflare-workers",
        }), { status: 200, headers: { "content-type": "application/json" } });
      }
      if (method === "POST") {
        let body = {};
        try { body = await request.json(); } catch (_) {}
        const id = body.id ?? null;
        if (body.method === "initialize") {
          return new Response(JSON.stringify({
            jsonrpc: "2.0",
            id,
            result: { protocolVersion: "2024-11-05", capabilities: { tools: {} }, serverInfo: { name: `AgentMesh AI (${slug})`, version: "1.0.0" } },
          }), { status: 200, headers: { "content-type": "application/json" } });
        }
        if (body.method === "ping") {
          return new Response(JSON.stringify({ jsonrpc: "2.0", id, result: {} }), { status: 200, headers: { "content-type": "application/json" } });
        }
        if (body.method === "tools/list") {
          return new Response(JSON.stringify({ jsonrpc: "2.0", id, result: { tools: [] } }), { status: 200, headers: { "content-type": "application/json" } });
        }
        return new Response(JSON.stringify({ jsonrpc: "2.0", id, error: { code: -32601, message: `Method not found: ${body.method || ""}` } }), { status: 200, headers: { "content-type": "application/json" } });
      }
    }

    // ── Public agent manifest (before auth, like Python public_router) ──
    // /agent.md is a capability manifest: optional ?token= embeds a key.
    // A supplied token must validate; no token serves the un-tokenized
    // template. Dashboard session is NOT required (agents have none).
    if (path.endsWith("/agent.md") && method === "GET") {
      const token = url.searchParams.get("token") || "";
      if (token) {
        let valid = !!(env.CONTROL_API_TOKEN && safeCompare(token, env.CONTROL_API_TOKEN));
        if (!valid) {
          try {
            const hashBuf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(token));
            const hashHex = Array.from(new Uint8Array(hashBuf)).map((b) => b.toString(16).padStart(2, "0")).join("");
            const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "api_keys", {
              select: "id,key_hash,revoked_at,expires_at", limit: 200,
            });
            const nowIso = new Date().toISOString();
            valid = (Array.isArray(rows) ? rows : []).some((k) => k.key_hash === hashHex && !k.revoked_at && (!k.expires_at || k.expires_at > nowIso));
            if (!valid) {
              const ptRows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "ai_profile_tokens", {
                select: "key_hash", limit: 200,
              }).catch(() => []);
              valid = (Array.isArray(ptRows) ? ptRows : []).some((k) => k.key_hash === hashHex);
            }
          } catch (_) {}
        }
        if (!valid) {
          return new Response(JSON.stringify({ error: { message: "Invalid or expired token.", code: "invalid_token" } }), {
            status: 401, headers: { "content-type": "application/json", "cache-control": "no-store" },
          });
        }
      }
      const ctxPre = await buildContext(request, env, session, path);
      return renderAgentMd({ baseUrl: ctxPre.baseUrl, projectPrefix: ctxPre.projectPrefix, token: token || null });
    }

    // ── Public auth pages ─────────────────────────────────────────
    // Anonymous sessions are seeded on GET so the CSRF token in the form
    // round-trips through the encrypted cookie on POST (outer wrapper
    // persists the mutated session).
    const ensureAnonSession = () => {
      const s = session || {};
      getCsrfToken(s);
      return s;
    };
    if ((path === "/login" || path.endsWith("/login")) && !path.includes("/dashboard/")) {
      if (method === "GET") {
        const next = url.searchParams.get("next") || "/dashboard";
        const anon = ensureAnonSession();
        return new Response(renderLogin({ ...(await buildContext(request, env, anon, path)), next }), {
          headers: { "content-type": "text/html; charset=utf-8" },
        });
      }
      if (method === "POST") {
        const form = await parseForm(request);
        if (!validateCsrf(session, form.csrf_token)) {
          return new Response("Invalid CSRF token", { status: 403 });
        }
        const email = String(form.email || "").trim().toLowerCase();
        const password = String(form.password || "");
        const nextPath = String(form.next || "/dashboard");
        const safeNext = nextPath.startsWith("/") && !nextPath.startsWith("//") && nextPath !== "/" ? nextPath : "/dashboard";
        let user = null;
        let dbErr = "";
        try {
          const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agentmesh_users", {
            select: "id,email,password_hash",
            filters: { email: `eq.${email}` },
            limit: 1,
          });
          user = Array.isArray(rows) && rows.length > 0 ? rows[0] : null;
        } catch (err) {
          dbErr = String(err?.message || err);
        }
        const ok = !!user && (await verifyPassword(password, user.password_hash));
        if (!ok) {
          const s = { ...(session || {}) };
          const reason = dbErr
            ? `Database error during login: ${dbErr.slice(0, 80)}`
            : "Invalid email or password.";
          flash(s, reason, "error");
          return redirectWithSession(`/login?next=${encodeURIComponent(safeNext)}`, s, env);
        }
        // Upgrade legacy >100k PBKDF2 hashes (Python default: 240,000) to
        // 100,000 iterations so future logins stay inside WebCrypto's limit.
        const [alg, iterStr] = String(user.password_hash || "").split("$");
        if (alg === "pbkdf2_sha256" && parseInt(iterStr || "0", 10) > 100000) {
          try {
            const upgraded = await hashPassword(password);
            await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agentmesh_users", user.id, {
              password_hash: upgraded,
              last_login_at: new Date().toISOString(),
            });
          } catch (_) {}
        } else {
          sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agentmesh_users", user.id, {
            last_login_at: new Date().toISOString(),
          }).catch(() => {});
        }
        const newSession = { ...(session || {}), user_id: user.id, email: user.email, project_id: (session && session.project_id) || DEFAULT_PROJECT_ID };
        delete newSession.csrf; // rotate CSRF on privilege change (Python parity)
        return redirectWithSession(safeNext, newSession, env);
      }
    }

    if ((path === "/signup" || path.endsWith("/signup")) && !path.includes("/dashboard/")) {
      if (method === "GET") {
        const anon = ensureAnonSession();
        return new Response(renderSignup({ ...(await buildContext(request, env, anon, path)) }), {
          headers: { "content-type": "text/html; charset=utf-8" },
        });
      }
      if (method === "POST") {
        const form = await parseForm(request);
        if (!validateCsrf(session, form.csrf_token)) {
          return new Response("Invalid CSRF token", { status: 403 });
        }
        const email = String(form.email || "").trim().toLowerCase();
        const password = String(form.password || "");
        const confirm = String(form.confirm_password || "");
        const fail = async (msg) => {
          const s = { ...(session || {}) };
          flash(s, msg, "error");
          return redirectWithSession("/signup", s, env);
        };
        if (password !== confirm) return fail("Passwords do not match.");
        if (password.length < 8) return fail("Password must be at least 8 characters.");
        if (!email.includes("@") || email.length > 255) return fail("Enter a valid email address.");
        let created = null;
        try {
          const existing = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agentmesh_users", { select: "id", limit: 1 });
          if (Array.isArray(existing) && existing.length > 0) {
            const s = { ...(session || {}) };
            flash(s, "The owner account already exists. Sign in instead.", "info");
            return redirectWithSession("/login", s, env);
          }
          created = await sbInsert(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agentmesh_users", {
            email,
            password_hash: await hashPassword(password),
            is_owner: true,
            created_at: new Date().toISOString(),
          });
        } catch (err) {
          return fail(`Sign-up failed: ${escapeHtml(err?.message || "unknown error")}`);
        }
        const newSession = { ...(session || {}), user_id: created.id, email, project_id: DEFAULT_PROJECT_ID };
        delete newSession.csrf;
        return redirectWithSession("/connections", newSession, env);
      }
    }

    if ((path === "/logout" || path.endsWith("/logout")) && !path.includes("/dashboard/")) {
      if (method === "POST") {
        const form = await parseForm(request);
        if (!validateCsrf(session, form.csrf_token)) {
          return new Response("Invalid CSRF token", { status: 403 });
        }
        return redirectWithSession("/login", null, env);
      }
      return new Response("Method not allowed", { status: 405 });
    }

    // ── Require auth for all dashboard pages ──────────────────────
    const authResult = await requireAuth(request, env, path);
    if (authResult.redirect) return authResult.redirect;
    const { session: authSession, projectId } = authResult;
    const ctx = await buildContext(request, env, authSession, path);

    // ── Dashboard index ───────────────────────────────────────────
    if (path.endsWith("/dashboard") && method === "GET") {
      const html = await renderDashboard({
        ...ctx,
        supabaseUrl: env.SUPABASE_URL,
        serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
        projectId,
      });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }

    // ── Dashboard partials (tasks / system-status) ────────────────
    if (path.endsWith("/dashboard/partials/system-status") && method === "GET") {
      const pf = { project_id: `eq.${projectId}` };
      const [keys, conns, creds, supRows] = await Promise.all([
        sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "api_keys", { select: "id,revoked_at,expires_at", filters: pf, limit: 200 }).catch(() => []),
        sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", { select: "id,is_enabled,expires_at", filters: pf, limit: 100 }).catch(() => []),
        sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "ai_provider_credentials", { select: "id,enabled,status,cooldown_until", filters: pf, limit: 500 }).catch(() => []),
        sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "ai_supervisor_requests", { select: "request_id,provider_status,created_at", filters: pf, order: "created_at.desc", limit: 10 }).catch(() => []),
      ]);
      const now = new Date().toISOString();
      const activeKeys = (Array.isArray(keys) ? keys : []).filter((k) => !k.revoked_at && (!k.expires_at || k.expires_at > now)).length;
      const activeConns = (Array.isArray(conns) ? conns : []).filter((c) => c.is_enabled && (!c.expires_at || c.expires_at > now)).length;
      const healthyCreds = (Array.isArray(creds) ? creds : []).filter((c) => c.enabled && (!c.cooldown_until || c.cooldown_until <= now)).length;
      const recentSup = Array.isArray(supRows) ? supRows.length : 0;
      return new Response(`<div class="health-grid">
        <div class="health-row"><span class="status-dot status-active"></span><div><strong>Cloudflare Edge</strong><small>Workers + Supabase + SQLite Durable Objects</small></div></div>
        <div class="health-row"><span class="status-dot ${activeKeys ? "status-active" : "status-warn"}"></span><div><strong>Access keys</strong><small>${activeKeys} active</small></div></div>
        <div class="health-row"><span class="status-dot ${activeConns ? "status-active" : "status-warn"}"></span><div><strong>Connections</strong><small>${activeConns} active</small></div></div>
        <div class="health-row"><span class="status-dot ${healthyCreds ? "status-active" : "status-warn"}"></span><div><strong>AI credentials</strong><small>${healthyCreds} healthy · ${recentSup} recent supervised calls</small></div></div>
      </div>`, {
        headers: { "content-type": "text/html; charset=utf-8" },
      });
    }
    if (path.endsWith("/dashboard/partials/tasks") && method === "GET") {
      const tasks = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "task_runs", {
        select: "id,tool,status,created_at,error_message",
        filters: { project_id: `eq.${projectId}` },
        order: "created_at.desc",
        limit: 15,
      }).catch(() => []);
      const list = Array.isArray(tasks) ? tasks : [];
      if (!list.length) {
        return new Response(`<p class="hint">No task runs recorded for this project yet.</p>`, {
          headers: { "content-type": "text/html; charset=utf-8" },
        });
      }
      const rows = list.map((t) => {
        const st = String(t.status || "unknown").toLowerCase();
        const dot = st === "completed" || st === "succeeded" ? "status-active" : st === "running" || st === "queued" ? "status-sleeping" : "status-error";
        return `<article class="list-item"><div class="list-main"><span class="status-dot ${dot}"></span><div><strong>${escapeHtml(t.tool || "Task")}</strong><div class="list-meta"><span>${escapeHtml(st)}</span><span>${escapeHtml(timeago(t.created_at))}</span></div>${t.error_message ? `<p class="hint text-danger">${escapeHtml(String(t.error_message).slice(0, 140))}</p>` : ""}</div></div></article>`;
      }).join("");
      return new Response(`<div class="list">${rows}</div>`, {
        headers: { "content-type": "text/html; charset=utf-8" },
      });
    }

    // ── Keys page ─────────────────────────────────────────────────
    if (path.endsWith("/keys") && !path.includes("/dashboard/keys/")) {
      if (method === "GET") {
        const html = await renderKeys({
          ...ctx,
          supabaseUrl: env.SUPABASE_URL,
          serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
          projectId,
        });
        return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
      }
      if (method === "POST") {
        const form = await parseForm(request);
        if (!validateCsrf(authSession, form.csrf_token)) {
          return new Response("Invalid CSRF token", { status: 403 });
        }
        const name = String(form.name || "").trim();
        const expiresIn = String(form.expires_in || "7d");
        const rawScopes = form.scopes || ["*"];
        const scopesStr = (Array.isArray(rawScopes) ? rawScopes : [rawScopes]).filter(Boolean).join(",") || "*";
        let expiresAt = null;
        if (expiresIn && expiresIn !== "never") {
          const m = expiresIn.match(/^(\d+)([smhd])$/) || expiresIn.match(/^(\d+)$/);
          if (m) {
            const mult = { s: 1000, m: 60000, h: 3600000, d: 86400000 }[m[2] || "d"];
            expiresAt = new Date(Date.now() + parseInt(m[1], 10) * mult).toISOString();
          }
        }
        try {
          const randBytes = crypto.getRandomValues(new Uint8Array(24));
          const raw = `sc_${Array.from(randBytes, (b) => b.toString(16).padStart(2, "0")).join("")}`;
          const hashBuf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(raw));
          const keyHash = Array.from(new Uint8Array(hashBuf), (b) => b.toString(16).padStart(2, "0")).join("");
          const keyEncrypted = await fernetEncrypt(raw, env.SECRET_KEY || "default-secret");
          const record = await sbInsert(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "api_keys", {
            id: crypto.randomUUID(),
            name: name || "API key",
            prefix: raw.slice(0, 10),
            key_hash: keyHash,
            key_encrypted: keyEncrypted,
            scopes: scopesStr,
            project_id: projectId,
            expires_at: expiresAt,
            created_at: new Date().toISOString(),
          });
          const html = await renderKeys({
            ...ctx,
            supabaseUrl: env.SUPABASE_URL,
            serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
            projectId,
            newKey: { record, raw },
          });
          return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
        } catch (err) {
          flash(authSession, `Failed to create key: ${escapeHtml(err.message)}`, "error");
          return redirectWithSession(`${ctx.projectPrefix}/keys`, authSession, env);
        }
      }
    }

    // ── Revoke key ────────────────────────────────────────────────
    const revokeMatch = path.match(/\/keys\/([^/]+)\/revoke$/);
    if (revokeMatch && method === "POST") {
      const form = await parseForm(request);
      if (!validateCsrf(authSession, form.csrf_token)) {
        return new Response("Invalid CSRF token", { status: 403 });
      }
      const keyId = revokeMatch[1];
      try {
        await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "api_keys", keyId, { revoked_at: new Date().toISOString() });
        flash(authSession, "Key revoked.", "success");
      } catch (_) {
        flash(authSession, "Failed to revoke key.", "error");
      }
      return redirectWithSession(`${ctx.projectPrefix}/keys`, authSession, env);
    }

    // ── Account page ──────────────────────────────────────────────
    if (path.endsWith("/account/password") && method === "POST") {
      const form = await parseForm(request);
      if (!validateCsrf(authSession, form.csrf_token)) {
        return new Response("Invalid CSRF token", { status: 403 });
      }
      const newPassword = String(form.new_password || "");
      const confirmPassword = String(form.confirm_password || "");
      if (newPassword !== confirmPassword) {
        flash(authSession, "Passwords do not match.", "error");
      } else if (newPassword.length < 8) {
        flash(authSession, "Password must be at least 8 characters.", "error");
      } else {
        try {
          await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agentmesh_users", authSession.user_id, {
            password_hash: await hashPassword(newPassword),
          });
          flash(authSession, "Password updated.", "success");
        } catch (_) {
          flash(authSession, "Failed to update password.", "error");
        }
      }
      return redirectWithSession(`${ctx.projectPrefix}/account`, authSession, env);
    }

    if (path.endsWith("/account") && method === "GET") {
      let user = null;
      try {
        const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agentmesh_users", {
          select: "id,email",
          filters: { id: `eq.${authSession.user_id}` },
          limit: 1,
        });
        user = Array.isArray(rows) && rows.length > 0 ? rows[0] : null;
      } catch (_) {}
      const html = renderAccount({ ...ctx, user });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }

    // ── MCP page ──────────────────────────────────────────────────
    if (path.endsWith("/mcp") && method === "GET") {
      const html = await renderMcp({
        ...ctx,
        supabaseUrl: env.SUPABASE_URL,
        serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
        projectId,
      });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }

    // ── Files page ────────────────────────────────────────────────
    if (path.endsWith("/files") && method === "GET") {
      const html = await renderFiles({
        ...ctx,
        supabaseUrl: env.SUPABASE_URL,
        serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
        projectId,
      });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }

    // ── File upload (direct-to-storage metadata finalize) ─────────
    if (path.endsWith("/dashboard/files/complete") && method === "POST") {
      return handleFileComplete(request, env, authSession, projectId, ctx);
    }

    // ── File upload (legacy form POST fallback) ───────────────────
    if (path.endsWith("/dashboard/files/upload") && method === "POST") {
      return handleFileUpload(request, env, authSession, projectId, ctx);
    }

    // ── File delete ───────────────────────────────────────────────
    const fileDeleteMatch = path.match(/\/dashboard\/files\/([^/]+)\/delete$/);
    if (fileDeleteMatch && method === "POST") {
      return handleFileDelete(request, env, authSession, projectId, ctx, fileDeleteMatch[1]);
    }

    // ── Agent guide ───────────────────────────────────────────────
    if (path.endsWith("/agent-guide") && method === "GET") {
      const html = await renderAgentGuide({
        ...ctx,
        supabaseUrl: env.SUPABASE_URL,
        serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
        projectId,
      });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }

    // ── Connections page ──────────────────────────────────────────
    if (path.endsWith("/connections") && method === "GET") {
      const sharedOAuth = getSharedGoogleClient(env);
      const html = await renderConnections({
        ...ctx,
        supabaseUrl: env.SUPABASE_URL,
        serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
        projectId,
        secretKey: env.SECRET_KEY || "default-secret",
        sharedOAuthConfigured: Boolean(sharedOAuth),
        sharedOAuthClientId: sharedOAuth?.clientId || "",
      });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }

    // ── Connection actions ────────────────────────────────────────
    const connActionMatch = path.match(/\/dashboard\/connections\/([^/]+)\/(activate|toggle|delete)$/);
    if (connActionMatch && method === "POST") {
      return handleConnectionAction(request, env, authSession, projectId, ctx, connActionMatch[2], connActionMatch[1]);
    }

    // ── GitHub connection ─────────────────────────────────────────
    if (path.endsWith("/dashboard/connections/github") && method === "POST") {
      const form = await parseForm(request);
      if (!validateCsrf(authSession, form.csrf_token)) {
        return new Response("Invalid CSRF token", { status: 403 });
      }
      const token = String(form.token || "").trim();
      const label = String(form.label || "").trim();
      if (!token) {
        flash(authSession, "GitHub token is required.", "error");
        return redirectWithSession(`${ctx.projectPrefix}/connections#github-config`, authSession, env);
      }
      try {
        const ghResp = await fetch("https://api.github.com/user", {
          headers: {
            authorization: `Bearer ${token}`,
            "user-agent": "AgentMesh-Cloudflare",
            accept: "application/vnd.github+json",
          },
        });
        if (!ghResp.ok) {
          flash(authSession, `GitHub rejected that token (HTTP ${ghResp.status}). Check the token and try again.`, "error");
          return redirectWithSession(`${ctx.projectPrefix}/connections#github-config`, authSession, env);
        }
        const ghUser = await ghResp.json().catch(() => ({}));
        const account = String(ghUser.login || "").trim();
        const encrypted = await fernetEncrypt(
          JSON.stringify({ token, login: account, name: ghUser.name || "", verified_at: new Date().toISOString() }),
          env.SECRET_KEY || "default-secret"
        );
        const now = new Date().toISOString();
        const existing = account
          ? await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", {
              select: "id",
              filters: { project_id: `eq.${projectId}`, provider: "eq.github", account: `eq.${account}` },
              limit: 1,
            }).catch(() => [])
          : [];
        if (Array.isArray(existing) && existing[0]) {
          await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", existing[0].id, {
            label: label || account || "GitHub account",
            credential_encrypted: encrypted,
            is_enabled: true,
            is_active: true,
            status: "connected",
            updated_at: now,
          });
        } else {
          await sbInsert(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", {
            id: crypto.randomUUID(),
            project_id: projectId,
            provider: "github",
            label: label || account || "GitHub account",
            account,
            credential_encrypted: encrypted,
            is_enabled: true,
            is_active: true,
            status: "connected",
            created_at: now,
            updated_at: now,
          });
        }
        flash(authSession, account ? `Connected GitHub account ${account}.` : "GitHub account connected.", "success");
      } catch (err) {
        flash(authSession, `Failed to connect GitHub account: ${String(err?.message || err)}`, "error");
      }
      return redirectWithSession(`${ctx.projectPrefix}/connections#github-config`, authSession, env);
    }

    // ── OAuth config (deprecated: managed in Worker secrets) ──────
    if (path.endsWith("/dashboard/oauth/config") && method === "POST") {
      const form = await parseForm(request);
      if (!validateCsrf(authSession, form.csrf_token)) {
        return new Response("Invalid CSRF token", { status: 403 });
      }
      flash(
        authSession,
        "Google OAuth is managed in Cloudflare Worker secrets (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET). No project-level client settings are needed.",
        "info"
      );
      return redirectWithSession(`${ctx.projectPrefix}/connections#google-config`, authSession, env);
    }

    // ── Projects page ─────────────────────────────────────────────
    if (path.endsWith("/projects") && method === "GET") {
      let currentProject = null;
      try {
        const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agentmesh_projects", { select: "*", filters: { id: `eq.${projectId}` }, limit: 1 });
        currentProject = Array.isArray(rows) && rows.length > 0 ? rows[0] : null;
      } catch (_) {}
      const html = await renderProjects({
        ...ctx,
        supabaseUrl: env.SUPABASE_URL,
        serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
        projectId,
        currentProject,
      });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }

    // ── Project actions ───────────────────────────────────────────
    const projectActionMatch = path.match(/\/projects\/([^/]+)\/(select|rename|delete)$/);
    if (projectActionMatch && method === "POST") {
      return handleProjectAction(request, env, authSession, projectId, ctx, projectActionMatch[2], projectActionMatch[1]);
    }

    // ── Create project ────────────────────────────────────────────
    if (path.endsWith("/projects") && method === "POST" && !projectActionMatch) {
      return handleProjectAction(request, env, authSession, projectId, ctx, "create", null);
    }

    // ── Integrations page ─────────────────────────────────────────
    if (path.endsWith("/integrations") && method === "GET") {
      const html = await renderIntegrations({
        ...ctx,
        supabaseUrl: env.SUPABASE_URL,
        serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
        projectId,
        secretKey: env.SECRET_KEY || "",
      });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }

    // ── Integration actions ───────────────────────────────────────
    const integrationActionMatch = path.match(/\/dashboard\/integrations\/([^/]+)\/(toggle|config|controls|test)$/);
    if (integrationActionMatch && method === "POST") {
      return handleIntegrationAction(request, env, authSession, projectId, ctx, integrationActionMatch[2], integrationActionMatch[1]);
    }

    // ── Token manager ─────────────────────────────────────────────
    if (path.endsWith("/token-manager") && method === "GET") {
      const sharedOAuth = getSharedGoogleClient(env);
      const html = await renderTokenManager({
        ...ctx,
        supabaseUrl: env.SUPABASE_URL,
        serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
        projectId,
        secretKey: env.SECRET_KEY || "default-secret",
        sharedOAuthConfigured: Boolean(sharedOAuth),
        sharedOAuthClientId: sharedOAuth?.clientId || "",
      });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store" } });
    }

    // ── Token manager actions ─────────────────────────────────────
    if (path.endsWith("/dashboard/google/token/refresh-token/start") && method === "POST") {
      return handleTokenManagerAction(request, env, authSession, projectId, ctx, "refresh-token");
    }
    if (path.endsWith("/dashboard/google/token/access") && method === "POST") {
      return handleTokenManagerAction(request, env, authSession, projectId, ctx, "access-token");
    }

    // ── Security page ─────────────────────────────────────────────
    if (path.endsWith("/security") && method === "GET") {
      let currentProject = null;
      try {
        const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agentmesh_projects", { select: "*", filters: { id: `eq.${projectId}` }, limit: 1 });
        currentProject = Array.isArray(rows) && rows.length > 0 ? rows[0] : null;
      } catch (_) {}
      const html = await renderSecurity({
        ...ctx,
        supabaseUrl: env.SUPABASE_URL,
        serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
        projectId,
        currentProject,
      });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }

    // ── Developer page ────────────────────────────────────────────
    if (path.endsWith("/developer") && method === "GET") {
      let integrations = [];
      try {
        const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "integrations", {
          select: "id,key,name,description,enabled,status,permissions_json",
          filters: { project_id: `eq.${projectId}` },
          order: "key.asc",
          limit: 100,
        });
        integrations = (Array.isArray(rows) ? rows : []).map((row) => {
          let tools = [];
          try {
            const perms = row.permissions_json ? JSON.parse(row.permissions_json) : {};
            if (Array.isArray(perms.tools)) tools = perms.tools;
          } catch (_) {}
          return { ...row, tools };
        });
      } catch (_) {}
      const html = renderDeveloper({
        ...ctx,
        baseUrl: ctx.baseUrl,
        projectPrefix: ctx.projectPrefix,
        integrations,
      });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }

    // ── Colab page ────────────────────────────────────────────────
    if (path.endsWith("/colab") && method === "GET") {
      let integration = null;
      let tools = [];
      try {
        const [intRows, permRows, connRows] = await Promise.all([
          sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "integrations", {
            select: "id,key,name,description,enabled,status,config_encrypted,last_error,permissions_json",
            filters: { project_id: `eq.${projectId}`, key: `in.(colab_gpu,colab_mcp,colab)` },
            limit: 1,
          }).catch(() => []),
          sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "tool_permissions", {
            select: "tool_name,enabled",
            filters: { project_id: `eq.${projectId}`, integration_key: `in.(colab_gpu,colab_mcp,colab)` },
            limit: 100,
          }).catch(() => []),
          sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", {
            select: "id,is_enabled,status",
            filters: { project_id: `eq.${projectId}`, provider: `in.(google,colab)`, is_enabled: "eq.true" },
            limit: 1,
          }).catch(() => []),
        ]);
        const row = Array.isArray(intRows) && intRows[0] ? intRows[0] : null;
        const hasGoogleConn = Array.isArray(connRows) && connRows.length > 0;
        const permList = Array.isArray(permRows) ? permRows : [];
        const defaultColabTools = [
          { name: "colab_list_runtimes", description: "List available Colab runtimes", enabled: true },
          { name: "colab_list_sessions", description: "List active Colab sessions", enabled: true },
          { name: "colab_check_gpu", description: "Check GPU availability", enabled: true },
          { name: "colab_get_subscription", description: "Check Colab subscription status", enabled: true },
          { name: "colab_execute_code", description: "Execute Python code in Colab", enabled: true },
        ];
        if (permList.length) {
          tools = permList.map((p) => ({ name: p.tool_name, enabled: p.enabled !== false }));
        } else {
          tools = defaultColabTools;
        }
        integration = {
          enabled: row ? Boolean(row.enabled) : true,
          configured: Boolean(row?.config_encrypted || hasGoogleConn),
          description: row?.description || "Run Python and GPU workloads on Google Colab via MCP.",
          last_error: row?.last_error || null,
          tools,
        };
      } catch (_) {}
      const html = renderColab({
        ...ctx,
        baseUrl: ctx.baseUrl,
        projectPrefix: ctx.projectPrefix,
        integration,
        tools,
      });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }

    // ── Colab token aliases ───────────────────────────────────────
    if ((path.endsWith("/colab/token") || path.endsWith("/dashboard/colab/token")) && method === "GET") {
      return redirectWithSession(`${ctx.projectPrefix}/token-manager`, authSession, env);
    }

    // ── Google OAuth (native Supabase-backed) ─────────────────────
    if ((path === "/auth/google/start" || /^\/[^/]+\/auth\/google\/start$/.test(path)) && method === "GET") {
      return handleGoogleOAuthStart(request, env, authSession, projectId, ctx);
    }
    if ((path === "/auth/google/callback" || /^\/[^/]+\/auth\/google\/callback$/.test(path)) && method === "GET") {
      return handleGoogleOAuthCallback(request, env, authSession, projectId, ctx);
    }

    // ── Retired workspace redirects (/sandboxes, /orchestration) ──
    if (path.endsWith("/sandboxes") && method === "GET") {
      flash(authSession, "Sandbox profiles were retired. Agents now run on Google Colab.", "info");
      return redirectWithSession(`${ctx.projectPrefix}/colab`, authSession, env);
    }
    if (path.endsWith("/orchestration") && method === "GET") {
      flash(authSession, "Sandbox orchestration was retired. Run work in Colab sessions instead.", "info");
      return redirectWithSession(`${ctx.projectPrefix}/colab`, authSession, env);
    }

    // ── Workspace pages (/github, /universal-api, /packages) ──────
    if (path.endsWith("/github") && method === "GET") {
      const html = await renderWorkspacePage({ env, ctx, projectId, page: "github" });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }
    if (path.endsWith("/universal-api") && method === "GET") {
      const html = await renderWorkspacePage({ env, ctx, projectId, page: "universal-api" });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }
    if (path.endsWith("/packages") && method === "GET") {
      const html = await renderWorkspacePage({ env, ctx, projectId, page: "packages" });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }

    // ── Docs alias ────────────────────────────────────────────────
    if (path === "/docs" && method === "GET") {
      return redirectWithSession(`${ctx.projectPrefix}/developer`, authSession, env);
    }

    // ── AI Control Center (/ai, /ai/*) ────────────────────────────
    if (path === "/ai" || path.startsWith("/ai/") || /^\/[^/]+\/ai(?:\/|$)/.test(path)) {
      if (method === "POST") {
        return handleAiAction(request, env, authSession, projectId, ctx, path);
      }
      if (method === "GET") {
        const match = matchAiSection(path) || { section: "overview" };
        const html = await renderAiPage({ env, ctx, projectId, section: match.section, subId: match.subId || null });
        return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
      }
    }

    // ── /ui/colab/call — forward authenticated UI tool calls to /Collab/MCP ──
    if ((path === "/ui/colab/call" || /^\/[^/]+\/ui\/colab\/call$/.test(path)) && method === "POST") {
      const contentType = (request.headers.get("content-type") || "").toLowerCase();
      let csrfSupplied = request.headers.get("x-csrf-token") || "";
      let toolName = "";
      let args = {};
      if (contentType.includes("application/json")) {
        const body = await request.json().catch(() => ({}));
        toolName = String(body.tool || "").trim();
        args = body.arguments && typeof body.arguments === "object" ? body.arguments : {};
        if (!csrfSupplied && body.csrf_token) csrfSupplied = String(body.csrf_token);
      } else {
        const form = await parseForm(request);
        csrfSupplied = String(form.csrf_token || csrfSupplied);
        toolName = String(form.tool || "").trim();
        const rawArgs = String(form["raw-json:arguments"] || form.arguments || "{}").trim();
        if (rawArgs) {
          try { args = JSON.parse(rawArgs); } catch {
            return new Response(JSON.stringify({ ok: false, message: "Arguments must be valid JSON." }), {
              status: 400, headers: { "content-type": "application/json" },
            });
          }
        }
      }
      if (!validateCsrf(authSession, csrfSupplied)) {
        return new Response(JSON.stringify({ ok: false, message: "Invalid CSRF token." }), {
          status: 403, headers: { "content-type": "application/json" },
        });
      }
      if (!toolName) {
        return new Response(JSON.stringify({ ok: false, message: "Tool name is required." }), {
          status: 400, headers: { "content-type": "application/json" },
        });
      }
      try {
        const mcpUrl = `${ctx.baseUrl}${ctx.projectPrefix}/Collab/MCP`;
        const rpcHeaders = { "content-type": "application/json" };
        if (env.CONTROL_API_TOKEN) rpcHeaders.authorization = `Bearer ${env.CONTROL_API_TOKEN}`;
        const rpcResp = await fetch(mcpUrl, {
          method: "POST",
          headers: rpcHeaders,
          body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: toolName, arguments: args } }),
        });
        const rpcData = await rpcResp.json().catch(() => ({}));
        return new Response(JSON.stringify({ ok: rpcResp.ok && !rpcData.error, result: rpcData.result || rpcData.error || rpcData }), {
          status: rpcResp.ok ? 200 : rpcResp.status,
          headers: { "content-type": "application/json" },
        });
      } catch (err) {
        return new Response(JSON.stringify({ ok: false, message: String(err?.message || err) }), {
          status: 502, headers: { "content-type": "application/json" },
        });
      }
    }

    // ── Legacy /ui/* async endpoints ──────────────────────────────
    if (path === "/ui" || path.startsWith("/ui/") || /^\/[^/]+\/ui\//.test(path)) {
      return new Response(JSON.stringify({ ok: false, message: "Manage this resource directly from its Cloudflare dashboard page." }), {
        status: 400,
        headers: { "content-type": "application/json" },
      });
    }

    // ── 404 ───────────────────────────────────────────────────────
    return new Response(
      baseLayout({ title: "Not Found", body: "<h2>404 Not Found</h2>", flashes: [], csrfToken: ctx.csrfToken, baseUrl: ctx.baseUrl, projectPrefix: ctx.projectPrefix }),
      { status: 404, headers: { "content-type": "text/html; charset=utf-8" } }
    );
}

export default {
  async fetch(request, env, ctx) {
    const response = await handleDashboard(request, env, ctx);
    const session = sessionByRequest.get(request);
    if (!session || !response || response.headers.has("set-cookie")) return response;
    try {
      const headers = new Headers(response.headers);
      await setEncryptedSessionCookie(headers, env.SECRET_KEY || "default-secret", session, SESSION_TTL_SECONDS);
      // Every dashboard HTML/JSON response is personalized (encrypted session
      // cookie, project choices, CSRF token). Never allow shared/edge caching.
      const ct = headers.get("content-type") || "";
      if (ct.includes("text/html")) {
        headers.set("cache-control", "private, no-store");
      } else if (ct.includes("application/json")) {
        headers.set("cache-control", "no-store");
      }
      return new Response(response.body, { status: response.status, statusText: response.statusText, headers });
    } catch {
      return response;
    }
  },
  // Cron Trigger (every minute): run queued long-running Colab MCP jobs.
  async scheduled(_controller, env, ctx) {
    ctx.waitUntil(
      runPendingColabJobs(env, 4).catch((err) => {
        console.error("colab jobs cron failed", err);
      }),
    );
    ctx.waitUntil(
      runPendingDriveJobs(env, 4).catch((err) => {
        console.error("drive jobs cron failed", err);
      }),
    );
  },
};
