/**
 * AI Control Center views & actions for the Cloudflare Dashboard Worker.
 *
 * Replaces app/routers/ai_admin.py for all /ai/* pages and form mutations,
 * reading/writing the shared Supabase database directly with byte-compatible
 * Fernet encryption for provider credentials.
 */

import { baseLayout, escapeHtml, timeago } from "../templates.js";
import { validateCsrf, flash, setEncryptedSessionCookie, clearSessionCookie, fernetEncrypt } from "../auth.js";
import { sbSelect, sbInsert, sbUpdate, sbDelete } from "../supabase.js";

async function redirectWithSession(url, session, env, status = 303) {
  const headers = new Headers({ Location: url });
  if (session) {
    await setEncryptedSessionCookie(headers, env.SECRET_KEY || "default-secret", session, 12 * 60 * 60);
  } else {
    clearSessionCookie(headers);
  }
  return new Response(null, { status, headers });
}

function safeJsonParse(raw, fallback) {
  if (!raw) return fallback;
  if (typeof raw === "object") return raw;
  try { return JSON.parse(String(raw)); } catch { return fallback; }
}

function keyFingerprint(secret) {
  const s = String(secret || "").trim();
  if (s.length <= 8) return "****";
  return `${s.slice(0, 4)}…${s.slice(-4)}`;
}

function renderAiSubnav(projectPrefix, active) {
  const items = [
    ["overview", "/ai", "Overview"],
    ["providers", "/ai/providers", "Providers"],
    ["credentials", "/ai/credentials", "Credentials"],
    ["catalog", "/ai/catalog", "Models"],
    ["profiles", "/ai/profiles", "Profiles"],
    ["routing", "/ai/routing", "Routing"],
    ["supervisor", "/ai/gateway", "Gateway & Supervisor"],
    ["errors", "/ai/errors", "Errors"],
    ["health", "/ai/health", "Health"],
  ];
  return `
    <nav class="action-row mb-4" aria-label="AI sections" style="flex-wrap:wrap;gap:0.4rem;">
      ${items.map(([key, href, label]) => `
        <a class="btn btn-sm ${active === key ? "btn-primary" : "btn-ghost"}" href="${escapeHtml(projectPrefix + href)}">${escapeHtml(label)}</a>
      `).join("")}
    </nav>
  `;
}

function credStatusBadge(c) {
  const now = new Date().toISOString();
  if (!c.enabled) return `<span class="status-label status-warn">Disabled</span>`;
  if (c.cooldown_until && c.cooldown_until > now) return `<span class="status-label status-warn">Cooldown</span>`;
  const st = String(c.status || "unknown").toLowerCase();
  if (st === "healthy" || st === "active") return `<span class="status-label status-ok">Healthy</span>`;
  if (st === "invalid" || st === "error" || st === "revoked" || st === "exhausted") return `<span class="status-label status-bad">${escapeHtml(st)}</span>`;
  return `<span class="status-label">${escapeHtml(st)}</span>`;
}

async function fetchAiSnapshot(env, projectId) {
  const sb = (table, opts) => sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, table, opts).catch(() => []);
  const pf = { project_id: `eq.${projectId}` };
  const [providers, customProviders, credentials, models, profiles, tokens, errors, quotas, supRequests] = await Promise.all([
    sb("ai_provider_configs", { select: "*", filters: pf, limit: 100 }),
    sb("ai_custom_providers", { select: "*", filters: pf, limit: 100 }),
    sb("ai_provider_credentials", { select: "id,project_id,provider_key,label,key_fingerprint,priority,enabled,status,cooldown_until,consecutive_failures,success_count,failure_count,request_count,last_used_at,last_success_at,last_error,unavailable_reason,quota_reset_at,created_at,updated_at", filters: pf, order: "provider_key.asc,priority.asc", limit: 100 }),
    sb("ai_models", { select: "id,project_id,provider_key,provider_model_id,display_name,context_window,max_output_tokens,enabled,source,family,rpm_limit,rpd_limit,tpm_limit,capabilities_json,discovered_at,updated_at", filters: pf, order: "provider_key.asc,provider_model_id.asc", limit: 200 }),
    sb("ai_model_profiles", { select: "*", filters: pf, order: "priority.asc,name.asc", limit: 200 }),
    sb("ai_profile_tokens", { select: "id,project_id,profile_id,name,prefix,created_at,last_used_at", filters: pf, order: "created_at.desc", limit: 200 }),
    sb("ai_error_logs", { select: "id,provider_key,credential_id,model_id,stage,code,message,status_code,occurrences,created_at,updated_at", filters: pf, order: "updated_at.desc", limit: 100 }),
    sb("ai_credential_model_quotas", { select: "id,provider_key,credential_id,model_id,rpm_limit,rpd_limit,tpm_limit,concurrency_limit,rpm_usage,rpd_usage,tpm_usage,tpm_reserved,active_concurrency,enabled,quota_mode,quota_scope", filters: pf, limit: 200 }),
    sb("ai_supervisor_requests", { select: "request_id,idempotency_key,supervisor_backend,execution_mode,protocol,requested_model,provider_key,provider_status,persistence_status,delivery_status,finish_reason,total_tokens,ttft_ms,total_ms,error_code,created_at", filters: pf, order: "created_at.desc", limit: 50 }),
  ]);
  return { providers, customProviders, credentials, models, profiles, tokens, errors, quotas, supRequests };
}

