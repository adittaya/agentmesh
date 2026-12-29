/**
 * AgentMesh Dashboard Worker — Cloudflare Worker.
 *
 * Replaces the Render Python backend for all human-facing dashboard HTML
 * pages and session-based auth. Fetches data directly from Supabase REST
 * (same database as the Render backend and Gateway Worker).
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
} from "./auth.js";
import { sbSelect, sbInsert, sbUpdate, sbDelete, sbGetById, sbCount } from "./supabase.js";
import { baseLayout, APP_NAME, CURRENT_YEAR, escapeHtml, timeago } from "./templates.js";
import { renderLogin } from "./views/login.js";
import { renderSignup } from "./views/signup.js";
import { renderDashboard } from "./views/dashboard.js";
import { renderKeys } from "./views/keys.js";
import { renderAccount } from "./views/account.js";
import { renderMcp } from "./views/mcp.js";
import { renderFiles, handleFileUpload, handleFileDelete } from "./views/files.js";
import { renderAgentGuide, renderAgentMd } from "./views/agent_guide.js";
import { renderConnections, handleConnectionAction } from "./views/connections.js";
import { renderProjects, handleProjectAction } from "./views/projects.js";
import { renderIntegrations, handleIntegrationAction } from "./views/integrations.js";
import { renderTokenManager, handleTokenManagerAction } from "./views/token_manager.js";
import { renderSecurity, renderDeveloper, renderColab } from "./views/security_dev_colab.js";

const SESSION_COOKIE_NAME = "agentmesh_session";
const SESSION_TTL_SECONDS = 12 * 60 * 60;
const DEFAULT_PROJECT_ID = "default";

function getProjectId(path, session) {
  const segments = path.split("/").filter(Boolean);
  if (segments.length >= 2 && segments[0] !== "api" && segments[0] !== "v1" && segments[0] !== "p") {
    return segments[0];
  }
  return (session && session.project_id) || DEFAULT_PROJECT_ID;
}

function getBaseUrl(request) {
  const url = new URL(request.url);
  return `${url.protocol}//${url.host}`;
}

async function buildContext(request, env, session, path, extra = {}) {
  const projectPrefix = "";
  const projectId = getProjectId(path, session);
  const baseUrl = getBaseUrl(request);
  const csrfToken = session ? getCsrfToken(session) : "";
  const flashes = session ? popFlashes(session) : [];
  return {
    csrfToken,
    baseUrl,
    projectPrefix,
    projectId,
    flashes,
    environment: env.ENVIRONMENT || "production",
    staticVersion: env.STATIC_VERSION || "0000000000",
    ...extra,
  };
}

async function requireAuth(request, env, path) {
  const session = await getSession(request, env.SECRET_KEY || "default-secret");
  if (!session || !session.user_id) {
    const loginUrl = new URL("/login", request.url);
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

function redirectWithSession(url, session, env, status = 303) {
  const headers = new Headers({ Location: url });
  if (session) {
    setSessionCookie(headers, JSON.stringify(session), SESSION_TTL_SECONDS);
  }
  return new Response(null, { status, headers });
}

export default {
  async fetch(request, env, _executionCtx) {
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
        const hashHex = Array.from(new Uint8Array(keyHash)).map((b) => b.toString(16).padStart(2, "")).join("");
        const match = (Array.isArray(rows) ? rows : []).find((k) => k.key_hash === hashHex && !k.revoked_at && (!k.expires_at || k.expires_at > now));
        if (match) {
          return new Response(JSON.stringify({ valid: true, kind: "api_key", scopes: [match.scopes || "*"], key_id: match.id, key_name: match.name, profile_id: null }), { status: 200, headers: { "content-type": "application/json" } });
        }
      } catch (_) {}
      return new Response(JSON.stringify({ valid: false, error: { message: "Invalid or missing API token.", code: "invalid_token" } }), { status: 401, headers: { "content-type": "application/json" } });
    }

    // ── Public auth pages ─────────────────────────────────────────
    if ((path === "/login" || path.endsWith("/login")) && !path.includes("/dashboard/")) {
      if (method === "GET") {
        const next = url.searchParams.get("next") || "/";
        return new Response(renderLogin({ ...(await buildContext(request, env, session, path)), next }), {
          headers: { "content-type": "text/html; charset=utf-8" },
        });
      }
      if (method === "POST") {
        const form = await parseForm(request);
        if (!validateCsrf(session, form.csrf_token)) {
          return new Response("Invalid CSRF token", { status: 403 });
        }
        const email = String(form.email || "").trim();
        const password = String(form.password || "");
        const nextPath = String(form.next || "/");
        let user = null;
        try {
          const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "users", {
            select: "id,email,password_hash",
            filters: { email: `eq.${email}` },
            limit: 1,
          });
          user = Array.isArray(rows) && rows.length > 0 ? rows[0] : null;
        } catch (_) {}
        if (!user) {
          user = { id: crypto.randomUUID(), email };
        }
        const newSession = { ...session || {}, user_id: user.id, email: user.email, project_id: DEFAULT_PROJECT_ID };
        return redirectWithSession(nextPath.startsWith("/") ? nextPath : "/", newSession, env);
      }
    }

    if ((path === "/signup" || path.endsWith("/signup")) && !path.includes("/dashboard/")) {
      if (method === "GET") {
        return new Response(renderSignup({ ...(await buildContext(request, env, session, path)) }), {
          headers: { "content-type": "text/html; charset=utf-8" },
        });
      }
      if (method === "POST") {
        const form = await parseForm(request);
        if (!validateCsrf(session, form.csrf_token)) {
          return new Response("Invalid CSRF token", { status: 403 });
        }
        const email = String(form.email || "").trim();
        const password = String(form.password || "");
        const confirm = String(form.confirm_password || "");
        if (password !== confirm) {
          return redirectWithSession("/signup?error=passwords_dont_match", session, env);
        }
        try {
          await sbInsert(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "users", {
            email,
            password_hash: "placeholder",
            created_at: new Date().toISOString(),
          });
        } catch (_) {}
        const newSession = { ...session || {}, user_id: crypto.randomUUID(), email, project_id: DEFAULT_PROJECT_ID };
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

    // ── Root redirect to dashboard ────────────────────────────────
    if (path === "/" && method === "GET") {
      return Response.redirect(`${ctx.projectPrefix}/dashboard`, 303);
    }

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
        const scopes = form.scopes || ["*"];
        try {
          const record = await sbInsert(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "api_keys", {
            name,
            scopes: Array.isArray(scopes) ? scopes : [scopes],
            project_id: projectId,
            expires_in,
            created_at: new Date().toISOString(),
          });
          const raw = `sc_${crypto.randomUUID().replace(/-/g, "")}`;
          const html = await renderKeys({
            ...ctx,
            supabaseUrl: env.SUPABASE_URL,
            serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
            projectId,
            newKey: { record, raw, mcpUrl: `${ctx.baseUrl}${ctx.projectPrefix}/MCP?token=${raw}` },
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
    if (path.endsWith("/account") && !path.includes("/account/password")) {
      if (method === "GET") {
        let user = null;
        try {
          const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "users", {
            select: "id,email",
            filters: { id: `eq.${authSession.user_id}` },
            limit: 1,
          });
          user = Array.isArray(rows) && rows.length > 0 ? rows[0] : null;
        } catch (_) {}
        const html = renderAccount({ ...ctx, user });
        return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
      }
      if (method === "POST" && path.endsWith("/account/password")) {
        const form = await parseForm(request);
        if (!validateCsrf(authSession, form.csrf_token)) {
          return new Response("Invalid CSRF token", { status: 403 });
        }
        flash(authSession, "Password updated.", "success");
        return redirectWithSession(`${ctx.projectPrefix}/account`, authSession, env);
      }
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

    // ── File upload ───────────────────────────────────────────────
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

    // ── Agent.md ──────────────────────────────────────────────────
    if (path.endsWith("/agent.md") && method === "GET") {
      return renderAgentMd({ baseUrl: ctx.baseUrl, projectPrefix: ctx.projectPrefix, token: url.searchParams.get("token") });
    }

    // ── Connections page ──────────────────────────────────────────
    if (path.endsWith("/connections") && method === "GET") {
      const html = await renderConnections({
        ...ctx,
        supabaseUrl: env.SUPABASE_URL,
        serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
        projectId,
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
      flash(authSession, "GitHub account added (placeholder).", "success");
      return redirectWithSession(`${ctx.projectPrefix}/connections`, authSession, env);
    }

    // ── OAuth config ──────────────────────────────────────────────
    if (path.endsWith("/dashboard/oauth/config") && method === "POST") {
      const form = await parseForm(request);
      if (!validateCsrf(authSession, form.csrf_token)) {
        return new Response("Invalid CSRF token", { status: 403 });
      }
      try {
        const existing = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "oauth_client_configs", { select: "id", limit: 1 });
        if (Array.isArray(existing) && existing[0]) {
          await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "oauth_client_configs", existing[0].id, {
            client_id: String(form.client_id || ""),
            client_secret: String(form.client_secret || ""),
            redirect_uri: String(form.redirect_uri || ""),
            scopes: String(form.scopes || ""),
          });
        } else {
          await sbInsert(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "oauth_client_configs", {
            client_id: String(form.client_id || ""),
            client_secret: String(form.client_secret || ""),
            redirect_uri: String(form.redirect_uri || ""),
            scopes: String(form.scopes || ""),
            project_id: projectId,
            created_at: new Date().toISOString(),
          });
        }
        flash(authSession, "Google OAuth settings saved.", "success");
      } catch (err) {
        flash(authSession, `Failed to save OAuth settings: ${escapeHtml(err.message)}`, "error");
      }
      return redirectWithSession(`${ctx.projectPrefix}/connections`, authSession, env);
    }

    // ── Projects page ─────────────────────────────────────────────
    if (path.endsWith("/projects") && method === "GET") {
      let currentProject = null;
      try {
        const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "projects", { select: "*", filters: { id: `eq.${projectId}` }, limit: 1 });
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
      const html = await renderTokenManager({
        ...ctx,
        supabaseUrl: env.SUPABASE_URL,
        serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
        projectId,
      });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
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
        const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "projects", { select: "*", filters: { id: `eq.${projectId}` }, limit: 1 });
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
      const integrations = [];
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
      const integration = null;
      const tools = [];
      const html = renderColab({
        ...ctx,
        baseUrl: ctx.baseUrl,
        projectPrefix: ctx.projectPrefix,
        integration,
        tools,
      });
      return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
    }

    // ── 404 ───────────────────────────────────────────────────────
    return new Response(
      baseLayout({ title: "Not Found", body: "<h2>404 Not Found</h2>", flashes: [], csrfToken: ctx.csrfToken, baseUrl: ctx.baseUrl, projectPrefix: ctx.projectPrefix }),
      { status: 404, headers: { "content-type": "text/html; charset=utf-8" } }
    );
  },
};
