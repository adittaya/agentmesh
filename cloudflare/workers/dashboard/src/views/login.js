/** Login page (port of app/templates/auth.html mode=login). */

import { baseLayout, timeago, escapeHtml } from "../templates.js";

export function renderLogin({
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  flashes = [],
  error = "",
  next = "",
  environment = "production",
  currentYear = new Date().getFullYear(),
  staticVersion = "0000000000",
}) {
  const nextInput = next ? `<input type="hidden" name="next" value="${escapeHtml(next)}">` : "";
  const errorHtml = error
    ? `<div class="alert alert-danger" role="alert">${escapeHtml(error)}</div>`
    : "";

  const body = `
    ${errorHtml}
    <div class="row justify-content-center">
      <div class="col-md-6 col-lg-4">
        <div class="card">
          <div class="card-header">Sign in</div>
          <div class="card-body">
            <form method="POST" action="${escapeHtml(projectPrefix)}/login">
              ${nextInput}
              <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
              <div class="mb-3">
                <label class="form-label">Email</label>
                <input type="email" name="email" class="form-control" required>
              </div>
              <div class="mb-3">
                <label class="form-label">Password</label>
                <input type="password" name="password" class="form-control" required>
              </div>
              <button type="submit" class="btn btn-primary w-100">Sign in</button>
            </form>
            <hr class="my-3">
            <p class="text-center small">Don't have an account? <a href="${escapeHtml(projectPrefix)}/signup">Create one</a></p>
          </div>
        </div>
      </div>
    </div>
  `;

  return baseLayout({
    title: "Sign in",
    currentPage: "account",
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix,
    body,
    environment,
    staticVersion,
  });
}