export async function renderAiPage({ env, ctx, projectId, section, subId = null }) {
  const { projectPrefix, baseUrl, csrfToken, flashes, environment, staticVersion, currentProject, projectChoices, activePath } = ctx;
  const snap = await fetchAiSnapshot(env, projectId);
  const now = new Date().toISOString();

  const healthyCreds = snap.credentials.filter((c) => c.enabled && (!c.cooldown_until || c.cooldown_until <= now) && !["invalid", "error", "revoked"].includes(String(c.status || "").toLowerCase()));
  const enabledModels = snap.models.filter((m) => m.enabled);
  const enabledProfiles = snap.profiles.filter((p) => p.enabled);

  // Discover distinct provider keys across credentials, models, profiles, and configs.
  const providerKeys = [...new Set([
    ...snap.providers.map((p) => p.provider_key),
    ...snap.customProviders.map((p) => p.provider_key),
    ...snap.credentials.map((c) => c.provider_key),
    ...snap.models.map((m) => m.provider_key),
    ...snap.profiles.map((p) => p.provider_key),
  ].filter(Boolean))].sort();

  const pfx = projectPrefix || "";
  let title = "AI Control Center";
  let body = "";

  if (section === "overview" || section === "analytics") {
    title = "AI Control Center";
    body = `
      <header class="page-head">
        <div>
          <p class="eyebrow">AI Gateway</p>
          <h1>AI Control Center</h1>
          <p class="page-subtitle">Running natively on Cloudflare Workers + Supabase + SQLite Durable Objects.</p>
        </div>
        <div class="action-row">
          <a class="btn btn-sm" href="${escapeHtml(pfx)}/ai/profiles">Profiles</a>
          <a class="btn btn-sm btn-primary" href="${escapeHtml(pfx)}/ai/credentials">Credentials</a>
        </div>
      </header>
      ${renderAiSubnav(pfx, "overview")}
      <div class="stat-grid mb-4">
        <div class="metric-card"><span class="metric-label">Providers</span><strong class="metric-value">${providerKeys.length}</strong><span class="metric-note">${snap.customProviders.length} custom</span></div>
        <div class="metric-card"><span class="metric-label">Credentials</span><strong class="metric-value">${healthyCreds.length} / ${snap.credentials.length}</strong><span class="metric-note">healthy / total</span></div>
        <div class="metric-card"><span class="metric-label">Models</span><strong class="metric-value">${enabledModels.length} / ${snap.models.length}</strong><span class="metric-note">enabled / catalog</span></div>
        <div class="metric-card"><span class="metric-label">Profiles</span><strong class="metric-value">${enabledProfiles.length} / ${snap.profiles.length}</strong><span class="metric-note">${snap.tokens.length} bearer tokens</span></div>
      </div>
      <section class="card mb-4">
        <div class="card-head"><div><h2>Gateway endpoints</h2><p>Direct Cloudflare edge routes (no Render hop).</p></div></div>
        <div class="card-body stack">
          <div class="field"><span class="field-label">OpenAI / Universal Base URL</span><div class="copy-field"><code>${escapeHtml(baseUrl)}/v1</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(baseUrl)}/v1">Copy</button></div></div>
          <div class="field"><span class="field-label">Supervisor Status</span><div class="copy-field"><code>${escapeHtml(baseUrl)}/v1/gateway/supervisor</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(baseUrl)}/v1/gateway/supervisor">Copy</button></div></div>
          <div class="field"><span class="field-label">Health Check</span><div class="copy-field"><code>${escapeHtml(baseUrl)}/healthz</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(baseUrl)}/healthz">Copy</button></div></div>
        </div>
      </section>
      <section class="card">
        <div class="card-head"><div><h2>Recent supervised requests</h2><p>${snap.supRequests.length} most recent records from Supabase ledger</p></div></div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>Request ID</th><th>Model</th><th>Backend</th><th>Provider</th><th>Persistence</th><th>Delivery</th><th>Tokens</th><th>Latency</th><th>When</th></tr></thead>
            <tbody>
              ${snap.supRequests.slice(0, 15).map((r) => `
                <tr>
                  <td data-label="Request ID"><code class="mono">${escapeHtml(String(r.request_id || "").slice(0, 16))}…</code></td>
                  <td data-label="Model"><code>${escapeHtml(r.requested_model || "")}</code></td>
                  <td data-label="Backend">${escapeHtml(r.supervisor_backend || "")}</td>
                  <td data-label="Provider">${escapeHtml(r.provider_status || "")}${r.error_code ? ` <small class="text-danger">(${escapeHtml(r.error_code)})</small>` : ""}</td>
                  <td data-label="Persistence">${escapeHtml(r.persistence_status || "")}</td>
                  <td data-label="Delivery">${escapeHtml(r.delivery_status || "")}</td>
                  <td data-label="Tokens">${Number(r.total_tokens || 0)}</td>
                  <td data-label="Latency">${r.total_ms != null ? `${r.total_ms}ms` : "—"}</td>
                  <td data-label="When">${timeago(r.created_at)}</td>
                </tr>
              `).join("") || `<tr><td colspan="9">No supervised requests recorded yet.</td></tr>`}
            </tbody>
          </table>
        </div>
      </section>
    `;
  } else if (section === "providers" || section === "provider_detail") {
    const focusKey = subId;
    title = focusKey ? `Provider: ${focusKey}` : "AI Providers";
    const rows = (focusKey ? providerKeys.filter((k) => k === focusKey) : providerKeys).map((pk) => {
      const cfg = snap.providers.find((p) => p.provider_key === pk) || snap.customProviders.find((p) => p.provider_key === pk);
      const creds = snap.credentials.filter((c) => c.provider_key === pk);
      const hCount = creds.filter((c) => c.enabled && (!c.cooldown_until || c.cooldown_until <= now)).length;
      const mCount = snap.models.filter((m) => m.provider_key === pk).length;
      const pCount = snap.profiles.filter((p) => p.provider_key === pk).length;
      return `
        <tr>
          <td data-label="Provider"><a href="${escapeHtml(pfx)}/ai/providers/${encodeURIComponent(pk)}"><strong>${escapeHtml(pk)}</strong></a></td>
          <td data-label="Type">${cfg?.name ? escapeHtml(cfg.name) : "Built-in"}</td>
          <td data-label="Healthy Creds">${hCount} / ${creds.length}</td>
          <td data-label="Models">${mCount}</td>
          <td data-label="Profiles">${pCount}</td>
          <td data-label="Base URL">${cfg?.base_url ? `<code>${escapeHtml(cfg.base_url)}</code>` : "default"}</td>
        </tr>
      `;
    }).join("");
    const focusCreds = focusKey ? snap.credentials.filter((c) => c.provider_key === focusKey) : [];
    body = `
      <header class="page-head"><div><p class="eyebrow">AI Gateway</p><h1>${escapeHtml(title)}</h1><p class="page-subtitle">Manage provider credentials, endpoints, custom providers, and routing health.</p></div></header>
      ${renderAiSubnav(pfx, "providers")}
      <section class="card mb-4">
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>Provider</th><th>Type</th><th>Healthy Creds</th><th>Models</th><th>Profiles</th><th>Base URL</th></tr></thead>
            <tbody>${rows || `<tr><td colspan="6">No providers configured yet.</td></tr>`}</tbody>
          </table>
        </div>
      </section>
      ${!focusKey ? `
      <section class="card mb-4">
        <details class="panel panel--full">
          <summary>Register custom OpenAI/Anthropic/Gemini provider</summary>
          <div class="details-body">
            <form method="post" action="${escapeHtml(pfx)}/ai/providers/custom" class="stack">
              <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
              <div class="form-grid">
                <div class="field"><label>Provider key</label><input class="input mono" name="provider_key" placeholder="my-provider" required></div>
                <div class="field"><label>Display name</label><input class="input" name="name" placeholder="My Provider" required></div>
                <div class="field"><label>Adapter</label><select class="input" name="adapter"><option value="openai_compatible">openai_compatible</option><option value="anthropic">anthropic</option><option value="gemini">gemini</option></select></div>
                <div class="field"><label>Base URL</label><input class="input mono" name="base_url" placeholder="https://api.example.com/v1" required></div>
                <div class="field"><label>Models path</label><input class="input mono" name="models_path" value="/models"></div>
                <div class="field"><label>Notes</label><input class="input" name="notes" placeholder="Optional notes"></div>
              </div>
              <button type="submit" class="btn btn-primary btn-sm">Save custom provider</button>
            </form>
          </div>
        </details>
      </section>
      ` : ""}
      ${focusKey ? (() => {
        const focusCfg = snap.providers.find((p) => p.provider_key === focusKey) || {};
        return `
        <section class="card mb-4">
          <div class="card-head"><div><h2>Provider settings</h2><p>Optional endpoint override and discovery URL for ${escapeHtml(focusKey)}.</p></div></div>
          <div class="card-body">
            <form method="post" action="${escapeHtml(pfx)}/ai/providers/${encodeURIComponent(focusKey)}/config" class="stack">
              <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
              <div class="form-grid">
                <div class="field"><label>Base URL override</label><input class="input mono" name="base_url" value="${escapeHtml(focusCfg.base_url || "")}" placeholder="Leave blank for default"></div>
                <div class="field"><label>Discovery URL</label><input class="input mono" name="discovery_url" value="${escapeHtml(focusCfg.discovery_url || "")}" placeholder="Optional /models URL"></div>
                <div class="field"><label>Notes</label><input class="input" name="notes" value="${escapeHtml(focusCfg.notes || "")}"></div>
              </div>
              <div class="action-row">
                <button type="submit" class="btn btn-primary btn-sm">Save provider config</button>
                <button type="submit" formaction="${escapeHtml(pfx)}/ai/providers/${encodeURIComponent(focusKey)}/discover" class="btn btn-sm">Discover models</button>
              </div>
            </form>
          </div>
        </section>
        <section class="card mb-4">
          <div class="card-head"><div><h2>Add credential for ${escapeHtml(focusKey)}</h2><p>Encrypted with Fernet using the shared SECRET_KEY.</p></div></div>
          <div class="card-body">
            <form method="post" action="${escapeHtml(pfx)}/ai/providers/${encodeURIComponent(focusKey)}/credentials" class="stack">
              <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
              <div class="form-grid">
                <div class="field"><label>Label</label><input class="input" name="label" placeholder="Account name" required></div>
                <div class="field"><label>API Key</label><input class="input mono" name="api_key" type="password" placeholder="AIza..." required></div>
                <div class="field"><label>Priority</label><input class="input" name="priority" type="number" value="100"></div>
              </div>
              <button type="submit" class="btn btn-primary btn-sm">Add credential</button>
            </form>
          </div>
        </section>
        <section class="card">
          <div class="card-head"><div><h2>${escapeHtml(focusKey)} credentials (${focusCreds.length})</h2></div></div>
          <div class="list">
            ${focusCreds.map((c) => renderCredRow(pfx, csrfToken, c)).join("") || `<div class="empty"><p>No credentials for this provider.</p></div>`}
          </div>
        </section>
      `;
      })() : ""}
    `;
  } else if (section === "credentials" || section === "credential_detail") {
    const focusCred = subId ? snap.credentials.find((c) => c.id === subId) : null;
    title = focusCred ? `Credential: ${focusCred.label}` : "AI Credentials";
    const list = focusCred ? [focusCred] : snap.credentials;
    body = `
      <header class="page-head"><div><p class="eyebrow">AI Gateway</p><h1>${escapeHtml(title)}</h1><p class="page-subtitle">${healthyCreds.length} healthy / ${snap.credentials.length} total credentials. Secrets are Fernet-encrypted and never shown.</p></div></header>
      ${renderAiSubnav(pfx, "credentials")}
      <section class="card">
        <div class="list">
          ${!focusCred ? `
      <section class="card">
        <div class="card-head">
          <div><h2>All credentials</h2></div>
          <div class="list-actions">
            <button type="button" class="btn btn-sm btn-ghost" id="select-all-toggle">Select all</button>
            <form method="POST" action="${escapeHtml(pfx)}/ai/credentials/bulk-delete" id="bulk-delete-form" data-confirm="Delete selected credentials and all associated quotas, tokens, and profiles. This cannot be undone.">
              <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
              <button type="submit" class="btn btn-sm btn-danger">Delete selected</button>
            </form>
          </div>
        </div>
        <div class="card-body">
          <p class="hint">Check credentials to select them. Each deletion removes the API key, all tokens, and all associated profiles.</p>
        </div>
      </section>
      ` : ""}
      ${list.map((c, idx) => renderCredRow(pfx, csrfToken, c, idx)).join("")}
        </div>
      </section>
      ${!focusCred ? `
      <script>
        (function() {
          const selectAllBtn = document.getElementById('select-all-toggle');
          const checkboxes = document.querySelectorAll('input[name="credential_ids"]');
          
          if (selectAllBtn && checkboxes.length) {
            selectAllBtn.addEventListener('click', function() {
              const allChecked = Array.from(checkboxes).every(cb => cb.checked);
              checkboxes.forEach(cb => cb.checked = !allChecked);
              selectAllBtn.textContent = allChecked ? 'Select all' : 'Deselect all';
            });
          }
          
          checkboxes.forEach(cb => {
            cb.addEventListener('change', function() {
              const allChecked = Array.from(checkboxes).every(cb => cb.checked);
              if (selectAllBtn) {
                selectAllBtn.textContent = allChecked ? 'Deselect all' : 'Select all';
              }
            });
          });

          // When the delete form submits, append checked checkbox values as
          // hidden inputs so they are included in the POST body (the checkboxes
          // live outside the <form> element).
          const bulkDeleteForm = document.getElementById('bulk-delete-form');
          if (bulkDeleteForm) {
            bulkDeleteForm.addEventListener('submit', function () {
              bulkDeleteForm.querySelectorAll('input[name="credential_ids"]._bd_hidden').forEach((el) => el.remove());
              document.querySelectorAll('input[name="credential_ids"]:checked').forEach((cb) => {
                const hidden = document.createElement('input');
                hidden.type = 'hidden';
                hidden.name = 'credential_ids';
                hidden.value = cb.value;
                hidden.classList.add('_bd_hidden');
                bulkDeleteForm.appendChild(hidden);
              });
            });
          }
        })();
      </script>
      ` : ""}
      ${focusCred ? `
        <section class="card mt-4">
          <div class="card-head"><div><h2>Model quotas</h2><p>Edit RPM, RPD, TPM, or concurrency limits per model.</p></div></div>
          <div class="card-body">
            <form method="post" action="${escapeHtml(pfx)}/ai/credentials/${encodeURIComponent(focusCred.id)}/quotas" class="stack mb-3">
              <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
              <div class="form-grid">
                <div class="field"><label>Model</label><select class="input" name="model_id" required><option value="">Choose a model…</option>${snap.models.filter((m) => m.provider_key === focusCred.provider_key).map((m) => `<option value="${escapeHtml(m.id)}">${escapeHtml(m.display_name || m.provider_model_id)} · ${escapeHtml(m.provider_model_id)}</option>`).join("")}</select></div>
                <div class="field"><label>RPM limit</label><input class="input" type="number" name="rpm_limit" placeholder="e.g. 15"></div>
                <div class="field"><label>RPD limit</label><input class="input" type="number" name="rpd_limit" placeholder="e.g. 1500"></div>
                <div class="field"><label>TPM limit</label><input class="input" type="number" name="tpm_limit" placeholder="e.g. 250000"></div>
                <div class="field"><label>Concurrency</label><input class="input" type="number" name="concurrency_limit" placeholder="e.g. 2"></div>
              </div>
              <button type="submit" class="btn btn-primary btn-sm">Save quota</button>
            </form>
          </div>
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>Model</th><th>RPM</th><th>RPD</th><th>TPM</th><th>Concurrency</th><th>Mode</th></tr></thead>
              <tbody>
                ${snap.quotas.filter((q) => q.credential_id === focusCred.id).map((q) => {
                  const qm = snap.models.find((m) => m.id === q.model_id);
                  return `
                  <tr>
                    <td data-label="Model">${qm ? `<strong>${escapeHtml(qm.display_name || qm.provider_model_id)}</strong> <span class="hint mono">${escapeHtml(qm.provider_model_id)}</span>` : `<code>${escapeHtml(q.model_id)}</code>`}</td>
                    <td data-label="RPM">${q.rpm_usage ?? 0} / ${q.rpm_limit ?? "∞"}</td>
                    <td data-label="RPD">${q.rpd_usage ?? 0} / ${q.rpd_limit ?? "∞"}</td>
                    <td data-label="TPM">${(q.tpm_usage ?? 0) + (q.tpm_reserved ?? 0)} / ${q.tpm_limit ?? "∞"}</td>
                    <td data-label="Concurrency">${q.active_concurrency ?? 0} / ${q.concurrency_limit ?? "∞"}</td>
                    <td data-label="Mode">${escapeHtml(q.quota_mode || "manual")} · ${escapeHtml(q.quota_scope || "key")}</td>
                  </tr>
                `;
                }).join("") || `<tr><td colspan="6">No quota rows for this credential.</td></tr>`}
              </tbody>
            </table>
          </div>
        </section>
      ` : ""}
    `;
  } else if (section === "catalog" || section === "model_detail" || section === "capabilities" || section === "mappings") {
    const focusModel = subId ? snap.models.find((m) => m.id === subId) : null;
    title = focusModel ? `Model: ${focusModel.display_name || focusModel.provider_model_id}` : "AI Model Catalog";
    const list = focusModel ? [focusModel] : snap.models;
    body = `
      <header class="page-head"><div><p class="eyebrow">AI Gateway</p><h1>${escapeHtml(title)}</h1><p class="page-subtitle">${enabledModels.length} enabled / ${snap.models.length} total models in Supabase catalog.</p></div></header>
      ${renderAiSubnav(pfx, "catalog")}
      <section class="card">
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>Provider</th><th>Model ID</th><th>Display Name</th><th>Context</th><th>Max Out</th><th>Status</th><th>Action</th></tr></thead>
            <tbody>
              ${list.map((m) => `
                <tr>
                  <td data-label="Provider">${escapeHtml(m.provider_key)}</td>
                  <td data-label="Model ID"><a href="${escapeHtml(pfx)}/ai/models/${encodeURIComponent(m.id)}"><code>${escapeHtml(m.provider_model_id)}</code></a></td>
                  <td data-label="Display Name">${escapeHtml(m.display_name || "")}</td>
                  <td data-label="Context">${m.context_window ? Number(m.context_window).toLocaleString() : "—"}</td>
                  <td data-label="Max Out">${m.max_output_tokens ? Number(m.max_output_tokens).toLocaleString() : "—"}</td>
                  <td data-label="Status"><span class="status-label ${m.enabled ? "status-ok" : "status-warn"}">${m.enabled ? "Enabled" : "Disabled"}</span></td>
                  <td data-label="Action">
                    <form method="POST" action="${escapeHtml(pfx)}/ai/models/${encodeURIComponent(m.id)}/toggle" class="inline-form">
                      <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
                      <button type="submit" class="btn btn-sm btn-ghost">${m.enabled ? "Disable" : "Enable"}</button>
                    </form>
                  </td>
                </tr>
              `).join("") || `<tr><td colspan="7">No models found.</td></tr>`}
            </tbody>
          </table>
        </div>
      </section>
    `;
  } else if (section === "profiles" || section === "profile_detail") {
    const focusProfile = subId ? snap.profiles.find((p) => p.id === subId) : null;
    title = focusProfile ? `Profile: ${focusProfile.name}` : "AI Model Profiles";
    const list = focusProfile ? [focusProfile] : snap.profiles;
    body = `
      <header class="page-head"><div><p class="eyebrow">AI Gateway</p><h1>${escapeHtml(title)}</h1><p class="page-subtitle">Profile routes map <code>/p/{project}/{slug}/v1</code> to provider credentials and models.</p></div></header>
      ${renderAiSubnav(pfx, "profiles")}
      <div class="stack">
        ${!focusProfile ? `
        <section class="card mb-3">
          <details class="panel panel--full">
            <summary>Create model profile</summary>
            <div class="details-body">
              <form method="post" action="${escapeHtml(pfx)}/ai/profiles" class="stack">
                <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
                <div class="form-grid">
                  <div class="field"><label>Name</label><input class="input" name="name" placeholder="Fast Coding" required></div>
                  <div class="field"><label>Slug</label><input class="input mono" name="slug" placeholder="fast-coding" required></div>
                  <div class="field"><label>Provider</label><select class="input" name="provider_key" required>${providerKeys.map((k) => `<option value="${escapeHtml(k)}">${escapeHtml(k)}</option>`).join("")}</select></div>
                  <div class="field"><label>Model</label><select class="input" name="model_id" required><option value="">Choose a model…</option>${snap.models.map((m) => `<option value="${escapeHtml(m.id)}" data-provider="${escapeHtml(m.provider_key)}">${escapeHtml(m.provider_key)} · ${escapeHtml(m.display_name || m.provider_model_id)}</option>`).join("")}</select></div>
                  <div class="field"><label>API key</label><select class="input" name="credential_id"><option value="">Automatic — use any enabled key for the provider</option>${snap.credentials.map((c) => `<option value="${escapeHtml(c.id)}" data-provider="${escapeHtml(c.provider_key)}">${escapeHtml(c.provider_key)} · ${escapeHtml(c.label || c.id)} (${escapeHtml(c.key_fingerprint || "")})</option>`).join("")}</select><span class="hint">Profiles reuse provider keys; the same key can back many profiles.</span></div>
                  <div class="field"><label>Base URL override</label><input class="input mono" name="base_url_override" placeholder="Blank uses the provider URL"></div>
                  <div class="field"><label>Rotation</label><select class="input" name="credential_rotation"><option value="round_robin">Sticky key until RPD exhausted (quota-aware)</option><option value="health_based">Healthy keys first</option></select></div>
                  <div class="field"><label>Priority</label><input class="input" type="number" name="priority" value="100"></div>
                </div>
                <p class="hint">Optional per-key limits apply only to the selected API key + model — never to the profile. Leave blank for unlimited.</p>
                <div class="form-grid">
                  <div class="field"><label>RPM limit (selected key)</label><input class="input" type="number" min="1" name="rpm_limit" placeholder="∞"></div>
                  <div class="field"><label>RPD limit (selected key)</label><input class="input" type="number" min="1" name="rpd_limit" placeholder="∞"></div>
                  <div class="field"><label>TPM limit (selected key)</label><input class="input" type="number" min="1" name="tpm_limit" placeholder="∞"></div>
                  <div class="field"><label>Concurrency (selected key)</label><input class="input" type="number" min="1" name="concurrency_limit" placeholder="∞"></div>
                </div>
                <button type="submit" class="btn btn-primary btn-sm">Create profile</button>
              </form>
            </div>
          </details>
        </section>
        ` : ""}
        ${list.map((p) => {
          const profileTokens = snap.tokens.filter((t) => t.profile_id === p.id);
          const profileBase = `${baseUrl}/p/${encodeURIComponent(projectId)}/${encodeURIComponent(p.slug)}/v1`;
          const profileModel = snap.models.find((m) => m.id === p.model_id);
          const profileKeys = snap.credentials.filter((c) => c.provider_key === p.provider_key);
          return `
            <section class="card mb-3">
              <div class="card-head">
                <div>
                  <h2><a href="${escapeHtml(pfx)}/ai/profiles/detail/${encodeURIComponent(p.id)}">${escapeHtml(p.name)}</a></h2>
                  <p><code>${escapeHtml(p.provider_key)}</code> · <code>${escapeHtml(profileModel ? profileModel.provider_model_id : p.model_id)}</code> · rotation: <code>${escapeHtml(p.credential_rotation || "round_robin")}</code></p>
                </div>
                <div class="list-actions">
                  <span class="status-label ${p.enabled ? "status-ok" : "status-warn"}">${p.enabled ? "Enabled" : "Disabled"}</span>
                  <form method="POST" action="${escapeHtml(pfx)}/ai/profiles/${encodeURIComponent(p.id)}/toggle" class="inline-form">
                    <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
                    <button type="submit" class="btn btn-sm btn-ghost">${p.enabled ? "Disable" : "Enable"}</button>
                  </form>
                </div>
              </div>
              <div class="card-body stack">
                <div class="field"><span class="field-label">Profile Base URL</span><div class="copy-field"><code>${escapeHtml(profileBase)}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(profileBase)}">Copy</button></div></div>
                <div class="field">
                  <span class="field-label">Provider API keys (${profileKeys.length}) — limits are per key, shared across profiles</span>
                  ${focusProfile ? `<div class="list">${profileKeys.map((c) => {
                    const cq = snap.quotas.find((q) => q.credential_id === c.id && q.model_id === p.model_id);
                    return `<div class="list-item"><div><a href="${escapeHtml(pfx)}/ai/credentials/${encodeURIComponent(c.id)}"><strong>${escapeHtml(c.label || c.id)}</strong></a> <code class="hint">${escapeHtml(c.key_fingerprint || "")}</code> ${credStatusBadge(c)}${cq ? `<p class="hint">${cq.rpm_usage ?? 0}/${cq.rpm_limit ?? "∞"} RPM · ${cq.rpd_usage ?? 0}/${cq.rpd_limit ?? "∞"} RPD · ${(cq.tpm_usage ?? 0) + (cq.tpm_reserved ?? 0)}/${cq.tpm_limit ?? "∞"} TPM</p>` : `<p class="hint">No explicit quota row for this model.</p>`}</div><a class="btn btn-sm" href="${escapeHtml(pfx)}/ai/credentials/${encodeURIComponent(c.id)}">Manage key limits</a></div>`;
                  }).join("") || `<p class="hint">No provider keys yet.</p>`}</div>` : `<p class="hint">Profile reuses every enabled ${escapeHtml(p.provider_key)} API key. Open this profile to inspect its keys and per-key usage.</p>`}
                </div>
                <div class="field">
                  <span class="field-label">Bearer Tokens (${profileTokens.length})</span>
                  <div class="list">
                    ${profileTokens.map((t) => `
                      <div class="list-item">
                        <div><strong>${escapeHtml(t.name || "Token")}</strong> <code>${escapeHtml(t.prefix || "am_pt_")}…</code> <small class="muted">${timeago(t.created_at)}</small></div>
                        <form method="POST" action="${escapeHtml(pfx)}/ai/profiles/${encodeURIComponent(p.id)}/tokens/${encodeURIComponent(t.id)}/delete" class="inline-form">
                          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
                          <button type="submit" class="btn btn-sm btn-danger">Revoke</button>
                        </form>
                      </div>
                    `).join("") || `<p class="hint">No tokens minted yet.</p>`}
                  </div>
                </div>
                <form method="POST" action="${escapeHtml(pfx)}/ai/profiles/${encodeURIComponent(p.id)}/tokens" class="row" style="display:flex;gap:0.5rem;align-items:center;">
                  <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
                  <input class="input" name="name" placeholder="New token label" style="max-width:260px;">
                  <button type="submit" class="btn btn-sm btn-primary">Mint token</button>
                </form>
              </div>
            </section>
          `;
        }).join("") || `<section class="card"><div class="empty"><p>No profiles created yet.</p></div></section>`}
      </div>
    `;
  } else if (section === "errors") {
    title = "AI Error Logs";
    body = `
      <header class="page-head"><div><p class="eyebrow">AI Gateway</p><h1>Error Logs</h1><p class="page-subtitle">Most recent ${snap.errors.length} upstream/gateway error records.</p></div></header>
      ${renderAiSubnav(pfx, "errors")}
      <section class="card">
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>Provider</th><th>Model</th><th>Stage</th><th>Code</th><th>HTTP</th><th>Count</th><th>Message</th><th>Updated</th></tr></thead>
            <tbody>
              ${snap.errors.map((e) => `
                <tr>
                  <td data-label="Provider">${escapeHtml(e.provider_key || "")}</td>
                  <td data-label="Model"><code>${escapeHtml(e.model_id || "")}</code></td>
                  <td data-label="Stage">${escapeHtml(e.stage || "")}</td>
                  <td data-label="Code"><code>${escapeHtml(e.code || "")}</code></td>
                  <td data-label="HTTP">${e.status_code || "—"}</td>
                  <td data-label="Count">${e.occurrences || 1}</td>
                  <td data-label="Message" style="max-width:340px;overflow-wrap:anywhere;">${escapeHtml(String(e.message || "").slice(0, 220))}</td>
                  <td data-label="Updated">${timeago(e.updated_at || e.created_at)}</td>
                </tr>
              `).join("") || `<tr><td colspan="8">No errors logged.</td></tr>`}
            </tbody>
          </table>
        </div>
      </section>
    `;
  } else {
    // gateway, supervisor, routing, health, diagnostics, settings, instances, endpoints, universal, integrations
    title = section === "routing" ? "AI Routing & Supervisor" : section === "health" ? "AI Health" : "AI Gateway & Supervisor";
    body = `
      <header class="page-head"><div><p class="eyebrow">AI Gateway</p><h1>${escapeHtml(title)}</h1><p class="page-subtitle">Live status of Cloudflare Workers gateway, Resilient Supervisor Durable Objects, and Supabase ledger.</p></div></header>
      ${renderAiSubnav(pfx, section === "routing" ? "routing" : section === "health" ? "health" : "supervisor")}
      <section class="card mb-4">
        <div class="card-head"><div><h2>System status</h2></div></div>
        <div class="card-body">
          <div class="list-meta">
            <span class="status-label status-ok">Gateway: Cloudflare Workers</span>
            <span class="status-label status-ok">Supervisor: SQLite Durable Objects</span>
            <span class="status-label status-ok">Ledger: Supabase Postgres</span>
            <span class="status-label">${healthyCreds.length} / ${snap.credentials.length} healthy credentials</span>
          </div>
          <div class="action-row mt-3">
            <a class="btn btn-sm" href="${escapeHtml(baseUrl)}/healthz" target="_blank" rel="noreferrer">Open /healthz</a>
            <a class="btn btn-sm" href="${escapeHtml(baseUrl)}/v1/gateway/supervisor" target="_blank" rel="noreferrer">Supervisor API</a>
          </div>
        </div>
      </section>
      <section class="card">
        <div class="card-head"><div><h2>Supervised requests (${snap.supRequests.length})</h2></div></div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>Request ID</th><th>Mode</th><th>Model</th><th>Backend</th><th>Provider</th><th>Persistence</th><th>Delivery</th><th>Tokens</th><th>Error</th><th>When</th></tr></thead>
            <tbody>
              ${snap.supRequests.map((r) => `
                <tr>
                  <td data-label="Request ID"><code class="mono">${escapeHtml(String(r.request_id || "").slice(0, 16))}…</code></td>
                  <td data-label="Mode">${escapeHtml(r.execution_mode || "")}</td>
                  <td data-label="Model"><code>${escapeHtml(r.requested_model || "")}</code></td>
                  <td data-label="Backend">${escapeHtml(r.supervisor_backend || "")}</td>
                  <td data-label="Provider">${escapeHtml(r.provider_status || "")}</td>
                  <td data-label="Persistence">${escapeHtml(r.persistence_status || "")}</td>
                  <td data-label="Delivery">${escapeHtml(r.delivery_status || "")}</td>
                  <td data-label="Tokens">${Number(r.total_tokens || 0)}</td>
                  <td data-label="Error">${r.error_code ? `<code>${escapeHtml(r.error_code)}</code>` : "—"}</td>
                  <td data-label="When">${timeago(r.created_at)}</td>
                </tr>
              `).join("") || `<tr><td colspan="10">No supervised requests recorded yet.</td></tr>`}
            </tbody>
          </table>
        </div>
      </section>
    `;
  }

  return baseLayout({
    title,
    currentPage: "ai",
    flashes,
    csrfToken,
    baseUrl,
    projectPrefix: pfx,
    currentProject,
    projectChoices,
    activePath,
    body,
    environment,
    staticVersion,
  });
}

