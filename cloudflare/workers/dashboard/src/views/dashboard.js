/** Dashboard overview page (port of app/routers/dashboard.py GET /). */

import { baseLayout, escapeHtml, timeago } from "../templates.js";
import { sbSelect } from "../supabase.js";

function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  const units = ["B", "KiB", "MiB", "GiB"];
  let i = 0;
  let v = n;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v.toFixed(i ? 1 : 0)} ${units[i]}`;
}

export async function renderDashboard({
  supabaseUrl,
  serviceRoleKey,
  projectId,
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  currentProject = null,
  projectChoices = [],
  flashes = [],
  environment = "production",
  staticVersion = "0000000000",
}) {
  const pfx = projectPrefix || "";
  const sb = (table, opts) =>
    sbSelect(supabaseUrl, serviceRoleKey, table, opts).catch(() => []);
  const pf = { project_id: `eq.${projectId}` };

  const [
    connections,
    integrations,
    keys,
    files,
    tasks,
    aiCreds,
    aiModels,
    aiProfiles,
    owners,
  ] = await Promise.all([
    sb("provider_connections", { select: "id,provider,label,account,is_active,is_enabled,status,expires_at", filters: pf, order: "created_at.desc", limit: 100 }),
    sb("integrations", { select: "id,key,name,enabled,config_encrypted,status,last_error", filters: pf, limit: 100 }),
    sb("api_keys", { select: "id,name,revoked_at,expires_at", filters: pf, limit: 200 }),
    sb("agent_files", { select: "id,size_bytes", filters: pf, limit: 500 }),
    sb("task_runs", { select: "id,tool,status,created_at,error_message", filters: pf, order: "created_at.desc", limit: 30 }),
    sb("ai_provider_credentials", { select: "id,enabled,status,cooldown_until", filters: pf, limit: 500 }),
    sb("ai_models", { select: "id,enabled", filters: pf, limit: 500 }),
    sb("ai_model_profiles", { select: "id,enabled", filters: pf, limit: 200 }),
    sb("agentmesh_users", { select: "id", limit: 1 }),
  ]);

  const now = new Date().toISOString();
  const connList = Array.isArray(connections) ? connections : [];
  const intList = Array.isArray(integrations) ? integrations : [];
  const keyList = Array.isArray(keys) ? keys : [];
  const fileList = Array.isArray(files) ? files : [];
  const taskList = Array.isArray(tasks) ? tasks : [];
  const credList = Array.isArray(aiCreds) ? aiCreds : [];
  const modelList = Array.isArray(aiModels) ? aiModels : [];
  const profileList = Array.isArray(aiProfiles) ? aiProfiles : [];

  const activeKeyCount = keyList.filter(
    (k) => !k.revoked_at && (!k.expires_at || k.expires_at > now)
  ).length;
  const activeConnCount = connList.filter(
    (c) => c.is_enabled && (!c.expires_at || c.expires_at > now)
  ).length;
  const connectionIssues = connList.filter((c) =>
    ["error", "expired", "disconnected"].includes(String(c.status || "").toLowerCase()) ||
    (c.expires_at && c.expires_at <= now)
  ).length;
  const integrationEnabled = intList.filter((i) => Boolean(i.enabled)).length;
  const integrationConfigured = intList.filter((i) => Boolean(i.config_encrypted)).length;
  const integrationIssues = intList.filter(
    (i) => Boolean(i.enabled) && ["error", "disconnected"].includes(String(i.status || "").toLowerCase())
  ).length;

  const storageBytes = fileList.reduce((sum, f) => sum + (parseInt(f.size_bytes, 10) || 0), 0);
  const activeTasks = taskList.filter((t) => ["queued", "running"].includes(String(t.status || "").toLowerCase())).length;
  const failedTasks = taskList.filter((t) => ["error", "failed", "interrupted"].includes(String(t.status || "").toLowerCase())).length;
  const healthyCreds = credList.filter(
    (c) => c.enabled && (!c.cooldown_until || c.cooldown_until <= now) && !["invalid", "error", "revoked"].includes(String(c.status || "").toLowerCase())
  ).length;
  const enabledModels = modelList.filter((m) => Boolean(m.enabled)).length;
  const enabledProfiles = profileList.filter((p) => Boolean(p.enabled)).length;

  const ownerExists = Array.isArray(owners) && owners.length > 0;
  const readyForAgent = ownerExists && activeKeyCount > 0;

  const setupChecklist = [
    {
      label: "Create a project",
      href: `${pfx}/projects`,
      done: true,
      hint: "Projects keep connected accounts, access keys, files and tasks separate.",
    },
    {
      label: "Connect a provider",
      href: `${pfx}/connections`,
      done: connList.length > 0,
      hint: "Add a Google or GitHub account so your agents have a credential to use.",
    },
    {
      label: "Create an access key",
      href: `${pfx}/keys`,
      done: activeKeyCount > 0,
      hint: "An access key creates the capability URL an agent can call.",
    },
    {
      label: "Open the agent guide",
      href: `${pfx}/agent-guide`,
      done: readyForAgent,
      hint: "Copy the connection link or the agent prompt once the basics are in place.",
    },
  ];

  const recentTaskRows = taskList.slice(0, 10).map((t) => {
    const st = String(t.status || "unknown").toLowerCase();
    const dotClass =
      st === "completed" || st === "succeeded" || st === "done"
        ? "status-active"
        : st === "running" || st === "queued"
          ? "status-sleeping"
          : "status-error";
    return `
      <article class="list-item">
        <div class="list-main">
          <span class="status-dot ${dotClass}" aria-hidden="true"></span>
          <div>
            <strong>${escapeHtml(t.tool || "Task")}</strong>
            <div class="list-meta">
              <span>${escapeHtml(st)}</span>
              <span>${escapeHtml(timeago(t.created_at))}</span>
            </div>
            ${t.error_message ? `<p class="hint text-danger">${escapeHtml(String(t.error_message).slice(0, 160))}</p>` : ""}
          </div>
        </div>
      </article>
    `;
  }).join("");

  const body = `
    <header class="page-head">
      <div>
        <p class="eyebrow">Workspace</p>
        <h1>Overview</h1>
        <p class="page-subtitle">Workspace health, connected accounts, AI gateway readiness, and recent activity for <code>${escapeHtml(projectId)}</code>.</p>
      </div>
      <div class="action-row">
        <a class="btn btn-sm" href="${escapeHtml(pfx)}/mcp">MCP Setup</a>
        <a class="btn btn-sm btn-primary" href="${escapeHtml(pfx)}/agent-guide">Agent guide</a>
      </div>
    </header>

    <section class="stat-grid" aria-label="Workspace metrics">
      <a class="metric-card" href="${escapeHtml(pfx)}/keys">
        <span class="metric-label">Active keys</span>
        <strong class="metric-value">${activeKeyCount}</strong>
        <span class="metric-note">${keyList.length} total stored</span>
      </a>
      <a class="metric-card" href="${escapeHtml(pfx)}/connections">
        <span class="metric-label">Connections</span>
        <strong class="metric-value">${activeConnCount}</strong>
        <span class="metric-note">${connectionIssues ? `${connectionIssues} need attention` : `${connList.length} total`}</span>
      </a>
      <a class="metric-card" href="${escapeHtml(pfx)}/integrations">
        <span class="metric-label">Integrations</span>
        <strong class="metric-value">${integrationEnabled}</strong>
        <span class="metric-note">${integrationConfigured} configured · ${integrationIssues} issues</span>
      </a>
      <a class="metric-card" href="${escapeHtml(pfx)}/ai">
        <span class="metric-label">AI gateway</span>
        <strong class="metric-value">${healthyCreds}</strong>
        <span class="metric-note">${enabledModels} models · ${enabledProfiles} profiles</span>
      </a>
      <a class="metric-card" href="${escapeHtml(pfx)}/files">
        <span class="metric-label">Files</span>
        <strong class="metric-value">${fileList.length}</strong>
        <span class="metric-note">${escapeHtml(formatBytes(storageBytes))}</span>
      </a>
      <a class="metric-card" href="${escapeHtml(pfx)}/colab">
        <span class="metric-label">Tasks</span>
        <strong class="metric-value">${activeTasks}</strong>
        <span class="metric-note">${failedTasks ? `${failedTasks} failed` : `${taskList.length} recent`}</span>
      </a>
    </section>

    <section class="card">
      <div class="card-head">
        <div>
          <h2>Setup checklist</h2>
          <p>Everything needed to connect an AI agent to this project.</p>
        </div>
        <span class="status-label ${readyForAgent ? "status-ok" : "status-warn"}">${readyForAgent ? "Ready" : "Setup needed"}</span>
      </div>
      <div class="list">
        ${setupChecklist.map((item) => `
          <article class="list-item">
            <div class="list-main">
              <span class="status-dot ${item.done ? "status-active" : "status-sleeping"}" aria-hidden="true"></span>
              <div>
                <a href="${escapeHtml(item.href)}"><strong>${escapeHtml(item.label)}</strong></a>
                <p class="hint">${escapeHtml(item.hint)}</p>
              </div>
            </div>
            <div class="list-actions">
              <span class="status-label ${item.done ? "status-ok" : ""}">${item.done ? "Done" : "Pending"}</span>
              <a class="btn btn-sm btn-ghost" href="${escapeHtml(item.href)}">Open</a>
            </div>
          </article>
        `).join("")}
      </div>
    </section>

    <section class="card">
      <div class="card-head">
        <div>
          <h2>Connected accounts</h2>
          <p>${connList.length} stored for project <code>${escapeHtml(projectId)}</code>.</p>
        </div>
        <a class="btn btn-sm" href="${escapeHtml(pfx)}/connections">Manage</a>
      </div>
      <div class="list">
        ${connList.slice(0, 6).map((c) => {
          const isExpired = Boolean(c.expires_at && c.expires_at <= now);
          const dotClass = isExpired ? "status-error" : c.is_enabled ? "status-active" : "status-sleeping";
          return `
            <article class="list-item">
              <div class="list-main">
                <span class="status-dot ${dotClass}" aria-hidden="true"></span>
                <div>
                  <strong>${escapeHtml(c.label || c.account || c.provider)}</strong>
                  <code>${escapeHtml(c.provider)}</code>
                  <div class="list-meta">
                    <span>${escapeHtml(c.account || "")}</span>
                    <span>${isExpired ? "expired" : c.is_enabled ? "enabled" : "disabled"}</span>
                  </div>
                </div>
              </div>
            </article>
          `;
        }).join("") || `<div class="empty"><strong>No connected accounts</strong><p>Connect Google or GitHub to enable Drive, Colab, and GitHub tools.</p><a class="btn btn-sm btn-primary" href="${escapeHtml(pfx)}/connections">Connect account</a></div>`}
      </div>
    </section>

    <section class="card">
      <div class="card-head">
        <div>
          <h2>Recent activity</h2>
          <p>Latest task runs recorded for this project.</p>
        </div>
        <a class="btn btn-sm btn-ghost" href="${escapeHtml(pfx)}/colab">Open Colab</a>
      </div>
      <div class="list">
        ${recentTaskRows || `<div class="empty"><strong>No tasks yet</strong><p>Run compute workloads through Colab MCP or the workspace page.</p></div>`}
      </div>
    </section>
  `;

  return baseLayout({
    title: "Overview",
    currentPage: "dashboard",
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
