/**
 * Template rendering for the dashboard Worker.
 *
 * Matches app/templates/base.html, app/templates/auth_base.html,
 * app/templates/partials/more_links.html, and app/templates/macros/icons.html
 * so cloudflare/pages/static/css/app.css styles every page natively.
 */

export const APP_NAME = "AgentMesh";
export const CURRENT_YEAR = new Date().getFullYear();

/** URL prefix for the active project (port of app/templating.py project_prefix). */
export function projectUrlPrefix(projectId) {
  return projectId && projectId !== "default" ? `/${encodeURIComponent(projectId)}` : "";
}

/** Escape HTML special characters. */
export function escapeHtml(unsafe) {
  if (unsafe == null) return "";
  return String(unsafe)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}

/** Format a date as "X ago" (port of timeago filter). */
export function timeago(value) {
  if (!value) return "—";
  const d = new Date(value);
  if (isNaN(d.getTime())) return "—";
  const seconds = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
  if (seconds < 45) return "just now";
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  if (seconds < 86400 * 30) return `${Math.floor(seconds / 86400)}d ago`;
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}

const ICONS = {
  home: `<path d="m3 10 9-7 9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1Z"/>`,
  terminal: `<path d="m5 7 5 5-5 5"/><path d="M12 17h7"/>`,
  plus: `<path d="M12 5v14M5 12h14"/>`,
  copy: `<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"/>`,
  check: `<path d="m5 12 4 4L19 6"/>`,
  refresh: `<path d="M20 11a8 8 0 1 0-2.3 6.3"/><path d="M20 4v7h-7"/>`,
  play: `<path d="m8 5 11 7-11 7V5Z"/>`,
  moon: `<path d="M21 12.8A8.5 8.5 0 1 1 11.2 3 7 7 0 0 0 21 12.8Z"/>`,
  sun: `<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>`,
  link: `<path d="M10 13a5 5 0 0 0 7.1 0l2.1-2.1a5 5 0 0 0-7.1-7.1L10.8 5"/><path d="M14 11a5 5 0 0 0-7.1 0l-2.1 2.1a5 5 0 0 0 7.1 7.1L13.2 19"/>`,
  sparkles: `<path d="M12 3l1.8 4.9L19 9.7l-5.2 1.8L12 16.5l-1.8-5L5 9.7l5.2-1.8L12 3Z"/><path d="M19 16l.8 2.2L22 19l-2.2.8L19 22l-.8-2.2L16 19l2.2-.8L19 16Z"/>`,
  server: `<rect x="3" y="4" width="18" height="6" rx="1.5"/><rect x="3" y="14" width="18" height="6" rx="1.5"/><path d="M7 7h.01M7 17h.01"/>`,
  folder: `<path d="M3 6a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6Z"/>`,
  file: `<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z"/><path d="M14 3v5h5"/>`,
  users: `<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.9M16 3.1a4 4 0 0 1 0 7.8"/>`,
  key: `<circle cx="8" cy="15" r="4"/><path d="m11 12 9-9M16 7l3 3"/>`,
  code: `<path d="m8 9-4 3 4 3M16 9l4 3-4 3M13.5 5l-3 14"/>`,
  rocket: `<path d="M4.5 16.5c-1.5 1.3-2 4.5-2 4.5s3.2-.5 4.5-2l10.5-10.5A7 7 0 0 0 20 4a7 7 0 0 0-4.5 2.5L4.5 16.5Z"/><path d="M12 9l3 3"/>`,
  branch: `<circle cx="6" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><circle cx="18" cy="6" r="2.5"/><path d="M6 8.5v7M18 8.5c0 4-6 3-12 7"/>`,
  package: `<path d="m12 3 8 4.5v9L12 21l-8-4.5v-9L12 3Z"/><path d="m12 12 8-4.5M12 12v9M12 12 4 7.5"/>`,
  database: `<ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v14c0 1.7 3.6 3 8 3s8-1.3 8-3V5"/><path d="M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/>`,
  activity: `<path d="M3 12h4l3-7 4 14 3-7h4"/>`,
  shield: `<path d="M12 3 5 6v6c0 5 3.5 8 7 9 3.5-1 7-4 7-9V6l-7-3Z"/><path d="m9.5 12 1.8 1.8 3.7-4"/>`,
  settings: `<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.6 1.6 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.6 1.6 0 0 0-1.8-.3 1.6 1.6 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.6 1.6 0 0 0-1-1.5 1.6 1.6 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.6 1.6 0 0 0 .3-1.8 1.6 1.6 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.6 1.6 0 0 0 1.5-1 1.6 1.6 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.6 1.6 0 0 0 1.8.3H9a1.6 1.6 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.6 1.6 0 0 0 1 1.5 1.6 1.6 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.6 1.6 0 0 0-.3 1.8V9a1.6 1.6 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.6 1.6 0 0 0-1.5 1Z"/>`,
  "chevron-right": `<path d="m9 6 6 6-6 6"/>`,
};

