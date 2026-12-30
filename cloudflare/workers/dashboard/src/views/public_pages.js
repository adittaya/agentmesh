/** Public marketing, privacy and terms pages for Google OAuth verification. */

import { escapeHtml } from "../templates.js";

export const SUPPORT_EMAIL = "aditya767376383773@outlook.com";
export const PRIVACY_UPDATED = "December 30, 2026";

function publicLayout({ title, description, body, staticVersion = "0000000000" }) {
  return `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="color-scheme" content="light dark">
  <meta name="theme-color" content="#F4F5F2">
  <meta name="description" content="${escapeHtml(description)}">
  <title>${escapeHtml(title)} · AgentMesh</title>
  <link rel="icon" type="image/svg+xml" href="/static/favicon.svg">
  <script>
    (function(){try{var t=localStorage.getItem('agentmesh-theme');if(t==='dark'||t==='light')document.documentElement.dataset.theme=t;}catch(e){}})();
  </script>
  <link rel="stylesheet" href="/static/css/app.css?v=${escapeHtml(staticVersion)}">
  <script src="/static/js/app.js?v=${escapeHtml(staticVersion)}" defer></script>
</head>
<body class="auth-body public-body">
  <a class="skip-link" href="#public-main">Skip to content</a>
  <header class="auth-header">
    <a class="brand" href="/" aria-label="AgentMesh home">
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

  <main id="public-main" class="auth-main">
    ${body}
  </main>

  <footer class="auth-footer public-footer">
    <a href="/">Home</a>
    <a href="/privacy">Privacy Policy</a>
    <a href="/terms">Terms of Service</a>
    <a href="/docs">API docs</a>
    <a href="/login">Sign in</a>
  </footer>

  <div id="toast-root" class="toast-root" aria-live="polite" aria-atomic="true"></div>
</body>
</html>`;
}

export function renderPublicHome({ staticVersion = "0000000000" } = {}) {
  const body = `
    <article class="auth-card public-doc public-home">
      <div class="auth-card-head">
        <span class="auth-icon" aria-hidden="true">
          <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/><path d="M8.3 11 15.7 7"/><path d="M8.3 13l7.4 4"/><path d="M18 8.5v7"/></svg>
        </span>
        <h1>AgentMesh</h1>
        <p class="sub">A self-hosted workspace that connects AI agents to Google Colab, Google Drive, GitHub, and AI model providers.</p>
      </div>
      <div class="auth-card-body">
        <p>AgentMesh runs on Cloudflare Workers and Supabase and exposes Model Context Protocol (MCP) and OpenAI-compatible endpoints. It lets an owner connect their own Google account, run code on Google Colab, work with Google Drive files, and route AI requests through providers they configure.</p>

        <h2>What AgentMesh does</h2>
        <ul>
          <li><strong>Google Colab:</strong> creates and manages Colab runtimes and runs notebook-style tool calls through Google's Colab API and MCP endpoint.</li>
          <li><strong>Google Drive:</strong> connects to Google's Drive MCP server to search, read, and work with files the account authorizes.</li>
          <li><strong>GitHub:</strong> proxies repository, issue, and release tools using a personal access token supplied by the owner.</li>
          <li><strong>AI gateway:</strong> routes chat and completion requests to AI providers configured by the owner, with encrypted credentials and per-project isolation.</li>
        </ul>

        <h2>How Google account data is used</h2>
        <p>When you connect a Google account, AgentMesh requests your email address, Colab access, read-only Drive access, and access to Drive files you open or create with AgentMesh. The OAuth tokens are encrypted on the server and used only to perform the actions you request from AgentMesh. AgentMesh does not sell Google user data or use it for advertising. See our <a href="/privacy">Privacy Policy</a> for full details, including the Google API Services User Data Policy Limited Use statement.</p>

        <h2>Get started</h2>
        <p>AgentMesh is an owner-operated deployment. Sign in with the account created for this deployment to manage connected accounts, API keys, and AI providers.</p>
        <p class="public-actions">
          <a class="btn btn-primary" href="/login">Sign in to AgentMesh</a>
          <a class="btn btn-ghost" href="/privacy">Privacy Policy</a>
          <a class="btn btn-ghost" href="/terms">Terms of Service</a>
        </p>
        <p class="hint">Contact: <a href="mailto:${escapeHtml(SUPPORT_EMAIL)}">${escapeHtml(SUPPORT_EMAIL)}</a></p>
      </div>
    </article>
  `;
  return publicLayout({
    title: "AgentMesh — AI agent workspace for Colab, Drive, GitHub, and AI models",
    description: "AgentMesh connects AI agents to Google Colab, Google Drive, GitHub, and AI model providers through MCP and an OpenAI-compatible gateway.",
    body,
    staticVersion,
  });
}

