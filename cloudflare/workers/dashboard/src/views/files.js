/** Files page (port of app/routers/dashboard.py GET /files, upload, delete). */

import { baseLayout, escapeHtml, timeago } from "../templates.js";
import { validateCsrf, flash, setEncryptedSessionCookie, clearSessionCookie } from "../auth.js";
import { sbInsert, sbDeleteWhere, sbSelect } from "../supabase.js";

function filesizeformat(bytes) {
  if (!bytes && bytes !== 0) return "0 B";
  const n = Number(bytes);
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let i = 0;
  let v = n;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return v.toFixed(i ? 1 : 0) + " " + units[i];
}

async function redirectWithSession(url, session, env, status = 303) {
  const headers = new Headers({ Location: url });
  if (session) {
    await setEncryptedSessionCookie(headers, env.SECRET_KEY || "default-secret", session, 12 * 60 * 60);
  } else {
    clearSessionCookie(headers);
  }
  return new Response(null, { status, headers });
}

export async function renderFiles({
  supabaseUrl,
  serviceRoleKey,
  projectId,
  csrfToken = "",
  baseUrl = "",
  projectPrefix = "",
  currentProject = null,
  projectChoices = [],
  flashes = [],
  newFile = null,
  maxUploadBytes = 2147483648,
  environment = "production",
  staticVersion = "0000000000",
}) {
  let files = [];
  try {
    const now = new Date().toISOString();
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "agent_files", {
      select: "*",
      filters: { project_id: `eq.${projectId}`, expires_at: `gt.${now}` },
      order: "created_at.desc",
      limit: 100,
    });
    files = (Array.isArray(rows) ? rows : []).map((f) => ({
      ...f,
      download_url: `${baseUrl}${projectPrefix}/api/v1/agent/download/${f.token}`,
      command: `curl -sL "${baseUrl}${projectPrefix}/api/v1/agent/download/${f.token}" -o "${escapeHtml(f.original_name)}"`,
      expiry_label: f.expires_at ? (new Date(f.expires_at) <= new Date() ? "Expired" : "Active") : "Active",
      size_label: filesizeformat(f.size_bytes),
    }));
  } catch (_) {}

  const expiryOptions = [["1h", "1 hour"], ["24h", "24 hours"], ["7d", "7 days"], ["30d", "30 days"], ["90d", "90 days"], ["never", "Never"]];

  let newFileHtml = "";
  if (newFile) {
    newFileHtml = `
      <section class="card" aria-labelledby="upload-complete-title">
        <div class="card-head"><div><h2 id="upload-complete-title">Upload complete</h2><p>${escapeHtml(newFile.record.original_name)} · ${newFile.size_label} · ${newFile.expiry_label}</p></div><span class="status-label status-ok">Ready</span></div>
        <div class="card-body stack">
          <div class="field"><span class="field-label">Download link</span><div class="copy-field"><code>${escapeHtml(newFile.download_url)}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(newFile.download_url)}">Copy</button></div></div>
          <div class="field"><span class="field-label">Command</span><div class="copy-field"><code>${escapeHtml(newFile.command)}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(newFile.command)}">Copy</button></div></div>
          <div class="list-actions"><a class="btn btn-sm btn-primary" href="${escapeHtml(newFile.download_url)}" target="_blank" rel="noreferrer">Open download</a></div>
          <p class="hint">Anyone with the link can download the file until it expires.</p>
        </div>
      </section>
    `;
  }

  const fileListHtml = files.map((f) => `
    <article class="item-card" data-search-row data-category="${f.expiry_label === 'Expired' ? 'expired' : 'active'}" data-search-text="${escapeHtml(f.original_name)} ${escapeHtml(f.content_type || '')} ${f.expiry_label}">
      <div class="item-card-head">
        <strong>${escapeHtml(f.original_name)}</strong>
        <span class="status-label ${f.expiry_label === 'Expired' ? 'status-bad' : 'status-ok'}">${f.expiry_label}</span>
      </div>
      <p class="list-meta">
        <span>${f.size_label}</span>
        <span>${f.download_count || 0} download${(f.download_count || 0) === 1 ? '' : 's'}</span>
        <span>Added ${timeago(f.created_at)}</span>
      </p>
      <div class="list-actions">
        <button type="button" class="btn btn-sm" data-copy="${escapeHtml(f.download_url)}">Link</button>
        <button type="button" class="btn btn-sm" data-copy="${escapeHtml(f.command)}">Command</button>
        <a class="btn btn-sm btn-ghost" href="${escapeHtml(f.download_url)}" target="_blank" rel="noreferrer">Open</a>
        <form method="POST" action="${projectPrefix}/dashboard/files/${escapeHtml(f.token)}/delete" data-confirm="Delete ${escapeHtml(f.original_name)}? The download link will stop working.">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <input type="hidden" name="next_url" value="/files">
          <button type="submit" class="icon-btn danger" title="Delete file">Delete</button>
        </form>
      </div>
    </article>
  `).join("");

  const body = `
    ${newFileHtml}
    <header class="page-head">
      <div>
        <p class="eyebrow">Workspace</p>
        <h1>Files</h1>
        <p class="page-subtitle">Upload files and share expiring download links.</p>
      </div>
      <div class="action-row"><a class="btn btn-sm" href="${escapeHtml(projectPrefix)}/mcp">MCP setup</a></div>
    </header>
    <section class="card" aria-labelledby="file-upload-title">
      <div class="card-head"><div><h2 id="file-upload-title">Upload a file</h2><p>Up to ${filesizeformat(maxUploadBytes)} per file in this project.</p></div><span class="tier-label">Basic</span></div>
      <div class="card-body">
        <form method="POST" action="${projectPrefix}/dashboard/files/upload" enctype="multipart/form-data" class="stack" data-upload-progress>
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <label class="file-drop" for="file-input">
            <input id="file-input" name="file" type="file" required data-file-input>
            <strong>Choose a file</strong>
            <span class="file-name">Choose a file</span>
          </label>
          <div class="field"><label for="file-expiry">Link expires after</label>
            <select id="file-expiry" name="expires_in" class="select">
              ${expiryOptions.map(([v, l]) => `<option value="${escapeHtml(v)}" ${v === '7d' ? 'selected' : ''}>${escapeHtml(l)}</option>`).join("")}
            </select>
          </div>
          <button type="submit" class="btn btn-primary">Upload &amp; get link</button>
          <p class="hint" data-upload-status hidden>Uploading… keep this page open until the link is ready.</p>
        </form>
      </div>
    </section>
    <section class="card" data-search-scope aria-labelledby="file-list-title">
      <div class="card-head"><div><h2 id="file-list-title">Your files</h2><p>${files.length} saved in this project.</p></div></div>
      <div class="toolbar">
        <label class="search-field"><span class="sr-only">Search files</span><input class="input" type="search" data-search placeholder="Search files…"></label>
        <div class="filters" aria-label="Filter files"><button type="button" class="filter-chip" data-filter="active">Active</button><button type="button" class="filter-chip" data-filter="expired">Expired</button></div>
      </div>
      ${files.length ? `
      <div class="card-body"><div class="grid-2">${fileListHtml}</div></div>
      <p class="search-empty" data-search-empty hidden>No files match your search or filter.</p>
      ` : `
      <div class="empty"><strong>No files yet</strong><p>Upload one above to get a link you can share.</p></div>
      `}
    </section>
  `;

  return baseLayout({
    title: "Files",
    currentPage: "files",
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

export async function handleFileUpload(request, env, authSession, projectId, ctx) {
  const form = await request.formData();
  if (!validateCsrf(authSession, form.get("csrf_token"))) {
    return new Response("Invalid CSRF token", { status: 403 });
  }
  const file = form.get("file");
  const expiresIn = String(form.get("expires_in") || "7d");

  let expiresAt = null;
  if (expiresIn !== "never") {
    const m = expiresIn.match(/^(\d+)([smhd])$/) || expiresIn.match(/^(\d+)$/);
    if (m) {
      const n = parseInt(m[1], 10);
      const unit = m[2] || "d";
      const mult = { s: 1000, m: 60000, h: 3600000, d: 86400000 }[unit];
      expiresAt = new Date(Date.now() + n * mult).toISOString();
    }
  }

  const id = crypto.randomUUID();
  const originalName = String(file.name || "upload.bin").replace(/[^A-Za-z0-9._-]+/g, "_").slice(0, 180);
  const token = crypto.randomUUID().replace(/-/g, "");
  const storedName = `${Date.now()}_${token}_${originalName}`;
  const contentType = String(file.type || "application/octet-stream").split(";")[0].trim() || "application/octet-stream";
  const maxBytes = parseInt(env.MAX_UPLOAD_BYTES || "2147483648", 10);

  const arrayBuffer = await file.arrayBuffer();
  const sizeBytes = arrayBuffer.byteLength;
  if (sizeBytes > maxBytes) {
    flash(authSession, `File too large (max ${maxBytes} bytes)`, "error");
    return redirectWithSession(`${ctx.projectPrefix}/files`, authSession, env);
  }

  const hashBuffer = await crypto.subtle.digest("SHA-256", arrayBuffer);
  const sha256 = Array.from(new Uint8Array(hashBuffer)).map((b) => b.toString(16).padStart(2, "0")).join("");

  try {
    await sbInsert(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agent_files", {
      id,
      project_id: projectId,
      token,
      original_name: originalName,
      stored_name: storedName,
      content_type: contentType,
      size_bytes: sizeBytes,
      sha256,
      expires_at: expiresAt,
      download_count: 0,
      created_at: new Date().toISOString(),
    });
  } catch (err) {
    flash(authSession, `Upload failed: ${escapeHtml(err.message)}`, "error");
    return redirectWithSession(`${ctx.projectPrefix}/files`, authSession, env);
  }

  const newFile = {
    record: { original_name: originalName, size_bytes: sizeBytes, token },
    size_label: filesizeformat(sizeBytes),
    download_url: `${ctx.baseUrl}${ctx.projectPrefix}/api/v1/agent/download/${token}`,
    command: `curl -sL "${ctx.baseUrl}${ctx.projectPrefix}/api/v1/agent/download/${token}" -o "${escapeHtml(originalName)}"`,
    expiry_label: expiresAt ? (new Date(expiresAt) <= new Date() ? "Expired" : "Active") : "Active",
  };

  const html = await renderFiles({
    ...ctx,
    supabaseUrl: env.SUPABASE_URL,
    serviceRoleKey: env.SUPABASE_SERVICE_ROLE_KEY,
    projectId,
    newFile,
  });
  return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
}

export async function handleFileDelete(request, env, authSession, projectId, ctx, token) {
  const form = await request.formData();
  if (!validateCsrf(authSession, form.get("csrf_token"))) {
    return new Response("Invalid CSRF token", { status: 403 });
  }
  try {
    await sbDeleteWhere(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agent_files", {
      token: `eq.${token}`,
      project_id: `eq.${projectId}`,
    });
    flash(authSession, "File removed.", "success");
  } catch (_) {
    flash(authSession, "Failed to delete file.", "error");
  }
  return redirectWithSession(`${ctx.projectPrefix}/files`, authSession, env);
}