function renderCredRow(pfx, csrfToken, c, idx) {
  return `
    <article class="list-item">
      <label class="checkbox-wrapper" style="margin-right: 12px;">
        <input type="checkbox" name="credential_ids" value="${escapeHtml(c.id)}">
      </label>
      <div class="list-main">
        <div>
          <a href="${escapeHtml(pfx)}/ai/credentials/${encodeURIComponent(c.id)}"><strong>${escapeHtml(c.label || c.id)}</strong></a>
          <code>${escapeHtml(c.provider_key)}</code> · <code>${escapeHtml(c.key_fingerprint || "****")}</code>
          <div class="list-meta">
            ${credStatusBadge(c)}
            <span>priority ${c.priority ?? 100}</span>
            <span>req ${c.request_count ?? 0}</span>
            <span>ok ${c.success_count ?? 0} / fail ${c.failure_count ?? 0}</span>
            ${c.last_used_at ? `<span>used ${timeago(c.last_used_at)}</span>` : ""}
          </div>
          ${c.last_error ? `<p class="hint text-danger">${escapeHtml(String(c.last_error).slice(0, 180))}</p>` : ""}
        </div>
      </div>
      <div class="list-actions">
        <form method="POST" action="${escapeHtml(pfx)}/ai/credentials/${encodeURIComponent(c.id)}/toggle" class="inline-form">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <button type="submit" class="btn btn-sm btn-ghost">${c.enabled ? "Disable" : "Enable"}</button>
        </form>
        <form method="POST" action="${escapeHtml(pfx)}/ai/credentials/${encodeURIComponent(c.id)}/delete" class="inline-form">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <button type="submit" class="btn btn-sm btn-danger">Delete</button>
        </form>
      </div>
    </article>
  `;
}

