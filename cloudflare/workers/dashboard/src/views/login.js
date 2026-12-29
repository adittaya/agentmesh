/** Login page (port of app/templates/auth.html mode=login). */

import { authLayout, escapeHtml } from "../templates.js";

export function renderLogin({
  csrfToken = "",
  projectPrefix = "",
  flashes = [],
  error = "",
  next = "",
  staticVersion = "0000000000",
}) {
  const pfx = projectPrefix || "";
  const nextInput = next && next !== "/account"
    ? `<input type="hidden" name="next" value="${escapeHtml(next)}">`
    : "";

  const body = `
    <section class="auth-card">
      <div class="auth-card-head">
        <span class="auth-icon" aria-hidden="true">
          <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 5 6v6c0 5 3.5 8 7 9 3.5-1 7-4 7-9V6l-7-3Z"/><path d="m9.5 12 1.8 1.8 3.7-4"/></svg>
        </span>
        <h1>Welcome back</h1>
        <p class="sub">Sign in to manage your connections.</p>
      </div>

      <div class="auth-card-body">
        <form method="post" action="${escapeHtml(pfx)}/login" class="form mt-3">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          ${nextInput}
          <div class="field">
            <label for="email">Email</label>
            <input id="email" name="email" type="email" class="input" placeholder="you@example.com" autocomplete="username" inputmode="email" autocapitalize="none" spellcheck="false" required>
          </div>
          <div class="field">
            <label for="password">Password</label>
            <div class="password-field">
              <input id="password" name="password" type="password" class="input" placeholder="Your password" autocomplete="current-password" required>
              <button type="button" class="password-toggle" data-password-toggle aria-label="Show password" aria-pressed="false">
                <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.2 12s3.5-6 9.8-6 9.8 6 9.8 6-3.5 6-9.8 6-9.8-6-9.8-6Z"/><circle cx="12" cy="12" r="2.6"/></svg>
              </button>
            </div>
          </div>
          <button type="submit" class="btn btn-primary auth-submit">Sign in</button>
        </form>
        <p class="auth-switch">Need to set up an account? <a href="${escapeHtml(pfx)}/signup">Create one</a></p>
      </div>
    </section>
  `;

  return authLayout({
    title: "Sign in",
    flashes,
    error,
    body,
    staticVersion,
  });
}
