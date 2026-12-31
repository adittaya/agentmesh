/** Agent guide page (port of app/routers/dashboard.py GET /agent-guide). */

import { baseLayout, escapeHtml } from "../templates.js";
import { sbSelect } from "../supabase.js";

export async function renderAgentGuide({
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
  let keys = [];
  try {
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "api_keys", {
      select: "id,name,prefix,scopes,expires_at,revoked_at",
      filters: { project_id: `eq.${projectId}`, revoked_at: "is.null" },
      order: "created_at.desc",
    });
    const now = new Date().toISOString();
    keys = (Array.isArray(rows) ? rows : []).filter(
      (k) => !k.expires_at || k.expires_at > now
    );
  } catch (_) {}

  const activeKey = keys[0];
  const keyPlaceholder = activeKey ? `${activeKey.prefix || "sc_"}...YOUR_KEY` : "YOUR_KEY";
  const mcpUrl = `${baseUrl}${projectPrefix}/MCP`;
  const keysUrl = `${baseUrl}${projectPrefix}/keys`;
  const profilesUrl = `${baseUrl}${projectPrefix}/ai/profiles`;
  const agentPrompt = `AgentMesh agent setup for project "${projectId}".

Path 1 — Public MCP (no access key required):
Connection URL: ${mcpUrl}
Public MCP endpoints such as /MCP, /Collab/MCP and /Drive/MCP are public and need no bearer token.

Path 2 — AI infrastructure (access key required):
Each AI profile provides its own base URL at /p/${projectId}/{profile-slug}/v1.
Open ${profilesUrl} to copy a profile base URL and mint a bearer token, then send Authorization: Bearer <YOUR_KEY> to that profile base URL.

Generated: ${new Date().toISOString()}`;

  const agentMdPath = `${projectPrefix}/agent.md`;

  const body = `
    <header class="page-head">
      <div>
        <p class="eyebrow">Agent &amp; API</p>
        <h1>Agent setup</h1>
        <p class="page-subtitle">Connect agents to project <code>${escapeHtml(projectId)}</code>. MCP is public; AI infrastructure uses bearer tokens per profile.</p>
      </div>
      <div class="action-row">
        <a class="btn btn-sm" href="${escapeHtml(projectPrefix)}/mcp">MCP endpoints (public)</a>
        <a class="btn btn-sm btn-ghost" href="${escapeHtml(projectPrefix)}/keys">Access keys (AI infra)</a>
        <a class="btn btn-sm btn-ghost" href="${escapeHtml(projectPrefix)}/ai/profiles">AI profiles</a>
      </div>
    </header>

    <section class="card" aria-label="MCP connection">
      <div class="card-head"><div><h2>Path 1 · Public MCP connection (no key)</h2><p>One URL for MCP-capable agents. No bearer token required.</p></div></div>
      <div class="card-body">
        <div class="copy-field"><code>${escapeHtml(mcpUrl)}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(mcpUrl)}">Copy</button></div>
        <div class="list-actions mt-3">
          <a class="btn btn-sm btn-ghost" href="${escapeHtml(projectPrefix)}/mcp">Manage connections</a>
        </div>
        <p class="hint mt-2">Public MCP endpoints such as <code>/MCP</code>, <code>/Collab/MCP</code> and <code>/Drive/MCP</code> require no access key. They run with the project's connected Google account.</p>
      </div>
    </section>

    <section class="card" aria-label="AI infrastructure">
      <div class="card-head"><div><h2>Path 2 · AI infrastructure (access key)</h2><p>Each AI profile provides its own base URL; tokens authenticate against it.</p></div></div>
      <div class="card-body">
        <p class="hint">Open <a href="${escapeHtml(projectPrefix)}/ai/profiles">AI profiles</a> to copy a profile base URL (form <code>/p/${escapeHtml(projectId)}/{profile-slug}/v1</code>) and mint a bearer token.</p>
        ${activeKey ? `
        <div class="copy-field"><code>${escapeHtml(`${baseUrl}${projectPrefix}/p/{profile-slug}/v1`)}</code><span class="hint"> — replace <code>{profile-slug}</code> from AI profiles</span></div>
        <p class="hint mt-2">Active key: <strong>${escapeHtml(activeKey.name || "API key")}</strong> (<code>${escapeHtml(activeKey.prefix || "sc_…")}</code>). Send <code>Authorization: Bearer YOUR_KEY</code> to your profile base URL, replacing <code>YOUR_KEY</code> with your saved secret.</p>
        ` : `
        <p class="hint">No access key yet. <a href="${escapeHtml(projectPrefix)}/keys">Create an access key</a> to authenticate AI infrastructure requests.</p>
        `}
      </div>
    </section>

    <section class="card" aria-label="Agent prompt">
      <div class="card-head"><div><h2>Agent prompt</h2><p>Paste into a new agent session as an alternative setup.</p></div>
      <button type="button" class="btn btn-sm" data-copy="${escapeHtml(agentPrompt)}">Copy</button>
      </div>
      <div class="card-body">
        <pre class="code-block large">${escapeHtml(agentPrompt)}</pre>
        <p class="hint mt-2">MCP is public (no key). For AI infrastructure, replace <code>YOUR_KEY</code> with your active bearer secret before pasting.</p>
      </div>
    </section>

    <section class="card">
      <details class="panel panel--full">
        <summary>More for agents</summary>
        <div class="details-body">
          <div class="list-actions">
            <a class="btn btn-sm" href="${escapeHtml(agentMdPath)}" target="_blank" rel="noreferrer">agent.md</a>
            <a class="btn btn-sm btn-ghost" href="/docs" target="_blank" rel="noreferrer">API docs</a>
            <a class="btn btn-sm btn-ghost" href="${escapeHtml(projectPrefix)}/developer">Developer tools</a>
          </div>
          <p class="hint mt-3">Public MCP URLs such as <code>${escapeHtml(baseUrl)}/MCP</code> require no access key. Bearer tokens are for AI infrastructure profile base URLs only.</p>
        </div>
      </details>
    </section>
  `;

  return baseLayout({
    title: "Agent setup",
    currentPage: "guide",
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix,
    currentProject,
    projectChoices,
    body,
    environment,
    staticVersion,
  });
}

export function renderAgentMd({ baseUrl, projectPrefix, token = null }) {
  const text = `# AgentMesh Agent Manifest

Endpoint: ${baseUrl}${projectPrefix}/MCP
Authentication: none (public MCP)

To connect an MCP agent:
1. Use ${baseUrl}${projectPrefix}/MCP as the connection URL — no bearer token required.
2. Public MCP endpoints such as /MCP, /Collab/MCP and /Drive/MCP run with the project's connected Google account.

AI infrastructure (bearer token):
1. Each AI profile provides its own base URL at /p/${projectPrefix.replace(/^\/+/, "")}/{profile-slug}/v1.
2. Open ${baseUrl}${projectPrefix}/ai/profiles to copy a profile base URL and mint a bearer token.
3. Send Authorization: Bearer YOUR_KEY to the profile base URL.

Generated: ${new Date().toISOString()}
`;
  return new Response(text, {
    status: 200,
    headers: {
      "content-type": "text/markdown; charset=utf-8",
      "cache-control": "no-store",
      "referrer-policy": "no-referrer",
      "x-robots-tag": "noindex, nofollow",
    },
  });
}