export function renderPrivacyPolicy({ staticVersion = "0000000000" } = {}) {
  const body = `
    <article class="auth-card public-doc">
      <div class="auth-card-head">
        <h1>Privacy Policy</h1>
        <p class="sub">Last updated: ${escapeHtml(PRIVACY_UPDATED)}</p>
      </div>
      <div class="auth-card-body">
        <p>This Privacy Policy explains how AgentMesh ("AgentMesh", "we", "us") accesses, uses, stores, and protects information when you use this website and its connected tools. AgentMesh is a self-hosted deployment operated by its owner. Contact us at <a href="mailto:${escapeHtml(SUPPORT_EMAIL)}">${escapeHtml(SUPPORT_EMAIL)}</a>.</p>

        <h2>1. Information we collect</h2>
        <ul>
          <li><strong>Account information:</strong> the email address and password hash you create for this AgentMesh deployment.</li>
          <li><strong>Google user data:</strong> when you connect a Google account, we receive your Google account email address, OAuth access and refresh tokens, and the scopes you grant. Depending on the scopes granted, this includes Google Colab runtime access and Google Drive files you authorize, including read-only access and files you open or create with AgentMesh through Google's Drive MCP server.</li>
          <li><strong>Configuration and usage data:</strong> project settings, connected-account labels, API keys, AI provider configuration, and operational logs needed to run and secure the service. Logs do not include OAuth client secrets or access tokens.</li>
          <li><strong>Content you submit:</strong> files, prompts, tool calls, and other content you send through AgentMesh or its API endpoints.</li>
        </ul>

        <h2>2. How we use information</h2>
        <ul>
          <li>To authenticate you and maintain your session.</li>
          <li>To perform the actions you request, such as creating or managing Colab runtimes, reading or working with Drive files, and calling GitHub or AI provider endpoints you configure.</li>
          <li>To operate, secure, troubleshoot, and improve the deployment.</li>
          <li>To comply with legal obligations and enforce our Terms of Service.</li>
        </ul>
        <p>We do not sell your information. We do not use Google user data for advertising, and we do not use Google user data to train generalized AI models. We do not allow humans to read Google user data unless you explicitly request it, it is necessary for security or abuse investigation, or the law requires it.</p>

        <h2>3. Google API Services User Data Policy</h2>
        <p>AgentMesh's use and transfer to any other app of information received from Google APIs will adhere to the <a href="https://developers.google.com/terms/api-services-user-data-policy" rel="noreferrer" target="_blank">Google API Services User Data Policy</a>, including the Limited Use requirements.</p>
        <p>Google user data is used only to provide or improve user-facing features that are visible and requested by you. It is not transferred to third parties except as necessary to provide those features, to comply with applicable law, or as part of a merger or acquisition subject to this policy. It is not used for serving advertisements.</p>

        <h2>4. How information is stored and protected</h2>
        <p>AgentMesh runs on Cloudflare Workers and stores application data in Supabase. OAuth client credentials are stored in Cloudflare Worker secrets. Refresh tokens, access tokens, and AI provider credentials are encrypted at rest using Fernet encryption with a server-side key stored in Cloudflare Worker secrets. Passwords are stored as salted PBKDF2 hashes. Access to the deployment is protected by an owner login, and administrative routes require an authenticated session and CSRF protection.</p>

        <h2>5. When information is shared</h2>
        <ul>
          <li><strong>Google:</strong> we send requests to Google APIs only as needed to perform the actions you request.</li>
          <li><strong>Infrastructure providers:</strong> Cloudflare provides compute and hosting, and Supabase provides database and storage services for this deployment.</li>
          <li><strong>AI providers you configure:</strong> if you configure an AI model provider and ask an agent to process Google data or other content, the relevant request may be sent to that provider at your direction. You choose which providers to configure.</li>
          <li><strong>Legal and safety:</strong> we may disclose information if required by law or if necessary to protect rights, safety, and security.</li>
        </ul>
        <p>We do not share Google user data with third parties for advertising or sell it.</p>

        <h2>6. Retention and deletion</h2>
        <p>We keep information for as long as your account and connected integrations remain active. You can disconnect a Google account from the Connected accounts page, which removes its stored connection from AgentMesh; you should also revoke AgentMesh's access in your Google Account permissions. To request deletion of your account or other data, email <a href="mailto:${escapeHtml(SUPPORT_EMAIL)}">${escapeHtml(SUPPORT_EMAIL)}</a>. We will delete the requested data within 30 days, except where we must retain it for legal or security reasons.</p>

        <h2>7. Cookies and sessions</h2>
        <p>AgentMesh uses an encrypted session cookie to keep you signed in. We do not use advertising cookies or third-party tracking cookies.</p>

        <h2>8. Security</h2>
        <p>We use reasonable administrative, technical, and physical safeguards designed to protect information. No method of transmission or storage is completely secure, so we cannot guarantee absolute security. If you believe your account or credentials have been compromised, contact us immediately.</p>

        <h2>9. Children's privacy</h2>
        <p>AgentMesh is not directed to children under 13, and we do not knowingly collect personal information from children.</p>

        <h2>10. Changes to this policy</h2>
        <p>We may update this Privacy Policy from time to time. We will post the updated policy on this page and change the "Last updated" date. Continued use of AgentMesh after an update means you accept the updated policy.</p>

        <h2>11. Contact</h2>
        <p>Questions or requests about this Privacy Policy can be sent to <a href="mailto:${escapeHtml(SUPPORT_EMAIL)}">${escapeHtml(SUPPORT_EMAIL)}</a>.</p>
      </div>
    </article>
  `;
  return publicLayout({
    title: "Privacy Policy",
    description: "AgentMesh Privacy Policy, including how Google user data is accessed, used, stored, and protected.",
    body,
    staticVersion,
  });
}

