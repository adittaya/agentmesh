/** Signup page (port of app/templates/auth.html mode=signup). */

import { baseLayout, escapeHtml } from "../templates.js";

export function renderSignup({
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  flashes = [],
  error = "",
  environment = "production",
  staticVersion = "0000000000",
}) {
  const errorHtml = error
    ? `<div class="alert alert-danger" role="alert">${escapeHtml(error)}</div>`
    : "";

  const body = `
    ${errorHtml}
    <div class="row justify-content-center">
      <div class="col-md-6 col-lg-4">
        <div class="card">
          <div class="card-header">Create account</div>
          <div class="card-body">
            <form method="POST" action="${escapeHtml(projectPrefix)}/signup">
              <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
              <div class="mb-3">
                <label class="form-label">Email</label>
                <input type="email" name="email" class="form-control" required>
              </div>
              <div class="mb-3">
                <label class="form-label">Password</label>
                <input type="password" name="password" class="form-control" required>
              </div>
              <div class="mb-3">
                <label class="form-label">Confirm password</label>
                <input type="password" name="confirm_password" class="form-control" required>
              </div>
              <button type="submit" class="btn btn-primary w-100">Create account</button>
            </form>
            <hr class="my-3">
            <p class="text-center small">Already have an account? <a href="${escapeHtml(projectPrefix)}/login">Sign in</a></p>
          </div>
        </div>
      </div>
    </div>
  `;

  return baseLayout({
    title: "Create account",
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
