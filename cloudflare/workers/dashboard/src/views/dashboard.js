/** Dashboard page (port of app/routers/dashboard.py GET /). */

import { baseLayout, escapeHtml, timeago } from "../templates.js";

export async function renderDashboard({
  supabaseUrl,
  serviceRoleKey,
  projectId,
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  flashes = [],
  session,
  environment = "production",
  staticVersion = "0000000000",
}) {
  // Fetch sandbox profiles for this project
  let profiles = [];
  let counts = { active: 0, sleeping: 0, error: 0, total: 0 };
  try {
    profiles = await supabaseSelect(
      supabaseUrl,
      serviceRoleKey,
      "sandbox_profiles",
      { select: "*", filters: { project_id: `eq.${projectId}` }, order: "created_at.desc" }
    );
    for (const p of profiles) {
      const st = String(p.status || "").toLowerCase();
      if (st === "active") counts.active++;
      else if (st === "sleeping") counts.sleeping++;
      else if (st === "error") counts.error++;
      counts.total++;
    }
  } catch (_) {}

  // Task counts
  let activeTasks = 0;
  let recentTasks = 0;
  try {
    const activeRes = await supabaseSelect(
      supabaseUrl,
      serviceRoleKey,
      "task_runs",
      { select: "id", filters: { project_id: `eq.${projectId}`, status: `in.(queued,running)` }, limit: 30 }
    );
    activeTasks = Array.isArray(activeRes) ? activeRes.length : 0;
    const recentRes = await supabaseSelect(
      supabaseUrl,
      serviceRoleKey,
      "task_runs",
      { select: "id", filters: { project_id: `eq.${projectId}`, status: `!in.(queued,running)` }, limit: 10 }
    );
    recentTasks = Array.isArray(recentRes) ? recentRes.length : 0;
  } catch (_) {}

  // File stats
  let fileCount = 0;
  let storageBytes = 0;
  try {
    const files = await supabaseSelect(
      supabaseUrl,
      serviceRoleKey,
      "agent_files",
      { select: "id,size_bytes", filters: { project_id: `eq.${projectId}` } }
    );
    fileCount = Array.isArray(files) ? files.length : 0;
    storageBytes = Array.isArray(files)
      ? files.reduce((sum, f) => sum + (parseInt(f.size_bytes) || 0), 0)
      : 0;
  } catch (_) {}

  // Integration counts
  let integrationEnabled = 0;
  let integrationConfigured = 0;
  let integrationIssues = 0;
  try {
    const integrations = await supabaseSelect(
      supabaseUrl,
      serviceRoleKey,
      "provider_connections",
      { select: "id,enabled,config_encrypted,status", filters: { project_id: `eq.${projectId}` } }
    );
    for (const inc of Array.isArray(integrations) ? integrations : []) {
      if (inc.enabled) integrationEnabled++;
      if (inc.config_encrypted) integrationConfigured++;
      if (inc.enabled && (inc.status === "error" || inc.status === "disconnected")) integrationIssues++;
    }
  } catch (_) {}

  // Connection issues
  let connectionIssues = 0;
  try {
    const conns = await supabaseSelect(
      supabaseUrl,
      serviceRoleKey,
      "provider_connections",
      {
        select: "id",
        filters: {
          project_id: `eq.${projectId}`,
          status: `in.(error,expired,disconnected)`,
        },
      }
    );
    connectionIssues = Array.isArray(conns) ? conns.length : 0;
  } catch (_) {}

  // Active keys
  let activeKeyCount = 0;
  try {
    const now = new Date().toISOString();
    const keys = await supabaseSelect(
      supabaseUrl,
      serviceRoleKey,
      "api_keys",
      {
        select: "id",
        filters: {
          project_id: `eq.${projectId}`,
          revoked_at: "is.null",
        },
      }
    );
    const keyList = Array.isArray(keys) ? keys : [];
    activeKeyCount = keyList.filter(
      (k) => !k.expires_at || k.expires_at > now
    ).length;
  } catch (_) {}

  // Failed tasks
  let failedTaskCount = 0;
  try {
    const failed = await supabaseSelect(
      supabaseUrl,
      serviceRoleKey,
      "task_runs",
      {
        select: "id",
        filters: {
          project_id: `eq.${projectId}`,
          status: `in.(error,failed,interrupted)`,
        },
      }
    );
    failedTaskCount = Array.isArray(failed) ? failed.length : 0;
  } catch (_) {}

  // Error profile
  const errorProfile = profiles.find((p) => p.status === "error");

  // Owner exists check
  let ownerExists = false;
  try {
    const owners = await supabaseSelect(
      supabaseUrl,
      serviceRoleKey,
      "agentmesh_users",
      { select: "id", limit: 1 }
    );
    ownerExists = Array.isArray(owners) && owners.length > 0;
  } catch (_) {}

  const readyForAgent = ownerExists && activeKeyCount > 0;
  const projectReady = true; // simplified - default project always exists

  const setupChecklist = [
    {
      label: "Create a project",
      href: `${projectPrefix}/projects`,
      done: projectReady,
      hint: "Projects keep connected accounts, access keys, files and tasks separate.",
    },
    {
      label: "Connect a provider",
      href: `${projectPrefix}/connections`,
      done: (profiles.length || 0) > 0,
      hint: "Add a Google or GitHub account so your agents have a credential to use.",
    },
    {
      label: "Create an access key",
      href: `${projectPrefix}/keys`,
      done: activeKeyCount > 0,
      hint: "An access key creates the capability URL an agent can call.",
    },
    {
      label: "Open the agent guide",
      href: `${projectPrefix}/agent-guide`,
      done: readyForAgent,
      hint: "Copy the connection link or the agent prompt once the basics are in place.",
    },
  ];

  const activeProfilesHtml = profiles
    .map(
      (p) => `
      <tr>
        <td>${escapeHtml(p.name)}</td>
        <td><span class="badge bg-${p.status === "active" ? "success" : p.status === "sleeping" ? "warning" : "danger"}">${escapeHtml(p.status)}</span></td>
        <td>${escapeHtml(timeago(p.created_at))}</td>
        <td>
          <form method="POST" action="${projectPrefix}/dashboard/sandbox/${escapeHtml(p.id)}/delete" class="d-inline" onsubmit="return confirm('Delete this sandbox?')">
            <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
            <button type="submit" class="btn btn-sm btn-danger">Delete</button>
          </form>
        </td>
      </tr>
    `
    )
    .join("");

  const body = `
    <h2>Dashboard</h2>
    <div class="row">
      <div class="col-md-3"><div class="card text-white bg-primary mb-3"><div class="card-body"><h5 class="card-title">Sandboxes</h5><p class="card-text display-4">${counts.total}</p></div></div></div>
      <div class="col-md-3"><div class="card text-white bg-info mb-3"><div class="card-body"><h5 class="card-title">Active Tasks</h5><p class="card-text display-4">${activeTasks}</p></div></div></div>
      <div class="col-md-3"><div class="card text-white bg-warning mb-3"><div class="card-body"><h5 class="card-title">Files</h5><p class="card-text display-4">${fileCount}</p></div></div></div>
      <div class="col-md-3"><div class="card text-white bg-success mb-3"><div class="card-body"><h5 class="card-title">Active Keys</h5><p class="card-text display-4">${activeKeyCount}</p></div></div></div>
    </div>

    <h3 class="mt-4">Setup Checklist</h3>
    <ul class="list-group mb-4">
      ${setupChecklist
        .map(
          (item) => `
        <li class="list-group-item d-flex justify-content-between align-items-center">
          <div>
            <a href="${escapeHtml(item.href)}">${escapeHtml(item.label)}</a>
            <div class="small text-muted">${escapeHtml(item.hint)}</div>
          </div>
          <span class="badge bg-${item.done ? "success" : "secondary"}">${item.done ? "Done" : "Pending"}</span>
        </li>
      `
        )
        .join("")}
    </ul>

    <h3 class="mt-4">Sandbox Profiles</h3>
    <table class="table">
      <thead><tr><th>Name</th><th>Status</th><th>Created</th><th>Actions</th></tr></thead>
      <tbody>${activeProfilesHtml || "<tr><td colspan='4'>No sandbox profiles yet.</td></tr>"}</tbody>
    </table>
  `;

  return baseLayout({
    title: "Dashboard",
    currentPage: "dashboard",
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix,
    body,
    environment,
    staticVersion,
  });
}

async function supabaseSelect(supabaseUrl, serviceRoleKey, table, opts = {}) {
  const { select = "*", filters = {}, order = null, limit = null } = opts;
  const params = { select };
  for (const [k, v] of Object.entries(filters)) params[k] = v;
  if (order) params.order = order;
  if (limit) params.limit = String(limit);
  const base = supabaseUrl.replace(/\/+$/, "") + "/rest/v1/" + table;
  const url = new URL(base);
  for (const [k, v] of Object.entries(params)) url.searchParams.set(k, String(v));
  const resp = await fetch(url.toString(), {
    headers: {
      apikey: serviceRoleKey,
      Authorization: `Bearer ${serviceRoleKey}`,
      Accept: "application/json",
      Prefer: "return=representation",
    },
  });
  if (!resp.ok) return [];
  return resp.json();
}