export function renderTermsOfService({ staticVersion = "0000000000" } = {}) {
  const body = `
    <article class="auth-card public-doc">
      <div class="auth-card-head">
        <h1>Terms of Service</h1>
        <p class="sub">Last updated: ${escapeHtml(PRIVACY_UPDATED)}</p>
      </div>
      <div class="auth-card-body">
        <p>These Terms of Service ("Terms") govern your access to and use of AgentMesh (the "Service"). By using the Service, you agree to these Terms. If you do not agree, do not use the Service. Contact: <a href="mailto:${escapeHtml(SUPPORT_EMAIL)}">${escapeHtml(SUPPORT_EMAIL)}</a>.</p>

        <h2>1. The Service</h2>
        <p>AgentMesh is a self-hosted workspace that connects AI agents and clients to third-party services such as Google Colab, Google Drive, GitHub, and AI model providers through MCP and API endpoints. You are responsible for the accounts, credentials, and third-party services you connect.</p>

        <h2>2. Account security</h2>
        <p>You are responsible for maintaining the confidentiality of your login credentials, API keys, and connected accounts, and for all activity that occurs under your account. Notify us promptly if you believe your account has been compromised.</p>

        <h2>3. Third-party services</h2>
        <p>The Service interacts with third-party services, including Google APIs. Your use of those services is subject to their own terms and policies, including Google's API Terms of Service and Google API Services User Data Policy. AgentMesh does not control and is not responsible for third-party services, their availability, or their content.</p>

        <h2>4. Acceptable use</h2>
        <p>You agree not to use the Service to violate any law, infringe any rights, transmit malicious code, attempt to gain unauthorized access, interfere with the Service or other users, or use Google user data in a way that violates Google's policies or the Limited Use requirements. You must only connect accounts you are authorized to use.</p>

        <h2>5. Your content and credentials</h2>
        <p>You retain ownership of content you submit to the Service and of your third-party accounts. You grant us the limited permission needed to process that content and use those credentials solely to operate the Service for you. We handle Google user data as described in our <a href="/privacy">Privacy Policy</a>.</p>

        <h2>6. Availability and changes</h2>
        <p>The Service is provided on an "as is" and "as available" basis. We may modify, suspend, or discontinue features at any time. We do not guarantee that the Service will be uninterrupted, error-free, or secure.</p>

        <h2>7. Disclaimers and limitation of liability</h2>
        <p>To the maximum extent permitted by law, AgentMesh and its operator disclaim all warranties, express or implied, including warranties of merchantability, fitness for a particular purpose, and non-infringement. To the maximum extent permitted by law, we will not be liable for any indirect, incidental, special, consequential, or punitive damages, or for any loss of data, profits, or goodwill, arising from your use of the Service.</p>

        <h2>8. Termination</h2>
        <p>You may stop using the Service at any time and disconnect your connected accounts. We may suspend or terminate access if you violate these Terms or if necessary to protect the Service or others.</p>

        <h2>9. Changes to these Terms</h2>
        <p>We may update these Terms from time to time. We will post the updated Terms on this page and change the "Last updated" date. Continued use of the Service after an update means you accept the updated Terms.</p>

        <h2>10. Contact</h2>
        <p>Questions about these Terms can be sent to <a href="mailto:${escapeHtml(SUPPORT_EMAIL)}">${escapeHtml(SUPPORT_EMAIL)}</a>.</p>
      </div>
    </article>
  `;
  return publicLayout({
    title: "Terms of Service",
    description: "AgentMesh Terms of Service for using the workspace and connected integrations.",
    body,
    staticVersion,
  });
}
