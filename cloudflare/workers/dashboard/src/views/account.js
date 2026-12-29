/** Account page (port of app/routers/accounts.py GET /account). */

import { baseLayout, escapeHtml } from "../templates.js";

export function renderAccount({
  user = null,
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  currentProject = null,
  projectChoices = [],
  flashes = [],
  error = "",
  environment = "production",
  staticVersion = "0000000000",
}) {
  const pfx = projectPrefix || "";
  const errorHtml = error ? `<div class="flash flash-error" role="alert">${escapeHtml(error)}</div>` : "";

  const body = `
    <header class="page-head">
      <div>
        <p class="eyebrow">Settings</p>
        <h1>Account</h1>
        <p class="page-subtitle">Manage your admin profile, password, and active session.</p>
      </div>
      <div class="action-row">
        <form method="post" action="${escapeHtml(pfx)}/logout">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <button type="submit" class="btn btn-danger btn-sm">Sign out</button>
        </form>
      </div>
    </header>
    ${errorHtml}
    <section class="card">
      <div class="card-head">
        <div>
          <h2>Account information</h2>
          <p>Signed-in owner credentials stored in Supabase.</p>
        </div>
      </div>
      <div class="card-body stack">
        <div class="field">
          <span class="field-label">Email</span>
          <div class="copy-field"><code>${user ? escapeHtml(user.email) : "—"}</code></div>
        </div>
        <div class="field">
          <span class="field-label">User ID</span>
          <div class="copy-field"><code>${user ? escapeHtml(user.id) : "—"}</code></div>
        </div>
      </div>
    </section>

    <section class="card">
      <div class="card-head">
        <div>
          <h2>Change password</h2>
          <p>Use at least 8 characters. Existing sessions stay signed in.</p>
        </div>
      </div>
      <div class="card-body">
        <form method="post" action="${escapeHtml(pfx)}/account/password" class="form">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <div class="form-grid">
            <div class="field">
              <label for="new_password">New password</label>
              <input id="new_password" type="password" name="new_password" class="input" minlength="8" autocomplete="new-password" required>
            </div>
            <div class="field">
              <label for="confirm_password">Confirm password</label>
              <input id="confirm_password" type="password" name="confirm_password" class="input" minlength="8" autocomplete="new-password" required>
            </div>
          </div>
          <div class="action-row mt-3">
            <button type="submit" class="btn btn-primary">Update password</button>
          </div>
        </form>
      </div>
    </section>
  `;

  return baseLayout({
    title: "Account",
    currentPage: "account",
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
