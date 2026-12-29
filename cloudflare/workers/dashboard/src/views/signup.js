/** Signup page (port of app/templates/auth.html mode=signup). */

import { authLayout, escapeHtml } from "../templates.js";

export function renderSignup({
  csrfToken = "",
  projectPrefix = "",
  flashes = [],
  error = "",
  staticVersion = "0000000000",
}) {
  const pfx = projectPrefix || "";

  const body = `
    <section class="auth-card">
      <div class="auth-card-head">
        <span class="auth-icon" aria-hidden="true">
          <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 5 6v6c0 5 3.5 8 7 9 3.5-1 7-4 7-9V6l-7-3Z"/><path d="m9.5 12 1.8 1.8 3.7-4"/></svg>
        </span>
        <h1>Create your account</h1>
        <p class="sub">A one-time setup. You'll be the only admin.</p>
      </div>

      <div class="auth-card-body">
        <p class="hint" id="signup-hint">Only one account can be created here. After this, sign in with the same email.</p>
        <form method="post" action="${escapeHtml(pfx)}/signup" class="form mt-3" aria-describedby="signup-hint">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <div class="field">
            <label for="email">Email</label>
            <input id="email" name="email" type="email" class="input" placeholder="you@example.com" autocomplete="username" inputmode="email" autocapitalize="none" spellcheck="false" required>
          </div>
          <div class="field">
            <label for="password">Password</label>
            <div class="password-field">
              <input id="password" name="password" type="password" class="input" minlength="8" placeholder="At least 8 characters" autocomplete="new-password" required>
              <button type="button" class="password-toggle" data-password-toggle aria-label="Show password" aria-pressed="false">
                <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.2 12s3.5-6 9.8-6 9.8 6 9.8 6-3.5 6-9.8 6-9.8-6-9.8-6Z"/><circle cx="12" cy="12" r="2.6"/></svg>
              </button>
            </div>
          </div>
          <div class="field">
            <label for="confirm_password">Confirm password</label>
            <div class="password-field">
              <input id="confirm_password" name="confirm_password" type="password" class="input" minlength="8" placeholder="Repeat password" autocomplete="new-password" required>
              <button type="button" class="password-toggle" data-password-toggle aria-label="Show password" aria-pressed="false">
                <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.2 12s3.5-6 9.8-6 9.8 6 9.8 6-3.5 6-9.8 6-9.8-6-9.8-6Z"/><circle cx="12" cy="12" r="2.6"/></svg>
              </button>
            </div>
          </div>
          <button type="submit" class="btn btn-primary auth-submit">Create account</button>
        </form>
        <p class="auth-switch">Already set up? <a href="${escapeHtml(pfx)}/login">Sign in</a></p>
      </div>
    </section>
  `;

  return authLayout({
    title: "Create account",
    flashes,
    error,
    body,
    staticVersion,
  });
}
