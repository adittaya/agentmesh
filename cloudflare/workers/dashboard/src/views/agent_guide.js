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
  flashes = [],
  environment = "production",
  staticVersion = "0000000000",
}) {
  let keys = [];
  try {
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "api_keys", {
      select: "*",
      filters: { project_id: `eq.${projectId}`, revoked_at: "is.null" },
      order: "created_at.desc",
    });
    const now = new Date().toISOString();
    keys = (Array.isArray(rows) ? rows : []).filter(
      (k) => !k.expires_at || k.expires_at > now
    );
  } catch (_) {}

  const activeKey = keys[0];
  const agentPrompt = `AgentMesh agent setup for project "${escapeHtml(projectId)}".

Connection URL: ${baseUrl}${projectPrefix}/MCP
Access key: ${activeKey ? `sc_...${activeKey.id.slice(-8)}` : "none - create one at ${baseUrl}${projectPrefix}/keys"}

To connect an agent, use the MCP endpoint above with your access key as a Bearer token, or use the connection link from your active key.
`;

  const agentMdPath = `${projectPrefix}/agent.md`;

  const body = `
    <section class="card" aria-label="MCP connection">
      <div class="card-head"><div><h2>Path 1 · Connection link</h2><p>One URL for agents that accept a connection string</p></div></div>
      <div class="card-body">
        ${activeKey ? `
        <div class="copy-field"><code>${escapeHtml(`${baseUrl}${projectPrefix}/MCP?token=${activeKey.id}`)}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(`${baseUrl}${projectPrefix}/MCP?token=${activeKey.id}`)}">Copy</button></div>
        <div class="list-actions mt-3">
          <a class="btn btn-sm" href="${escapeHtml(`${baseUrl}${projectPrefix}/MCP?token=${activeKey.id}`)}" target="_blank" rel="noreferrer">Open connection</a>
          <a class="btn btn-sm btn-ghost" href="${projectPrefix}/mcp">Manage connections</a>
        </div>
        <p class="hint mt-2">Anyone with this link can use it until the key expires or is revoked. The key is already in the URL, so do not send an Authorization header.</p>
        ` : `
        <p class="hint">No access key yet. <a href="${projectPrefix}/keys">Create an access key</a> to get a connection link.</p>
        `}
      </div>
    </section>

    <section class="card">
      <div class="card-head"><div><h2>Path 2 · Agent prompt</h2><p>Alternative to the connection link — paste into a new agent session</p></div>
      <button type="button" class="btn btn-sm" data-copy="Agent prompt">Copy</button>
      </div>
      <div class="card-body">
        <pre class="code-block large">${escapeHtml(agentPrompt)}</pre>
        <p class="hint mt-2">This text contains a live key, so treat it like a password.</p>
      </div>
    </section>

    <section class="card">
      <details class="panel panel--full">
        <summary>More for agents</summary>
        <div class="details-body">
          <div class="list-actions">
            <a class="btn btn-sm" href="${escapeHtml(agentMdPath)}" target="_blank" rel="noreferrer">agent.md</a>
            <a class="btn btn-sm btn-ghost" href="/docs" target="_blank" rel="noreferrer">API docs</a>
            <a class="btn btn-sm btn-ghost" href="${projectPrefix}/developer">Developer tools</a>
          </div>
          <p class="hint mt-3">Public MCP URLs such as <code>${escapeHtml(baseUrl)}/MCP</code> are controlled by the switches in <a href="${projectPrefix}/connections">Connected accounts</a> and need no Authorization header.</p>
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