export function icon(name, cls = "icon") {
  const path = ICONS[name] || "";
  return `<svg class="${escapeHtml(cls)}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${path}</svg>`;
}

function renderMoreLinks(projectPrefix, currentPage, activePath = "") {
  const pfx = projectPrefix || "";
  const navItem = (href, label, hint, key, iconName) => {
    const fullHref = `${pfx}${href}`;
    let activeLink = currentPage === key;
    if (key === "ai" && activePath) {
      activeLink = activePath === fullHref || (href !== "/ai" && activePath.startsWith(`${fullHref}/`));
    }
    return `<a href="${escapeHtml(fullHref)}" class="more-nav-item ${activeLink ? "active" : ""}"${activeLink ? ' aria-current="page"' : ""}>
      <span class="more-nav-icon">${icon(iconName)}</span>
      <span class="more-nav-copy"><strong>${escapeHtml(label)}</strong><small>${escapeHtml(hint)}</small></span>
      <span class="more-nav-chevron">${icon("chevron-right")}</span>
    </a>`;
  };

  const sections = [
    ["Workspace", [
      ["/projects", "Projects", "Create and switch projects", "projects", "folder"],
      ["/files", "Files", "Upload and manage project artifacts", "files", "file"],
      ["/integrations", "Integrations", "Turn services on or off", "integrations", "link"],
      ["/connections", "Connected accounts", "Google and GitHub sign-ins", "connections", "users"],
      ["/token-manager", "Token Manager", "Generate Google refresh and access tokens", "token-manager", "key"],
      ["/developer", "Developer tools", "Addresses, tools and diagnostics", "developer", "code"],
    ]],
    ["Agent & API", [
      ["/agent-guide", "Agent guide", "Set up your first agent", "guide", "rocket"],
      ["/github", "GitHub controls", "Repository, issue and release tools", "github", "branch"],
      ["/universal-api", "Universal API", "One API for every tool", "universal-api", "terminal"],
      ["/packages", "Packages", "Approve and install packages", "packages", "package"],
      ["/mcp", "MCP connections", "All MCP routes and access keys", "mcp", "link"],
      ["/keys", "Access keys", "Least-privilege credentials", "keys", "key"],
    ]],
    ["AI", [
      ["/ai", "AI Overview", "Health, usage and setup flow", "ai", "sparkles"],
      ["/ai/providers", "Providers & Accounts", "Encrypted keys and rotation", "ai", "key"],
      ["/ai/catalog", "Model Catalog", "Live provider discoveries", "ai", "database"],
      ["/ai/profiles", "Model Profiles", "Routing and bearer tokens", "ai", "package"],
      ["/ai/gateway", "Gateway & Routing", "Client API base URLs", "ai", "link"],
      ["/ai/analytics", "Analytics", "Requests, latency and key health", "ai", "activity"],
      ["/ai/diagnostics", "Diagnostics", "Live gateway health checks", "ai", "shield"],
    ]],
    ["Settings", [
      ["/security", "Security", "Revoke and review access", "security", "shield"],
      ["/account", "Account", "Profile and password", "account", "settings"],
    ]],
  ];

  return sections.map(([heading, items]) => `
    <section class="more-section">
      <div class="more-section-head">
        <h3>${escapeHtml(heading)}</h3>
        <span class="more-section-note">${items.length} destinations</span>
      </div>
      ${items.map((item) => navItem(...item)).join("")}
    </section>
  `).join("");
}