export async function handleAiAction(request, env, authSession, projectId, ctx, path) {
  const form = await request.formData();
  if (!validateCsrf(authSession, form.get("csrf_token"))) {
    return new Response("Invalid CSRF token", { status: 403 });
  }
  const pfx = ctx.projectPrefix || "";
  const sbUrl = env.SUPABASE_URL;
  const srk = env.SUPABASE_SERVICE_ROLE_KEY;

  try {
    // Add provider credential
    const addCred = path.match(/\/ai\/providers\/([^/]+)\/credentials$/);
    if (addCred) {
      const providerKey = decodeURIComponent(addCred[1]);
      const label = String(form.get("label") || "").trim();
      const apiKey = String(form.get("api_key") || "").trim();
      const priority = parseInt(String(form.get("priority") || "100"), 10) || 100;
      if (!apiKey) {
        flash(authSession, "API key is required.", "error");
      } else {
        await sbInsert(sbUrl, srk, "ai_provider_credentials", {
          id: crypto.randomUUID(),
          project_id: projectId,
          provider_key: providerKey,
          label: label || `${providerKey} key`,
          key_fingerprint: keyFingerprint(apiKey),
          secret_encrypted: await fernetEncrypt(apiKey, env.SECRET_KEY || "default-secret"),
          priority,
          enabled: true,
          status: "unknown",
          consecutive_failures: 0,
          success_count: 0,
          failure_count: 0,
          request_count: 0,
          created_at: new Date().toISOString(),
          updated_at: new Date().toISOString(),
        });
        flash(authSession, `Credential added for ${providerKey}.`, "success");
      }
      return redirectWithSession(`${pfx}/ai/providers/${encodeURIComponent(providerKey)}`, authSession, env);
    }

    // Toggle / delete credential
    const credToggle = path.match(/\/ai\/credentials\/([^/]+)\/toggle$/);
    if (credToggle) {
      const id = decodeURIComponent(credToggle[1]);
      const rows = await sbSelect(sbUrl, srk, "ai_provider_credentials", { select: "enabled", filters: { id: `eq.${id}`, project_id: `eq.${projectId}` }, limit: 1 });
      if (rows?.[0]) {
        await sbUpdate(sbUrl, srk, "ai_provider_credentials", id, { enabled: !rows[0].enabled, updated_at: new Date().toISOString() });
        flash(authSession, `Credential ${rows[0].enabled ? "disabled" : "enabled"}.`, "success");
      }
      return redirectWithSession(`${pfx}/ai/credentials`, authSession, env);
    }
    const credDelete = path.match(/\/ai\/credentials\/([^/]+)\/delete$/);
    if (credDelete) {
      await sbDelete(sbUrl, srk, "ai_provider_credentials", decodeURIComponent(credDelete[1]));
      flash(authSession, "Credential deleted.", "success");
      return redirectWithSession(`${pfx}/ai/credentials`, authSession, env);
    }

    // Bulk delete credentials (with cascade to profiles, tokens, quotas)
    if (path.endsWith("/ai/credentials/bulk-delete")) {
      const ids = form.getAll("credential_ids");
      if (ids.length === 0) {
        flash(authSession, "Select at least one credential to delete.", "error");
        return redirectWithSession(`${pfx}/ai/credentials`, authSession, env);
      }
      const deleted = [];
      for (const id of ids) {
        const credentialId = decodeURIComponent(id);
        
        // Find all profiles using this credential
        const profiles = await sbSelect(sbUrl, srk, "ai_model_profiles", {
          select: "id",
          filters: { project_id: `eq.${projectId}`, credential_id: `eq.${credentialId}` },
        }).catch(() => []);
        
        // Delete tokens for all profiles using this credential
        for (const profile of profiles || []) {
          await sbDeleteWhere(sbUrl, srk, "ai_profile_tokens", { profile_id: `eq.${profile.id}` });
        }
        
        // Delete quotas for this credential
        await sbDeleteWhere(sbUrl, srk, "ai_credential_model_quotas", {
          project_id: `eq.${projectId}`,
          credential_id: `eq.${credentialId}`,
        });
        
        // Delete the profiles themselves
        for (const profile of profiles || []) {
          await sbDelete(sbUrl, srk, "ai_model_profiles", profile.id);
        }
        
        // Finally delete the credential
        await sbDelete(sbUrl, srk, "ai_provider_credentials", credentialId);
        deleted.push(credentialId);
      }
      flash(authSession, `${deleted.length} credential${deleted.length > 1 ? "s" : ""} deleted with all associated tokens, quotas, and profiles.`, "success");
      return redirectWithSession(`${pfx}/ai/credentials`, authSession, env);
    }

    // Toggle model
    const modelToggle = path.match(/\/ai\/models\/([^/]+)\/toggle$/);
    if (modelToggle) {
      const id = decodeURIComponent(modelToggle[1]);
      const rows = await sbSelect(sbUrl, srk, "ai_models", { select: "enabled", filters: { id: `eq.${id}`, project_id: `eq.${projectId}` }, limit: 1 });
      if (rows?.[0]) {
        await sbUpdate(sbUrl, srk, "ai_models", id, { enabled: !rows[0].enabled, updated_at: new Date().toISOString() });
        flash(authSession, `Model ${rows[0].enabled ? "disabled" : "enabled"}.`, "success");
      }
      return redirectWithSession(`${pfx}/ai/catalog`, authSession, env);
    }

    // Toggle profile
    const profToggle = path.match(/\/ai\/profiles\/([^/]+)\/toggle$/);
    if (profToggle) {
      const id = decodeURIComponent(profToggle[1]);
      const rows = await sbSelect(sbUrl, srk, "ai_model_profiles", { select: "enabled", filters: { id: `eq.${id}`, project_id: `eq.${projectId}` }, limit: 1 });
      if (rows?.[0]) {
        await sbUpdate(sbUrl, srk, "ai_model_profiles", id, { enabled: !rows[0].enabled, updated_at: new Date().toISOString() });
        flash(authSession, `Profile ${rows[0].enabled ? "disabled" : "enabled"}.`, "success");
      }
      return redirectWithSession(`${pfx}/ai/profiles`, authSession, env);
    }

    // Mint profile bearer token
    const tokenCreate = path.match(/\/ai\/profiles\/([^/]+)\/tokens$/);
    if (tokenCreate) {
      const profileId = decodeURIComponent(tokenCreate[1]);
      const name = String(form.get("name") || "profile-token").trim();
      const randBytes = crypto.getRandomValues(new Uint8Array(24));
      const b64 = btoa(String.fromCharCode(...randBytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
      const raw = `am_pt_${b64}`;
      const hashBuf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(raw));
      const keyHash = Array.from(new Uint8Array(hashBuf), (b) => b.toString(16).padStart(2, "0")).join("");
      await sbInsert(sbUrl, srk, "ai_profile_tokens", {
        id: crypto.randomUUID(),
        project_id: projectId,
        profile_id: profileId,
        name,
        prefix: raw.slice(0, 12),
        key_hash: keyHash,
        created_at: new Date().toISOString(),
      });
      flash(authSession, `Token minted (copy now, shown once): ${raw}`, "success");
      return redirectWithSession(`${pfx}/ai/profiles/detail/${encodeURIComponent(profileId)}`, authSession, env);
    }

    // Revoke profile bearer token
    const tokenDelete = path.match(/\/ai\/profiles\/([^/]+)\/tokens\/([^/]+)\/delete$/);
    if (tokenDelete) {
      await sbDelete(sbUrl, srk, "ai_profile_tokens", decodeURIComponent(tokenDelete[2]));
      flash(authSession, "Profile token revoked.", "success");
      return redirectWithSession(`${pfx}/ai/profiles/detail/${encodeURIComponent(decodeURIComponent(tokenDelete[1]))}`, authSession, env);
    }

    // Create custom provider
    if (path.endsWith("/ai/providers/custom")) {
      const providerKey = String(form.get("provider_key") || "").trim().toLowerCase().replace(/[^a-z0-9_-]/g, "-");
      const name = String(form.get("name") || providerKey).trim();
      const adapter = String(form.get("adapter") || "openai_compatible").trim();
      const baseUrlVal = String(form.get("base_url") || "").trim();
      const modelsPath = String(form.get("models_path") || "/models").trim() || "/models";
      const notes = String(form.get("notes") || "").trim();
      if (!providerKey || !baseUrlVal) {
        flash(authSession, "Provider key and base URL are required.", "error");
        return redirectWithSession(`${pfx}/ai/providers`, authSession, env);
      }
      const now = new Date().toISOString();
      const existing = await sbSelect(sbUrl, srk, "ai_custom_providers", {
        select: "id",
        filters: { project_id: `eq.${projectId}`, provider_key: `eq.${providerKey}` },
        limit: 1,
      }).catch(() => []);
      const record = {
        project_id: projectId,
        provider_key: providerKey,
        name,
        adapter,
        base_url: baseUrlVal,
        models_path: modelsPath,
        streaming: true,
        enabled: true,
        notes,
        updated_at: now,
      };
      if (Array.isArray(existing) && existing[0]) {
        await sbUpdate(sbUrl, srk, "ai_custom_providers", existing[0].id, record);
      } else {
        await sbInsert(sbUrl, srk, "ai_custom_providers", { id: crypto.randomUUID(), ...record, created_at: now });
      }
      flash(authSession, `Custom provider "${providerKey}" saved.`, "success");
      return redirectWithSession(`${pfx}/ai/providers/${encodeURIComponent(providerKey)}`, authSession, env);
    }

    // Save provider config override
    const provConfig = path.match(/\/ai\/providers\/([^/]+)\/config$/);
    if (provConfig) {
      const providerKey = decodeURIComponent(provConfig[1]);
      const baseUrlVal = String(form.get("base_url") || "").trim() || null;
      const discoveryUrl = String(form.get("discovery_url") || "").trim() || null;
      const notes = String(form.get("notes") || "").trim() || null;
      const now = new Date().toISOString();
      const existing = await sbSelect(sbUrl, srk, "ai_provider_configs", {
        select: "id",
        filters: { project_id: `eq.${projectId}`, provider_key: `eq.${providerKey}` },
        limit: 1,
      }).catch(() => []);
      const patch = { base_url: baseUrlVal, discovery_url: discoveryUrl, notes, enabled: true, updated_at: now };
      if (Array.isArray(existing) && existing[0]) {
        await sbUpdate(sbUrl, srk, "ai_provider_configs", existing[0].id, patch);
      } else {
        await sbInsert(sbUrl, srk, "ai_provider_configs", { id: crypto.randomUUID(), project_id: projectId, provider_key: providerKey, ...patch });
      }
      flash(authSession, `Configuration saved for ${providerKey}.`, "success");
      return redirectWithSession(`${pfx}/ai/providers/${encodeURIComponent(providerKey)}`, authSession, env);
    }

    // Discover models for a provider
    const provDiscover = path.match(/\/ai\/providers\/([^/]+)\/discover$/);
    if (provDiscover) {
      const providerKey = decodeURIComponent(provDiscover[1]);
      const [cfgRows, customRows, credRows] = await Promise.all([
        sbSelect(sbUrl, srk, "ai_provider_configs", { select: "base_url,discovery_url", filters: { project_id: `eq.${projectId}`, provider_key: `eq.${providerKey}` }, limit: 1 }).catch(() => []),
        sbSelect(sbUrl, srk, "ai_custom_providers", { select: "base_url,models_path,adapter", filters: { project_id: `eq.${projectId}`, provider_key: `eq.${providerKey}` }, limit: 1 }).catch(() => []),
        sbSelect(sbUrl, srk, "ai_provider_credentials", { select: "secret_encrypted", filters: { project_id: `eq.${projectId}`, provider_key: `eq.${providerKey}`, enabled: "eq.true" }, order: "priority.asc", limit: 1 }).catch(() => []),
      ]);
      const cfg = Array.isArray(cfgRows) && cfgRows[0] ? cfgRows[0] : {};
      const custom = Array.isArray(customRows) && customRows[0] ? customRows[0] : {};
      const defaultBases = {
        openai: "https://api.openai.com/v1",
        groq: "https://api.groq.com/openai/v1",
        openrouter: "https://openrouter.ai/api/v1",
        gemini: "https://generativelanguage.googleapis.com/v1beta/openai",
        mistral: "https://api.mistral.ai/v1",
        cerebras: "https://api.cerebras.ai/v1",
        deepseek: "https://api.deepseek.com/v1",
      };
      const base = (cfg.discovery_url || cfg.base_url || custom.base_url || defaultBases[providerKey] || "").replace(/\/+$/, "");
      if (!base) {
        flash(authSession, `Set a Base URL or Discovery URL for ${providerKey} first.`, "error");
        return redirectWithSession(`${pfx}/ai/providers/${encodeURIComponent(providerKey)}`, authSession, env);
      }
      const modelsUrl = cfg.discovery_url ? base : `${base}${custom.models_path || "/models"}`;
      const headers = { accept: "application/json" };
      if (Array.isArray(credRows) && credRows[0]?.secret_encrypted) {
        const { fernetDecrypt } = await import("../auth.js");
        try {
          const apiKey = await fernetDecrypt(credRows[0].secret_encrypted, env.SECRET_KEY || "default-secret");
          headers.authorization = `Bearer ${apiKey}`;
        } catch (_) {}
      }
      const resp = await fetch(modelsUrl, { headers });
      if (!resp.ok) {
        flash(authSession, `Model discovery failed for ${providerKey} (HTTP ${resp.status}).`, "error");
        return redirectWithSession(`${pfx}/ai/providers/${encodeURIComponent(providerKey)}`, authSession, env);
      }
      const data = await resp.json().catch(() => ({}));
      const list = Array.isArray(data.data) ? data.data : Array.isArray(data.models) ? data.models : [];
      const existingModels = await sbSelect(sbUrl, srk, "ai_models", {
        select: "provider_model_id",
        filters: { project_id: `eq.${projectId}`, provider_key: `eq.${providerKey}` },
        limit: 500,
      }).catch(() => []);
      const existingIds = new Set((Array.isArray(existingModels) ? existingModels : []).map((m) => m.provider_model_id));
      const now = new Date().toISOString();
      let added = 0;
      for (const m of list.slice(0, 100)) {
        const id = String(m.id || m.name || "").trim();
        if (!id || existingIds.has(id)) continue;
        await sbInsert(sbUrl, srk, "ai_models", {
          id: crypto.randomUUID(),
          project_id: projectId,
          provider_key: providerKey,
          provider_model_id: id,
          display_name: String(m.display_name || m.name || id),
          enabled: true,
          source: "discovered",
          discovered_at: now,
          updated_at: now,
        }).catch(() => {});
        added++;
      }
      flash(authSession, `Discovered ${list.length} models for ${providerKey} (${added} new).`, "success");
      return redirectWithSession(`${pfx}/ai/providers/${encodeURIComponent(providerKey)}`, authSession, env);
    }

    // Save credential model quota
    const credQuota = path.match(/\/ai\/credentials\/([^/]+)\/quotas$/);
    if (credQuota) {
      const credId = decodeURIComponent(credQuota[1]);
      const modelId = String(form.get("model_id") || "").trim();
      const numOrNull = (v) => {
        const s = String(v || "").trim();
        if (!s) return null;
        const n = parseInt(s, 10);
        return Number.isFinite(n) && n >= 0 ? n : null;
      };
      if (!modelId) {
        flash(authSession, "Model ID is required.", "error");
        return redirectWithSession(`${pfx}/ai/credentials/${encodeURIComponent(credId)}`, authSession, env);
      }
      const credRows = await sbSelect(sbUrl, srk, "ai_provider_credentials", { select: "provider_key", filters: { id: `eq.${credId}` }, limit: 1 });
      const providerKey = credRows?.[0]?.provider_key || "";
      const existing = await sbSelect(sbUrl, srk, "ai_credential_model_quotas", {
        select: "id",
        filters: { project_id: `eq.${projectId}`, credential_id: `eq.${credId}`, model_id: `eq.${modelId}` },
        limit: 1,
      }).catch(() => []);
      const patch = {
        rpm_limit: numOrNull(form.get("rpm_limit")),
        rpd_limit: numOrNull(form.get("rpd_limit")),
        tpm_limit: numOrNull(form.get("tpm_limit")),
        concurrency_limit: numOrNull(form.get("concurrency_limit")),
        enabled: true,
        quota_mode: "manual",
      };
      if (Array.isArray(existing) && existing[0]) {
        await sbUpdate(sbUrl, srk, "ai_credential_model_quotas", existing[0].id, patch);
      } else {
        await sbInsert(sbUrl, srk, "ai_credential_model_quotas", {
          id: crypto.randomUUID(),
          project_id: projectId,
          provider_key: providerKey,
          credential_id: credId,
          model_id: modelId,
          ...patch,
        });
      }
      flash(authSession, `Quota saved for ${modelId}.`, "success");
      return redirectWithSession(`${pfx}/ai/credentials/${encodeURIComponent(credId)}`, authSession, env);
    }

    // Create model profile
    if (path.endsWith("/ai/profiles")) {
      const name = String(form.get("name") || "").trim();
      const slug = String(form.get("slug") || name).trim().toLowerCase().replace(/[^a-z0-9_-]/g, "-");
      const providerKey = String(form.get("provider_key") || "").trim();
      const rawModelId = String(form.get("model_id") || "").trim();
      const credentialId = String(form.get("credential_id") || "").trim();
      const baseUrlOverride = String(form.get("base_url_override") || "").trim();
      const rotation = String(form.get("credential_rotation") || "round_robin").trim();
      const priority = parseInt(String(form.get("priority") || "100"), 10) || 100;
      if (!name || !slug || !providerKey || !rawModelId) {
        flash(authSession, "Name, slug, provider, and model are required.", "error");
        return redirectWithSession(`${pfx}/ai/profiles`, authSession, env);
      }
      // The form submits an ai_models.id; tolerate legacy provider-model-id
      // posts by resolving within the chosen provider.
      const modelRows = await sbSelect(sbUrl, srk, "ai_models", {
        select: "id,provider_key,provider_model_id",
        filters: { project_id: `eq.${projectId}`, provider_key: `eq.${providerKey}` },
        limit: 500,
      }).catch(() => []);
      const modelRow = (Array.isArray(modelRows) ? modelRows : []).find((m) => m.id === rawModelId || m.provider_model_id === rawModelId);
      if (!modelRow) {
        flash(authSession, "That model does not exist for the selected provider.", "error");
        return redirectWithSession(`${pfx}/ai/profiles`, authSession, env);
      }
      if (!["round_robin", "health_based"].includes(rotation)) {
        flash(authSession, "Unknown rotation mode.", "error");
        return redirectWithSession(`${pfx}/ai/profiles`, authSession, env);
      }
      let validCredentialId = null;
      if (credentialId) {
        const credRows = await sbSelect(sbUrl, srk, "ai_provider_credentials", {
          select: "id,provider_key",
          filters: { id: `eq.${credentialId}`, project_id: `eq.${projectId}` },
          limit: 1,
        }).catch(() => []);
        if (!credRows?.[0] || credRows[0].provider_key !== providerKey) {
          flash(authSession, "Select a credential belonging to the chosen provider.", "error");
          return redirectWithSession(`${pfx}/ai/profiles`, authSession, env);
        }
        validCredentialId = credentialId;
      }
      const now = new Date().toISOString();
      const created = await sbInsert(sbUrl, srk, "ai_model_profiles", {
        id: crypto.randomUUID(),
        project_id: projectId,
        provider_key: providerKey,
        slug,
        name,
        model_id: modelRow.id,
        credential_id: validCredentialId,
        credential_rotation: rotation,
        base_url_override: baseUrlOverride,
        priority,
        enabled: true,
        config_json: "{}",
        created_at: now,
        updated_at: now,
      });
      const numOrNull = (v) => {
        const raw = String(v || "").trim();
        if (!raw) return null;
        const n = parseInt(raw, 10);
        return Number.isFinite(n) && n > 0 ? n : null;
      };
      const limits = {
        rpm_limit: numOrNull(form.get("rpm_limit")),
        rpd_limit: numOrNull(form.get("rpd_limit")),
        tpm_limit: numOrNull(form.get("tpm_limit")),
        concurrency_limit: numOrNull(form.get("concurrency_limit")),
      };
      if (validCredentialId && Object.values(limits).some((v) => v !== null)) {
        // Per-key quota: attached to the credential + model pair, never to
        // the profile, so other profiles sharing the key see the same budget.
        const existing = await sbSelect(sbUrl, srk, "ai_credential_model_quotas", {
          select: "id",
          filters: { project_id: `eq.${projectId}`, credential_id: `eq.${validCredentialId}`, model_id: `eq.${modelRow.id}` },
          limit: 1,
        }).catch(() => []);
        const quotaRow = {
          ...limits,
          provider_key: providerKey,
          credential_id: validCredentialId,
          model_id: modelRow.id,
          enabled: true,
          quota_mode: "manual",
          quota_scope: "key",
        };
        if (existing?.[0]) {
          await sbUpdate(sbUrl, srk, "ai_credential_model_quotas", existing[0].id, quotaRow);
        } else {
          await sbInsert(sbUrl, srk, "ai_credential_model_quotas", { id: crypto.randomUUID(), project_id: projectId, ...quotaRow });
        }
      } else if (!validCredentialId && Object.values(limits).some((v) => v !== null)) {
        flash(authSession, `Profile "${name}" created. Limits were not saved because no specific API key was selected — open a key to set its quotas.`, "success");
        return redirectWithSession(`${pfx}/ai/profiles/detail/${encodeURIComponent(created?.id || "")}`, authSession, env);
      }
      flash(authSession, `Profile "${name}" created.`, "success");
      return redirectWithSession(`${pfx}/ai/profiles/detail/${encodeURIComponent(created?.id || "")}`, authSession, env);
    }

    flash(authSession, "Unsupported AI action.", "error");
    return redirectWithSession(`${pfx}/ai`, authSession, env);
  } catch (err) {
    flash(authSession, `Operation failed: ${String(err?.message || err)}`, "error");
    return redirectWithSession(`${pfx}/ai`, authSession, env);
  }
}

export function matchAiSection(path) {
  const clean = path.replace(/^\/[^/]+(?=\/ai(?:\/|$))/, "");
  if (clean === "/ai" || clean === "/ai/") return { section: "overview" };
  let m;
  if ((m = clean.match(/^\/ai\/providers\/([^/]+)$/))) return { section: "provider_detail", subId: decodeURIComponent(m[1]) };
  if (clean === "/ai/providers") return { section: "providers" };
  if ((m = clean.match(/^\/ai\/credentials\/([^/]+)$/))) return { section: "credential_detail", subId: decodeURIComponent(m[1]) };
  if (clean === "/ai/credentials") return { section: "credentials" };
  if ((m = clean.match(/^\/ai\/models\/([^/]+)$/))) return { section: "model_detail", subId: decodeURIComponent(m[1]) };
  if (clean === "/ai/catalog") return { section: "catalog" };
  if (clean === "/ai/capabilities") return { section: "capabilities" };
  if (clean === "/ai/mappings") return { section: "mappings" };
  if ((m = clean.match(/^\/ai\/profiles\/detail\/([^/]+)$/))) return { section: "profile_detail", subId: decodeURIComponent(m[1]) };
  if (clean === "/ai/profiles" || clean.startsWith("/ai/profiles/new")) return { section: "profiles" };
  if (clean === "/ai/routing") return { section: "routing" };
  if (clean === "/ai/errors") return { section: "errors" };
  if (clean === "/ai/health") return { section: "health" };
  if (clean === "/ai/analytics") return { section: "analytics" };
  if (clean.startsWith("/ai/")) return { section: "gateway" };
  return null;
}
