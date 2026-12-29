/** Projects page (port of app/routers/projects.py). */

import { baseLayout, escapeHtml, timeago } from "../templates.js";
import { encryptSession, setSessionCookie, clearSessionCookie } from "../auth.js";
import { sbSelect, sbInsert, sbUpdate, sbDelete } from "../supabase.js";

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

export async function renderProjects({
  supabaseUrl,
  serviceRoleKey,
  projectId,
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  flashes = [],
  currentProject = null,
  environment = "production",
  staticVersion = "0000000000",
}) {
  let projects = [];
  try {
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "agentmesh_projects", {
      select: "*",
      order: "created_at.desc",
    });
    projects = Array.isArray(rows) ? rows : [];
  } catch (_) {}

  const selectedProject = projectId;
  const mcpEndpoints = [
    { path: "MCP", label: "All tools" },
    { path: "Collab/MCP", label: "Colab" },
    { path: "GitHub/MCP", label: "GitHub" },
    { path: "Drive/MCP", label: "Drive" },
    { path: "Package/MCP", label: "Packages" },
    { path: "UniversalAPI/MCP", label: "Universal API" },
  ];

  const projectsHtml = projects.map((p) => {
    const active = p.id === selectedProject;
    const endpointsHtml = mcpEndpoints.map((ep) => `
      <div class="copy-field"><code>${escapeHtml(`${baseUrl}${projectPrefix ? "/" + projectPrefix : ""}/${p.id}/${ep.path}`)}</code><span class="badge">${escapeHtml(ep.label)}</span><button type="button" class="btn btn-sm" data-copy="${escapeHtml(`${baseUrl}${projectPrefix ? "/" + projectPrefix : ""}/${p.id}/${ep.path}`)}">Copy</button></div>
    `).join("");

    return `
    <article class="list-item" data-search-row data-category="${active ? "active" : "ready"}" data-search-text="${escapeHtml(p.name)} ${escapeHtml(p.id)}">
      <div class="list-main"><span class="status-dot ${active ? "status-active" : "status-sleeping"}" aria-hidden="true"></span><div><strong>${escapeHtml(p.name)}</strong><p class="hint mono">${escapeHtml(p.id)}</p><div class="list-meta"><span class="badge ${active ? "badge-active" : ""}">${active ? "Active" : "Ready"}</span>${p.is_default ? "<span>Default</span>" : ""}</div></div></div>
      <div class="list-actions">
        ${!active ? `<form method="POST" action="${projectPrefix}/projects/${escapeHtml(p.id)}/select"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><button type="submit" class="btn btn-sm btn-primary">Switch</button></form>` : ""}
        <details class="disclosure"><summary>Links &amp; settings</summary><div class="disclosure-body stack">
          <div class="field"><span class="field-label">Google sign-in redirect for this project</span><div class="copy-field"><code>${escapeHtml(p.oauth_redirect_uri || "")}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(p.oauth_redirect_uri || "")}">Copy</button></div></div>
          <div class="field"><span class="field-label">MCP links for this project</span><div class="list">${endpointsHtml}</div></div>
          <form method="POST" action="${projectPrefix}/projects/${escapeHtml(p.id)}/rename" class="stack">
            <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
            <div class="field"><label for="rename-${p.id}">Project name</label><input id="rename-${p.id}" name="name" class="input" value="${escapeHtml(p.name)}" required></div>
            <button type="submit" class="btn btn-sm">Save name</button>
          </form>
          ${!p.is_default ? `<form method="POST" action="${projectPrefix}/projects/${escapeHtml(p.id)}/delete"><input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}"><button type="submit" class="btn btn-sm btn-danger">Delete project</button></form>` : ""}
        </div></details>
      </div>
    </article>
    `;
  }).join("");

  const body = `
    <header class="page-head">
      <div>
        <p class="eyebrow">Project</p>
        <h1>Projects</h1>
        <p class="page-subtitle">Each Project is an isolation boundary for its connected accounts, access keys, files, tasks and tool settings. Switch projects from the top bar at any time.</p>
        <p class="status-summary"><span class="status-label status-ok">${projects.length} project${projects.length === 1 ? "" : "s"}</span><span class="status-label">Active: ${escapeHtml(currentProject?.name || "Default")}</span></p>
      </div>
      <div class="action-row"><a class="btn" href="${projectPrefix}/security">Review access</a></div>
    </header>
    <section class="card" aria-labelledby="project-create-title">
      <div class="card-head"><div><h2 id="project-create-title">Create a project</h2><p>Use a short name. The ID is used in machine-facing MCP links.</p></div><span class="tier-label">Basic</span></div>
      <div class="card-body">
        <form method="POST" action="${projectPrefix}/projects" class="stack">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <div class="form-grid two"><div class="field"><label for="project-name">Project name</label><input id="project-name" name="name" class="input" placeholder="Mobile app" required></div><div class="field"><label for="project-id">Project ID <span class="muted">(optional)</span></label><input id="project-id" name="project_id" class="input mono" placeholder="mobile-app"><p class="hint mt-1">Used in machine-facing MCP links.</p></div></div>
          <button type="submit" class="btn btn-primary">Create project</button>
        </form>
      </div>
    </section>
    <section class="card" data-search-scope aria-labelledby="project-list-title">
      <div class="card-head"><div><h2 id="project-list-title">Your projects</h2><p>${projects.length} project${projects.length === 1 ? "" : "s"} available to this account.</p></div></div>
      <div class="toolbar"><label class="search-field"><span class="sr-only">Search projects</span><input class="input" type="search" data-search placeholder="Search projects…"></label><div class="filters" aria-label="Filter projects"><button type="button" class="filter-chip" data-filter="active">Active</button><button type="button" class="filter-chip" data-filter="ready">Ready</button></div></div>
      ${projects.length ? `<div class="list">${projectsHtml}</div><p class="search-empty" data-search-empty hidden>No projects match your search or filter.</p>` : `<div class="empty" data-search-empty><strong>No projects yet</strong><p>Create one above to isolate a new project.</p></div>`}
    </section>
  `;

  return baseLayout({
    title: "Projects",
    currentPage: "projects",
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix,
    body,
    environment,
    staticVersion,
  });
}

export async function handleProjectAction(request, env, authSession, projectId, ctx, action, id) {
  const form = await request.formData();
  if (!validateCsrf(authSession, form.get("csrf_token"))) {
    return new Response("Invalid CSRF token", { status: 403 });
  }
  try {
    switch (action) {
      case "create": {
        const name = String(form.get("name") || "").trim();
        const project_id = String(form.get("project_id") || "").trim() || name.toLowerCase().replace(/[^a-z0-9-]/g, "-");
        await sbInsert(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agentmesh_projects", {
          id: project_id,
          name,
          is_default: false,
          created_at: new Date().toISOString(),
        });
        flash(authSession, `Project "${escapeHtml(name)}" created.`, "success");
        return redirectWithSession(`${ctx.projectPrefix}/projects`, authSession, env);
      }
      case "select":
        // Store selected project in session
        authSession.project_id = id;
        return redirectWithSession(`${ctx.projectPrefix}/dashboard`, authSession, env);
      case "rename": {
        const name = String(form.get("name") || "").trim();
        await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agentmesh_projects", id, { name });
        flash(authSession, `Project renamed to "${escapeHtml(name)}".`, "success");
        break;
      }
      case "delete":
        await sbDelete(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agentmesh_projects", id);
        flash(authSession, "Project deleted.", "success");
        break;
    }
  } catch (_) {
    flash(authSession, `Failed to ${action} project.`, "error");
  }
  return redirectWithSession(`${ctx.projectPrefix}/projects`, authSession, env);
}