/** Build the auth layout HTML (port of app/templates/auth_base.html). */
export function authLayout({
  title = "AgentMesh",
  flashes = [],
  error = "",
  body = "",
  staticVersion = "0000000000",
}) {
  const allFlashes = [
    ...(error ? [{ category: "error", message: error }] : []),
    ...(Array.isArray(flashes) ? flashes : []),
  ];
  const flashHtml = allFlashes.length
    ? `<div class="auth-alerts" role="status" aria-live="polite">
        ${allFlashes.map((item) => {
          const cat = item.category === "danger" ? "error" : (item.category || "info");
          return `<div class="auth-alert auth-alert-${escapeHtml(cat)}"${cat !== "info" ? ' role="alert"' : ""}>${escapeHtml(item.message)}</div>`;
        }).join("")}
      </div>`
    : "";

  return `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="color-scheme" content="light dark">
  <meta name="theme-color" content="#F4F5F2">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-title" content="AgentMesh">
  <meta name="apple-mobile-web-app-status-bar-style" content="default">
  <meta name="description" content="Sign in to AgentMesh or set up your account.">
  <title>${escapeHtml(title)} · AgentMesh</title>
  <link rel="icon" type="image/svg+xml" href="/static/favicon.svg">
  <script>
    (function(){try{var t=localStorage.getItem('agentmesh-theme');if(t==='dark'||t==='light')document.documentElement.dataset.theme=t;}catch(e){}})();
  </script>
  <link rel="stylesheet" href="/static/css/app.css?v=${escapeHtml(staticVersion)}">
  <script src="/static/js/app.js?v=${escapeHtml(staticVersion)}" defer></script>
</head>
<body class="auth-body">
  <a class="skip-link" href="#auth-main">Skip to content</a>

  <header class="auth-header">
    <a class="brand" href="/login" aria-label="AgentMesh sign in">
      <span class="brand-mark" aria-hidden="true">
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/><path d="M8.3 11 15.7 7"/><path d="M8.3 13l7.4 4"/><path d="M18 8.5v7"/></svg>
      </span>
      <span class="brand-copy"><strong>AgentMesh</strong></span>
    </a>
    <button type="button" class="icon-btn theme-toggle auth-theme-toggle" data-theme-toggle aria-label="Switch theme" aria-pressed="false" title="Switch theme">
      <svg class="icon" data-icon="moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5Z"/></svg>
      <svg class="icon" data-icon="sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" hidden><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
    </button>
  </header>

  <main id="auth-main" class="auth-main">
    ${flashHtml}
    ${body}
  </main>

  <footer class="auth-footer">
    <a href="/privacy">Privacy</a>
    <a href="/terms">Terms</a>
    <a href="/docs" target="_blank" rel="noreferrer">API docs</a>
    <a href="/agent.md" target="_blank" rel="noreferrer">agent.md</a>
  </footer>

  <div id="toast-root" class="toast-root" aria-live="polite" aria-atomic="true"></div>
</body>
</html>`;
}

