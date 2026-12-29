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
  const agentPrompt = `AgentMesh agent setup for project "${projectId}".

Connection URL: ${mcpUrl}
Access key: ${activeKey ? `${keyPlaceholder} (active key "${activeKey.name || "API key"}" — paste the secret saved when you created it, or create a new one at ${keysUrl})` : `none — create one at ${keysUrl}`}

To connect an agent:
1. Send Authorization: Bearer <YOUR_KEY> to ${mcpUrl}
2. Or pass ?token=<YOUR_KEY> on ${mcpUrl}?token=<YOUR_KEY>
3. For AI gateway requests, set base URL to ${baseUrl}/v1`;

  const agentMdPath = `${projectPrefix}/agent.md`;

  const body = `
    <header class="page-head">
      <div>
        <p class="eyebrow">Agent &amp; API</p>
        <h1>Agent setup</h1>
        <p class="page-subtitle">Connect any MCP-capable coding agent to project <code>${escapeHtml(projectId)}</code>.</p>
      </div>
      <div class="action-row">
        <a class="btn btn-sm" href="${escapeHtml(projectPrefix)}/keys">Access keys</a>
        <a class="btn btn-sm btn-ghost" href="${escapeHtml(projectPrefix)}/mcp">MCP endpoints</a>
      </div>
    </header>

    <section class="card" aria-label="MCP connection">
      <div class="card-head"><div><h2>Path 1 · Connection link</h2><p>One URL for agents that accept a connection string</p></div></div>
      <div class="card-body">
        ${activeKey ? `
        <div class="copy-field"><code>${escapeHtml(`${mcpUrl}?token=YOUR_KEY`)}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(`${mcpUrl}?token=YOUR_KEY`)}">Copy</button></div>
        <div class="list-actions mt-3">
          <a class="btn btn-sm" href="${escapeHtml(projectPrefix)}/keys">Create or copy key</a>
          <a class="btn btn-sm btn-ghost" href="${escapeHtml(projectPrefix)}/mcp">Manage connections</a>
        </div>
        <p class="hint mt-2">Active key: <strong>${escapeHtml(activeKey.name || "API key")}</strong> (<code>${escapeHtml(activeKey.prefix || "sc_…")}</code>). Full secrets are shown once at creation time for security; replace <code>YOUR_KEY</code> with your saved secret.</p>
        ` : `
        <p class="hint">No access key yet. <a href="${escapeHtml(projectPrefix)}/keys">Create an access key</a> to get a connection link.</p>
        `}
      </div>
    </section>

    <section class="card">
      <div class="card-head"><div><h2>Path 2 · Agent prompt</h2><p>Alternative to the connection link — paste into a new agent session</p></div>
      <button type="button" class="btn btn-sm" data-copy="${escapeHtml(agentPrompt)}">Copy</button>
      </div>
      <div class="card-body">
        <pre class="code-block large">${escapeHtml(agentPrompt)}</pre>
        <p class="hint mt-2">Replace <code>YOUR_KEY</code> with your active bearer secret before pasting.</p>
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
          <p class="hint mt-3">Public MCP URLs such as <code>${escapeHtml(baseUrl)}/MCP</code> require a valid access key via <code>Authorization: Bearer YOUR_KEY</code> or <code>?token=YOUR_KEY</code>.</p>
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
Authentication: Bearer token (access key)

To connect an agent:
1. Create an access key at ${baseUrl}${projectPrefix}/keys
2. Use ${baseUrl}${projectPrefix}/MCP?token=YOUR_KEY as the connection URL
3. Or send Authorization: Bearer YOUR_KEY to ${baseUrl}${projectPrefix}/MCP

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
