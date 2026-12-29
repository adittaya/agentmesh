/** Account page (port of app/routers/accounts.py GET /account). */

import { baseLayout, escapeHtml } from "../templates.js";

export function renderAccount({
  user = null,
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  flashes = [],
  error = "",
  environment = "production",
  staticVersion = "0000000000",
}) {
  const errorHtml = error ? `<div class="alert alert-danger" role="alert">${escapeHtml(error)}</div>` : "";

  const body = `
    ${errorHtml}
    <h2>Account</h2>
    <div class="card mb-4">
      <div class="card-body">
        <h5 class="card-title">Account Information</h5>
        <p><strong>Email:</strong> ${user ? escapeHtml(user.email) : "—"}</p>
        <p><strong>ID:</strong> ${user ? escapeHtml(user.id) : "—"}</p>
      </div>
    </div>

    <h3>Change Password</h3>
    <form method="POST" action="${projectPrefix}/account/password">
      <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
      <div class="mb-3">
        <label class="form-label">New Password</label>
        <input type="password" name="new_password" class="form-control" required>
      </div>
      <div class="mb-3">
        <label class="form-label">Confirm Password</label>
        <input type="password" name="confirm_password" class="form-control" required>
      </div>
      <button type="submit" class="btn btn-primary">Update Password</button>
    </form>
  `;

  return baseLayout({
    title: "Account",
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