/** Build the base layout HTML (port of app/templates/base.html). */
export function baseLayout({
  title = "AgentMesh",
  currentPage = "",
  flashes = [],
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  currentProject = null,
  projectChoices = [],
  activePath = "",
  body = "",
  extraHead = "",
  environment = "production",
  fileTtlDays = 7,
  maxUploadBytes = 2147483648,
  staticVersion = "0000000000",
}) {
  const pfx = projectPrefix || "";
  const secondary = !["dashboard", "mcp", "colab", "ai"].includes(currentPage);
  const moreLinksHtml = renderMoreLinks(pfx, currentPage, activePath);

  const flashHtml = Array.isArray(flashes) && flashes.length
    ? `<div class="toast-stack" role="status" aria-live="polite">
        ${flashes.map((item) => {
          const cat = item.category === "danger" ? "error" : (item.category || "success");
          return `<div class="flash flash-${escapeHtml(cat)}" data-flash>${escapeHtml(item.message)}</div>`;
        }).join("")}
      </div>`
    : "";

  const choices = Array.isArray(projectChoices) ? projectChoices : [];
  const activeProjectId = currentProject?.id || choices.find((c) => c.active)?.id || "";
  const projectName = currentProject?.name || choices.find((c) => c.id === activeProjectId)?.name || activeProjectId || "Select project";

  const projectItemsHtml = choices.length
    ? choices.map((choice) => {
        const isActive = Boolean(choice.active || (activeProjectId && choice.id === activeProjectId));
        return `<form method="post" action="${escapeHtml(pfx)}/projects/${encodeURIComponent(choice.id)}/select" data-project-switch data-project-name="${escapeHtml(choice.name || choice.id)}">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <button type="submit" class="project-option" data-project-option="${escapeHtml(pfx)}/projects/${encodeURIComponent(choice.id)}/select" role="option" aria-selected="${isActive ? "true" : "false"}">
            <span>${escapeHtml(choice.name || choice.id)}</span>
            ${isActive ? icon("check", "icon icon-sm") : `<small>${escapeHtml(choice.id)}</small>`}
          </button>
        </form>`;
      }).join("")
    : `<p>No projects configured.</p>`;

  const navLink = (href, label, key) => {
    const active = currentPage === key;
    return `<a href="${escapeHtml(pfx + href)}" class="${active ? "active" : ""}"${active ? ' aria-current="page"' : ""}>${escapeHtml(label)}</a>`;
  };

  return `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="color-scheme" content="light dark">
  <meta name="theme-color" content="#F4F5F2">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-title" content="AgentMesh">
  <meta name="apple-mobile-web-app-status-bar-style" content="default">
  <meta name="description" content="AgentMesh — manage accounts, integrations and agent connections in one place.">
  <meta name="csrf-token" content="${escapeHtml(csrfToken)}">
  <title>${escapeHtml(title)} · AgentMesh</title>
  <link rel="icon" type="image/svg+xml" href="/static/favicon.svg">
  <script>
    (function(){try{var t=localStorage.getItem('agentmesh-theme');if(t==='dark'||t==='light')document.documentElement.dataset.theme=t;}catch(e){}})();
  </script>
  <link rel="stylesheet" href="/static/css/app.css?v=${escapeHtml(staticVersion)}">
  <script src="/static/js/app.js?v=${escapeHtml(staticVersion)}" defer></script>
  ${extraHead}
</head>
<body>
  <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}" aria-hidden="true">
  <a class="skip-link" href="#main">Skip to content</a>

  <header class="topbar">
    <a class="brand" href="${escapeHtml(pfx || "/")}" aria-label="AgentMesh home">
      <span class="brand-mark" aria-hidden="true">
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/><path d="M8.3 11 15.7 7"/><path d="M8.3 13l7.4 4"/><path d="M18 8.5v7"/></svg>
      </span>
      <span class="brand-copy"><strong>AgentMesh</strong></span>
    </a>
    <div class="project-selector" data-project-selector>
      <button type="button" class="project-chip" data-project-toggle aria-haspopup="listbox" aria-expanded="false" aria-controls="project-menu" aria-label="Switch project" title="Switch project">
        <span class="project-name">${escapeHtml(projectName)}</span>
      </button>
      <div class="project-menu" id="project-menu" data-project-menu role="listbox" aria-label="Switch project" hidden>
        <p>Active project</p>
        ${projectItemsHtml}
        <a href="${escapeHtml(pfx)}/projects" class="project-manage">Manage projects</a>
      </div>
    </div>
    <div class="topbar-actions" role="group" aria-label="Quick actions, theme and account controls">
      <button type="button" class="icon-btn cmd-trigger" data-cmd-open aria-label="Quick jump (Ctrl+K)" title="Quick jump (Ctrl+K)">
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
      </button>
      <button type="button" class="icon-btn theme-toggle" data-theme-toggle aria-label="Switch theme" aria-pressed="false" title="Switch theme">
        <svg class="icon" data-icon="moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5Z"/></svg>
        <svg class="icon" data-icon="sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" hidden><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
      </button>
      <a href="${escapeHtml(pfx)}/account" class="icon-btn account-link" aria-label="Account settings" title="Account settings">
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="8" r="3.5"/><path d="M4.5 20a7.5 7.5 0 0 1 15 0"/></svg>
      </a>
    </div>

    <nav class="desktop-nav" aria-label="Primary">
      ${navLink("/dashboard", "Overview", "dashboard")}
      ${navLink("/mcp", "Connect", "mcp")}
      ${navLink("/colab", "Colab", "colab")}
      ${navLink("/ai", "AI", "ai")}
      ${navLink("/files", "Files", "files")}
      <details class="more-menu" data-menu>
        <summary class="more-trigger" aria-label="More pages" title="More pages">
          More
          <svg class="icon icon-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>
        </summary>
        <div class="more-panel">${moreLinksHtml}</div>
      </details>
    </nav>
  </header>

  ${flashHtml}

  <main id="main" class="page">
    ${body}
  </main>

  <footer class="footer">
    <a href="/privacy">Privacy</a>
    <a href="/terms">Terms</a>
    <a href="/docs" target="_blank" rel="noreferrer">API docs</a>
    <a href="/agent.md" target="_blank" rel="noreferrer">agent.md</a>
  </footer>

  <nav class="bottom-nav" aria-label="Mobile primary">
    <a href="${escapeHtml(pfx)}/dashboard" class="${currentPage === "dashboard" ? "active" : ""}"${currentPage === "dashboard" ? ' aria-current="page"' : ""} aria-label="Overview — workspace health and activity">
      ${icon("home")}
      <span>Overview</span>
    </a>
    <a href="${escapeHtml(pfx)}/mcp" class="${currentPage === "mcp" ? "active" : ""}"${currentPage === "mcp" ? ' aria-current="page"' : ""} aria-label="Connect — MCP links, tools and permissions">
      ${icon("link")}
      <span>Connect</span>
    </a>
    <a href="${escapeHtml(pfx)}/colab" class="${currentPage === "colab" ? "active" : ""}"${currentPage === "colab" ? ' aria-current="page"' : ""} aria-label="Colab — run notebooks and GPU sessions">
      ${icon("sparkles")}
      <span>Colab</span>
    </a>
    <a href="${escapeHtml(pfx)}/ai" class="${currentPage === "ai" ? "active" : ""}"${currentPage === "ai" ? ' aria-current="page"' : ""} aria-label="AI — providers, keys, models and universal MCPs">
      ${icon("server")}
      <span>AI</span>
    </a>
    <details class="more-sheet" data-menu>
      <summary class="more-trigger ${secondary ? "active" : ""}" aria-label="More pages" title="More pages">
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="5" cy="12" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="19" cy="12" r="1.6"/></svg>
        <span>More</span>
      </summary>
      <div class="more-panel" role="dialog" aria-modal="true" aria-labelledby="more-title">
        <div class="sheet-top">
          <div class="sheet-handle" aria-hidden="true"></div>
          <div class="sheet-heading">
            <p class="sheet-eyebrow">Navigation</p>
            <h2 id="more-title">More</h2>
            <p>Everything in ${escapeHtml(projectName)}.</p>
          </div>
          <button type="button" class="icon-btn sheet-close" data-menu-close aria-label="Close navigation">
            <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg>
          </button>
        </div>
        <div class="sheet-scroll">
          ${moreLinksHtml}
        </div>
      </div>
    </details>
  </nav>

  <div id="toast-root" class="toast-root" aria-live="polite" aria-atomic="true"></div>

  <div class="cmd-backdrop" id="cmd-palette" data-cmd-palette hidden role="dialog" aria-modal="true" aria-labelledby="cmd-palette-title">
    <div class="cmd-dialog">
      <div class="cmd-head">
        <svg class="icon cmd-search-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
        <input type="search" id="cmd-palette-title" class="cmd-input" data-cmd-input placeholder="Jump to any page or action…" autocomplete="off" spellcheck="false" aria-label="Jump to any page or action">
        <button type="button" class="cmd-esc" data-cmd-close aria-label="Close quick jump">Esc</button>
      </div>
      <div class="cmd-list" data-cmd-list role="listbox" aria-label="Destinations">
        <p class="cmd-group">Primary</p>
        <a href="${escapeHtml(pfx)}/dashboard" class="cmd-item" data-cmd-item data-keywords="overview dashboard home health status"><span>Overview</span><small>Health &amp; activity</small></a>
        <a href="${escapeHtml(pfx)}/mcp" class="cmd-item" data-cmd-item data-keywords="connect mcp endpoint tools permissions"><span>Connect</span><small>MCP links &amp; toggles</small></a>
        <a href="${escapeHtml(pfx)}/colab" class="cmd-item" data-cmd-item data-keywords="colab runtime gpu session execute notebook"><span>Colab</span><small>Compute &amp; runtimes</small></a>
        <a href="${escapeHtml(pfx)}/ai" class="cmd-item" data-cmd-item data-keywords="ai overview infrastructure gateway"><span>AI Infrastructure</span><small>Overview &amp; metrics</small></a>
        <a href="${escapeHtml(pfx)}/files" class="cmd-item" data-cmd-item data-keywords="files artifacts storage upload tigris"><span>Files</span><small>Project artifacts</small></a>
        <p class="cmd-group">AI management</p>
        <a href="${escapeHtml(pfx)}/ai/providers" class="cmd-item" data-cmd-item data-keywords="providers accounts keys gemini openai anthropic groq openrouter"><span>AI Providers &amp; Accounts</span><small>Keys &amp; rotation</small></a>
        <a href="${escapeHtml(pfx)}/ai/catalog" class="cmd-item" data-cmd-item data-keywords="models catalog discover capabilities"><span>Model Catalog</span><small>Discovered models</small></a>
        <a href="${escapeHtml(pfx)}/ai/profiles" class="cmd-item" data-cmd-item data-keywords="profiles model profile bearer token"><span>Model Profiles</span><small>Routing &amp; tokens</small></a>
        <a href="${escapeHtml(pfx)}/ai/profiles/new" class="cmd-item" data-cmd-item data-keywords="new create profile wizard"><span>Create Model Profile</span><small>5-step wizard</small></a>
        <a href="${escapeHtml(pfx)}/ai/gateway" class="cmd-item" data-cmd-item data-keywords="gateway routing base url api"><span>Gateway &amp; Routing</span><small>API endpoints</small></a>
        <a href="${escapeHtml(pfx)}/ai/analytics" class="cmd-item" data-cmd-item data-keywords="analytics usage latency quota key health"><span>AI Analytics</span><small>Usage &amp; key health</small></a>
        <a href="${escapeHtml(pfx)}/ai/diagnostics" class="cmd-item" data-cmd-item data-keywords="diagnostics test check health"><span>AI Diagnostics</span><small>Live checks</small></a>
        <p class="cmd-group">Workspace &amp; security</p>
        <a href="${escapeHtml(pfx)}/projects" class="cmd-item" data-cmd-item data-keywords="projects workspace switch create"><span>Projects</span><small>Isolated workspaces</small></a>
        <a href="${escapeHtml(pfx)}/connections" class="cmd-item" data-cmd-item data-keywords="connected accounts google github oauth"><span>Connected accounts</span><small>Google &amp; GitHub</small></a>
        <a href="${escapeHtml(pfx)}/token-manager" class="cmd-item" data-cmd-item data-keywords="token manager google refresh access"><span>Token Manager</span><small>OAuth tokens</small></a>
        <a href="${escapeHtml(pfx)}/keys" class="cmd-item" data-cmd-item data-keywords="api keys access keys bearer"><span>Access keys</span><small>Scoped credentials</small></a>
        <a href="${escapeHtml(pfx)}/integrations" class="cmd-item" data-cmd-item data-keywords="integrations toggle enable disable"><span>Integrations</span><small>Service switches</small></a>
        <a href="${escapeHtml(pfx)}/github" class="cmd-item" data-cmd-item data-keywords="github controls tools mcp"><span>GitHub controls</span><small>Repository tools</small></a>
        <a href="${escapeHtml(pfx)}/universal-api" class="cmd-item" data-cmd-item data-keywords="universal api http endpoints"><span>Universal API</span><small>External APIs</small></a>
        <a href="${escapeHtml(pfx)}/packages" class="cmd-item" data-cmd-item data-keywords="packages pip install approval"><span>Packages</span><small>Install plans</small></a>
        <a href="${escapeHtml(pfx)}/developer" class="cmd-item" data-cmd-item data-keywords="developer tools diagnostics addresses"><span>Developer tools</span><small>Addresses &amp; tools</small></a>
        <a href="${escapeHtml(pfx)}/agent-guide" class="cmd-item" data-cmd-item data-keywords="agent guide setup onboarding"><span>Agent guide</span><small>Copy-paste setup</small></a>
        <a href="${escapeHtml(pfx)}/security" class="cmd-item" data-cmd-item data-keywords="security revoke audit"><span>Security</span><small>Review &amp; revoke</small></a>
        <a href="${escapeHtml(pfx)}/account" class="cmd-item" data-cmd-item data-keywords="account password profile settings"><span>Account</span><small>Profile &amp; password</small></a>
        <div class="cmd-empty" data-cmd-empty hidden>No matching pages.</div>
      </div>
    </div>
  </div>
</body>
</html>`;
}
