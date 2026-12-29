/**
 * Template rendering for the dashboard Worker.
 *
 * Ports the Jinja2 templates from app/templates/ to JavaScript template
 * functions. Each view function receives a context object and returns an
 * HTML string. The output HTML structure, CSS classes and layout match the
 * original templates exactly so the UI/UX is unchanged.
 *
 * Shared context (port of templating.py render()):
 *   request, csrf_token, flashes, environment, file_ttl_days,
 *   max_upload_bytes, current_project, project_choices, project_prefix,
 *   app_name, current_year, static_version
 */

export const APP_NAME = "AgentMesh";
export const CURRENT_YEAR = new Date().getFullYear();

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

/** Build the base layout HTML (port of base.html). */
export function baseLayout({
  title = "AgentMesh",
  currentPage = "",
  flashes = [],
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  currentProject = null,
  projectChoices = [],
  body = "",
  extraHead = "",
  environment = "production",
  fileTtlDays = 7,
  maxUploadBytes = 2147483648,
  staticVersion = "0000000000",
}) {
  const flashHtml = flashes
    .map(
      (f) => `
      <div class="alert alert-${escapeHtml(f.category || "success")}" role="alert">
        ${escapeHtml(f.message)}
      </div>
    `
    )
    .join("");

  const projectSelect = projectChoices.length > 1
    ? `
      <form method="POST" action="${escapeHtml(projectPrefix)}/projects/select" class="d-inline" style="margin-left:1rem;">
        <select name="project_id" onchange="this.form.submit()" class="form-select form-select-sm">
          ${projectChoices
            .map(
              (p) =>
                `<option value="${escapeHtml(p.id)}" ${
                  p.id === (currentProject?.id || "") ? "selected" : ""
                }>${escapeHtml(p.name)}</option>`
            )
            .join("")}
        </select>
        <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
      </form>
    `
    : "";

  return `
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>${escapeHtml(title)} — AgentMesh</title>
  <link rel="stylesheet" href="/static/css/app.css?v=${escapeHtml(staticVersion)}">
  <link rel="icon" href="/static/favicon.svg">
  ${extraHead}
</head>
<body class="dashboard-page ${escapeHtml(currentPage)}">
  <nav class="navbar navbar-expand-lg navbar-dark bg-dark mb-4">
    <div class="container">
      <a class="navbar-brand" href="${escapeHtml(projectPrefix)}/">AgentMesh</a>
      <div class="navbar-nav ms-auto">
        ${projectSelect}
        <a class="nav-link" href="${escapeHtml(projectPrefix)}/dashboard">Dashboard</a>
        <a class="nav-link" href="${escapeHtml(projectPrefix)}/ai">AI</a>
        <a class="nav-link" href="${escapeHtml(projectPrefix)}/colab">Colab</a>
        <a class="nav-link" href="${escapeHtml(projectPrefix)}/keys">Keys</a>
        <a class="nav-link" href="${escapeHtml(projectPrefix)}/mcp">MCP</a>
        <a class="nav-link" href="${escapeHtml(projectPrefix)}/files">Files</a>
        <a class="nav-link" href="${escapeHtml(projectPrefix)}/connections">Connections</a>
        <a class="nav-link" href="${escapeHtml(projectPrefix)}/projects">Projects</a>
        <a class="nav-link" href="${escapeHtml(projectPrefix)}/integrations">Integrations</a>
        <a class="nav-link" href="${escapeHtml(projectPrefix)}/account">Account</a>
        <form method="POST" action="${escapeHtml(projectPrefix)}/logout" class="d-inline" style="margin-left:1rem;">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <button type="submit" class="btn btn-sm btn-outline-light">Sign out</button>
        </form>
      </div>
    </div>
  </nav>

  <div class="container">
    ${flashHtml}
    ${body}
  </div>

  <script src="/static/js/app.js?v=${escapeHtml(staticVersion)}"></script>
</body>
</html>
`;
}
