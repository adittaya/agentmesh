/**
 * Files page (zero-bandwidth direct-to-storage architecture).
 *
 * Browser uploads PUT bytes directly to Tigris/S3 via presigned URLs (or
 * multipart presigned URLs for large files > 8 MiB) so file bytes NEVER pass
 * through Cloudflare Workers or hit Worker memory / 100 MB request limits.
 * Metadata is indexed in Supabase `agent_files` (and mirrored to S3 meta by
 * the edge worker). Downloads 302-redirect directly to presigned Tigris URLs.
 */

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

function buildDownloadUrl(baseUrl, token) {
  return `${String(baseUrl || "").replace(/\/+$/, "")}/api/v1/agent/download/${encodeURIComponent(token)}`;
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
    const rows = await sbSelect(supabaseUrl, serviceRoleKey, "agent_files", {
      select: "*",
      filters: { project_id: `eq.${projectId}` },
      order: "created_at.desc",
      limit: 200,
    });
    const nowMs = Date.now();
    files = (Array.isArray(rows) ? rows : []).map((f) => {
      const expired = Boolean(f.expires_at && new Date(f.expires_at).getTime() <= nowMs);
      const downloadUrl = buildDownloadUrl(baseUrl, f.token);
      return {
        ...f,
        download_url: downloadUrl,
        command: `curl -sL "${downloadUrl}" -o "${f.original_name}"`,
        expiry_label: expired ? "Expired" : "Active",
        size_label: filesizeformat(f.size_bytes),
      };
    });
  } catch (_) {}

  const expiryOptions = [
    ["1h", "1 hour"],
    ["24h", "24 hours"],
    ["7d", "7 days"],
    ["30d", "30 days"],
    ["90d", "90 days"],
    ["never", "Never"],
  ];

  let newFileHtml = "";
  if (newFile) {
    newFileHtml = `
      <section class="card" aria-labelledby="upload-complete-title">
        <div class="card-head"><div><h2 id="upload-complete-title">Upload complete</h2><p>${escapeHtml(newFile.record.original_name)} · ${escapeHtml(newFile.size_label)} · ${escapeHtml(newFile.expiry_label)}</p></div><span class="status-label status-ok">Ready</span></div>
        <div class="card-body stack">
          <div class="field"><span class="field-label">Download link</span><div class="copy-field"><code>${escapeHtml(newFile.download_url)}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(newFile.download_url)}">Copy</button></div></div>
          <div class="field"><span class="field-label">Command</span><div class="copy-field"><code>${escapeHtml(newFile.command)}</code><button type="button" class="btn btn-sm" data-copy="${escapeHtml(newFile.command)}">Copy</button></div></div>
          <div class="list-actions"><a class="btn btn-sm btn-primary" href="${escapeHtml(newFile.download_url)}" target="_blank" rel="noreferrer">Open download</a></div>
          <p class="hint">Downloads redirect straight to object storage — zero Worker bandwidth used.</p>
        </div>
      </section>
    `;
  }

  const fileListHtml = files.map((f) => `
    <article class="item-card" data-search-row data-category="${f.expiry_label === "Expired" ? "expired" : "active"}" data-search-text="${escapeHtml(f.original_name)} ${escapeHtml(f.content_type || "")} ${f.expiry_label}">
      <div class="item-card-head">
        <strong>${escapeHtml(f.original_name)}</strong>
        <span class="status-label ${f.expiry_label === "Expired" ? "status-bad" : "status-ok"}">${f.expiry_label}</span>
      </div>
      <p class="list-meta">
        <span>${escapeHtml(f.size_label)}</span>
        <span>${f.download_count || 0} download${(f.download_count || 0) === 1 ? "" : "s"}</span>
        <span>Added ${timeago(f.created_at)}</span>
      </p>
      <div class="list-actions">
        <button type="button" class="btn btn-sm" data-copy="${escapeHtml(f.download_url)}">Link</button>
        <button type="button" class="btn btn-sm" data-copy="${escapeHtml(f.command)}">Command</button>
        <a class="btn btn-sm btn-ghost" href="${escapeHtml(f.download_url)}" target="_blank" rel="noreferrer">Open</a>
        <form method="POST" action="${escapeHtml(projectPrefix)}/dashboard/files/${escapeHtml(f.token)}/delete" data-confirm="Delete ${escapeHtml(f.original_name)}? The download link will stop working.">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <input type="hidden" name="next_url" value="/files">
          <button type="submit" class="icon-btn danger" title="Delete file">Delete</button>
        </form>
      </div>
    </article>
  `).join("");

  const activeCount = files.filter((f) => f.expiry_label === "Active").length;
  const expiredCount = files.length - activeCount;

  const body = `
    ${newFileHtml}
    <header class="page-head">
      <div>
        <p class="eyebrow">Workspace</p>
        <h1>Files</h1>
        <p class="page-subtitle">Direct-to-storage uploads and expiring download links — zero Worker bandwidth or body limits.</p>
      </div>
      <div class="action-row"><a class="btn btn-sm" href="${escapeHtml(projectPrefix)}/mcp">MCP setup</a></div>
    </header>
    <section class="card" aria-labelledby="file-upload-title">
      <div class="card-head">
        <div>
          <h2 id="file-upload-title">Upload a file</h2>
          <p>Up to ${filesizeformat(maxUploadBytes)} per file. Bytes upload directly to Tigris object storage.</p>
        </div>
        <span class="tier-label">Direct S3</span>
      </div>
      <div class="card-body">
        <form id="direct-upload-form" method="POST" action="${escapeHtml(projectPrefix)}/dashboard/files/upload" enctype="multipart/form-data" class="stack"
          data-direct-upload
          data-init-url="${escapeHtml(projectPrefix)}/dashboard/files/init"
          data-complete-url="${escapeHtml(projectPrefix)}/dashboard/files/complete"
          data-presign-url="/api/v1/agent/uploads/init"
          data-presign-complete-url="/api/v1/agent/uploads/complete"
          data-max-bytes="${maxUploadBytes}"
          data-project-id="${escapeHtml(projectId)}">
          <input type="hidden" name="csrf_token" value="${escapeHtml(csrfToken)}">
          <label class="file-drop" for="file-input">
            <input id="file-input" name="file" type="file" required data-file-input>
            <strong>Choose a file</strong>
            <span class="file-name">Choose a file</span>
          </label>
          <div class="field"><label for="file-expiry">Link expires after</label>
            <select id="file-expiry" name="expires_in" class="select">
              ${expiryOptions.map(([v, l]) => `<option value="${escapeHtml(v)}" ${v === "7d" ? "selected" : ""}>${escapeHtml(l)}</option>`).join("")}
            </select>
          </div>
          <div class="field" data-upload-progress-wrap hidden>
            <div style="display:flex;justify-content:space-between;align-items:center;font-size:0.85rem;margin-bottom:0.35rem;">
              <span data-upload-status-text>Preparing direct upload…</span>
              <span data-upload-pct>0%</span>
            </div>
            <div style="height:6px;border-radius:999px;background:var(--border-subtle,rgba(128,128,128,0.2));overflow:hidden;">
              <div data-upload-bar style="height:100%;width:0%;background:var(--accent,#6366f1);transition:width 120ms linear;"></div>
            </div>
          </div>
          <button type="submit" class="btn btn-primary" data-upload-submit>Upload &amp; get link</button>
          <p class="hint" data-upload-result hidden></p>
        </form>
      </div>
    </section>
    <section class="card" id="upload-result-card" hidden aria-labelledby="live-upload-complete-title">
      <div class="card-head"><div><h2 id="live-upload-complete-title">Upload complete</h2><p data-result-meta></p></div><span class="status-label status-ok">Ready</span></div>
      <div class="card-body stack">
        <div class="field"><span class="field-label">Download link</span><div class="copy-field"><code data-result-link></code><button type="button" class="btn btn-sm" data-result-copy-link>Copy</button></div></div>
        <div class="field"><span class="field-label">Command</span><div class="copy-field"><code data-result-cmd></code><button type="button" class="btn btn-sm" data-result-copy-cmd>Copy</button></div></div>
        <div class="list-actions">
          <a class="btn btn-sm btn-primary" data-result-open href="#" target="_blank" rel="noreferrer">Open download</a>
          <a class="btn btn-sm" href="${escapeHtml(projectPrefix)}/files">Refresh list</a>
        </div>
        <p class="hint">Downloads redirect straight to Tigris object storage — zero Worker bandwidth used.</p>
      </div>
    </section>
    <section class="card" data-search-scope aria-labelledby="file-list-title">
      <div class="card-head"><div><h2 id="file-list-title">Your files</h2><p>${activeCount} active${expiredCount ? ` · ${expiredCount} expired` : ""} in this project.</p></div></div>
      <div class="toolbar">
        <label class="search-field"><span class="sr-only">Search files</span><input class="input" type="search" data-search placeholder="Search files…"></label>
        <div class="filters" aria-label="Filter files"><button type="button" class="filter-chip" data-filter="active">Active</button><button type="button" class="filter-chip" data-filter="expired">Expired</button></div>
      </div>
      ${files.length ? `
      <div class="card-body"><div class="grid-2">${fileListHtml}</div></div>
      <p class="search-empty" data-search-empty hidden>No files match your search or filter.</p>
      ` : `
      <div class="empty"><strong>No files yet</strong><p>Upload one above to get a direct download link.</p></div>
      `}
    </section>
    <script>
      (function () {
        const form = document.querySelector("[data-direct-upload]");
        if (!form) return;
        const input = form.querySelector("[data-file-input]");
        const expiry = form.querySelector("#file-expiry");
        const csrfInput = form.querySelector('input[name="csrf_token"]');
        const submitBtn = form.querySelector("[data-upload-submit]");
        const progWrap = form.querySelector("[data-upload-progress-wrap]");
        const statusText = form.querySelector("[data-upload-status-text]");
        const pctText = form.querySelector("[data-upload-pct]");
        const bar = form.querySelector("[data-upload-bar]");
        const errHint = form.querySelector("[data-upload-result]");
        const resultCard = document.getElementById("upload-result-card");
        const maxBytes = parseInt(form.dataset.maxBytes || "2147483648", 10);
        const MULTIPART_THRESHOLD = 16 * 1024 * 1024;
        const PART_SIZE = 16 * 1024 * 1024;

        function fmtBytes(n) {
          const units = ["B", "KiB", "MiB", "GiB"];
          let i = 0, v = Number(n || 0);
          while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
          return v.toFixed(i ? 1 : 0) + " " + units[i];
        }
        function setProgress(pct, msg) {
          progWrap.hidden = false;
          const clamped = Math.max(0, Math.min(100, Math.round(pct)));
          bar.style.width = clamped + "%";
          pctText.textContent = clamped + "%";
          if (msg) statusText.textContent = msg;
        }
        function showError(msg) {
          errHint.hidden = false;
          errHint.style.color = "var(--danger, #dc2626)";
          errHint.textContent = msg;
        }
        function putWithProgress(url, blob, contentType, onProgress) {
          return new Promise((resolve, reject) => {
            const xhr = new XMLHttpRequest();
            xhr.open("PUT", url, true);
            if (contentType) xhr.setRequestHeader("Content-Type", contentType);
            xhr.upload.onprogress = (ev) => {
              if (ev.lengthComputable && onProgress) onProgress(ev.loaded, ev.total);
            };
            xhr.onload = () => {
              if (xhr.status >= 200 && xhr.status < 300) {
                resolve({ etag: xhr.getResponseHeader("ETag") || "" });
              } else {
                reject(new Error("Storage upload failed (" + xhr.status + ")"));
              }
            };
            xhr.onerror = () => reject(new Error("Network error uploading directly to storage."));
            xhr.send(blob);
          });
        }

        form.addEventListener("submit", async (e) => {
          const file = input && input.files && input.files[0];
          if (!file) return;
          e.preventDefault();
          errHint.hidden = true;
          resultCard.hidden = true;

          if (file.size > maxBytes) {
            showError("File too large (" + fmtBytes(file.size) + "). Max is " + fmtBytes(maxBytes) + ".");
            return;
          }

          submitBtn.disabled = true;
          const origLabel = submitBtn.textContent;
          submitBtn.textContent = "Uploading…";

          try {
            const csrf = csrfInput ? csrfInput.value : "";
            const expVal = expiry ? expiry.value : "7d";
            const ct = file.type || "application/octet-stream";

            if (file.size > MULTIPART_THRESHOLD) {
              setProgress(2, "Initializing multipart direct upload…");
              const mpInit = await fetch("/api/v1/agent/uploads/multipart/init", {
                method: "POST",
                headers: { "content-type": "application/json" },
                body: JSON.stringify({
                  filename: file.name,
                  content_type: ct,
                  size_bytes: file.size,
                  part_size_bytes: PART_SIZE,
                  expires_in: expVal,
                  project_id: form.dataset.projectId || "default",
                }),
              });
              const mpData = await mpInit.json();
              if (!mpInit.ok) throw new Error(mpData?.error?.message || "Multipart init failed");

              const parts = [];
              let uploadedTotal = 0;
              for (const p of mpData.parts) {
                const start = (p.part_number - 1) * mpData.part_size_bytes;
                const end = Math.min(start + mpData.part_size_bytes, file.size);
                const slice = file.slice(start, end);
                const res = await putWithProgress(p.url, slice, "", (loaded) => {
                  const overall = ((uploadedTotal + loaded) / file.size) * 95;
                  setProgress(overall, "Uploading part " + p.part_number + " of " + mpData.parts.length + " directly to storage…");
                });
                uploadedTotal += slice.size;
                parts.push({ part_number: p.part_number, etag: res.etag });
              }

              setProgress(97, "Finalizing multipart upload…");
              const mpComp = await fetch("/api/v1/agent/uploads/multipart/complete", {
                method: "POST",
                headers: { "content-type": "application/json" },
                body: JSON.stringify({
                  token: mpData.token,
                  upload_id: mpData.upload_id,
                  parts,
                  size_bytes: file.size,
                }),
              });
              const compData = await mpComp.json();
              if (!mpComp.ok) throw new Error(compData?.error?.message || "Multipart complete failed");

              const metaRes = await fetch(form.dataset.completeUrl, {
                method: "POST",
                headers: { "content-type": "application/json" },
                body: JSON.stringify({
                  csrf_token: csrf,
                  token: mpData.token,
                  original_name: file.name,
                  stored_name: mpData.key || mpData.stored_name || "",
                  content_type: ct,
                  size_bytes: file.size,
                  expires_in: expVal,
                }),
              });
              const meta = await metaRes.json();
              if (!metaRes.ok) throw new Error(meta?.error || "Failed to save file metadata");
              showDone(meta, file.name, file.size);
            } else {
              setProgress(5, "Requesting direct upload URL…");
              const initFd = new FormData();
              initFd.append("filename", file.name);
              initFd.append("content_type", ct);
              initFd.append("size_bytes", String(file.size));
              initFd.append("expires_in", expVal);
              initFd.append("project_id", form.dataset.projectId || "default");
              const initRes = await fetch(form.dataset.presignUrl, { method: "POST", body: initFd });
              const initData = await initRes.json();
              if (!initRes.ok) throw new Error(initData?.error?.message || "Could not prepare upload URL");

              setProgress(10, "Uploading directly to object storage…");
              await putWithProgress(initData.upload.url, file, "", (loaded, total) => {
                setProgress(10 + (loaded / total) * 85, "Uploading directly to object storage (" + fmtBytes(loaded) + " / " + fmtBytes(total) + ")…");
              });

              setProgress(96, "Finalizing upload…");
              const compFd = new FormData();
              compFd.append("token", initData.token);
              compFd.append("size_bytes", String(file.size));
              await fetch(form.dataset.presignCompleteUrl, { method: "POST", body: compFd });

              const metaRes = await fetch(form.dataset.completeUrl, {
                method: "POST",
                headers: { "content-type": "application/json" },
                body: JSON.stringify({
                  csrf_token: csrf,
                  token: initData.token,
                  original_name: file.name,
                  stored_name: initData.stored_name || "",
                  content_type: ct,
                  size_bytes: file.size,
                  expires_in: expVal,
                }),
              });
              const meta = await metaRes.json();
              if (!metaRes.ok) throw new Error(meta?.error || "Failed to save file metadata");
              showDone(meta, file.name, file.size);
            }
          } catch (err) {
            showError(err.message || "Upload failed.");
            setProgress(0, "Upload failed");
          } finally {
            submitBtn.disabled = false;
            submitBtn.textContent = origLabel;
          }
        });

        function showDone(meta, name, size) {
          setProgress(100, "Upload complete!");
          const dlUrl = meta.download_url;
          const cmd = 'curl -sL "' + dlUrl + '" -o "' + name + '"';
          resultCard.hidden = false;
          resultCard.querySelector("[data-result-meta]").textContent = name + " · " + fmtBytes(size) + " · " + (meta.expiry_label || "Active");
          resultCard.querySelector("[data-result-link]").textContent = dlUrl;
          resultCard.querySelector("[data-result-cmd]").textContent = cmd;
          resultCard.querySelector("[data-result-open]").setAttribute("href", dlUrl);
          resultCard.querySelector("[data-result-copy-link]").setAttribute("data-copy", dlUrl);
          resultCard.querySelector("[data-result-copy-cmd]").setAttribute("data-copy", cmd);
          resultCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
      })();
    </script>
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

function parseExpiryIso(expiresIn) {
  const val = String(expiresIn || "7d").trim().toLowerCase();
  if (!val || val === "never") return null;
  const m = val.match(/^(\d+)([smhd])$/) || val.match(/^(\d+)$/);
  if (!m) return new Date(Date.now() + 7 * 86400000).toISOString();
  const n = parseInt(m[1], 10);
  const unit = m[2] || "d";
  const mult = { s: 1000, m: 60000, h: 3600000, d: 86400000 }[unit];
  return new Date(Date.now() + n * mult).toISOString();
}

function safeFilename(name) {
  return String(name || "upload.bin").split(/[\\/]/).pop().replace(/[^A-Za-z0-9._-]+/g, "_").slice(0, 180) || "upload.bin";
}

/**
 * Registers metadata in Supabase `agent_files` AFTER the browser has uploaded
 * bytes directly to Tigris/S3 via presigned PUT or multipart PUT.
 * Never buffers file bytes inside the Worker.
 */
export async function handleFileComplete(request, env, authSession, projectId, ctx) {
  let body = {};
  try {
    body = await request.json();
  } catch {
    return new Response(JSON.stringify({ error: "Invalid JSON body" }), {
      status: 400,
      headers: { "content-type": "application/json" },
    });
  }
  if (!validateCsrf(authSession, body.csrf_token)) {
    return new Response(JSON.stringify({ error: "Invalid CSRF token" }), {
      status: 403,
      headers: { "content-type": "application/json" },
    });
  }
  const token = String(body.token || "").trim();
  if (!token || !/^[A-Za-z0-9_-]{8,128}$/.test(token)) {
    return new Response(JSON.stringify({ error: "Valid upload token is required" }), {
      status: 400,
      headers: { "content-type": "application/json" },
    });
  }
  const originalName = safeFilename(body.original_name || "upload.bin");
  const storedName = String(body.stored_name || `${Date.now()}_${token}_${originalName}`).slice(0, 260);
  const contentType = String(body.content_type || "application/octet-stream").split(";")[0].trim().slice(0, 120) || "application/octet-stream";
  const sizeBytes = Math.max(0, parseInt(String(body.size_bytes || "0"), 10) || 0);
  const sha256 = String(body.sha256 || "").replace(/[^0-9a-fA-F]/g, "").slice(0, 64);
  const expiresAt = parseExpiryIso(body.expires_in);

  try {
    await sbInsert(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "agent_files", {
      id: crypto.randomUUID(),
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
    return new Response(JSON.stringify({ error: err.message || "Database error" }), {
      status: 500,
      headers: { "content-type": "application/json" },
    });
  }

  const downloadUrl = buildDownloadUrl(ctx.baseUrl, token);
  return new Response(JSON.stringify({
    ok: true,
    token,
    original_name: originalName,
    size_bytes: sizeBytes,
    download_url: downloadUrl,
    expiry_label: expiresAt ? "Active" : "Active",
  }), {
    status: 201,
    headers: { "content-type": "application/json" },
  });
}

/**
 * Legacy form-POST fallback (never buffers full bytes into Worker memory).
 * Directs callers to the zero-bandwidth presigned upload flow.
 */
export async function handleFileUpload(request, env, authSession, projectId, ctx) {
  const form = await request.formData();
  if (!validateCsrf(authSession, form.get("csrf_token"))) {
    return new Response("Invalid CSRF token", { status: 403 });
  }
  flash(
    authSession,
    "Enable JavaScript to upload directly to object storage with zero Worker bandwidth limits, or use POST /api/v1/agent/uploads/init for API uploads.",
    "error"
  );
  return redirectWithSession(`${ctx.projectPrefix}/files`, authSession, env);
}

export async function handleFileDelete(request, env, authSession, projectId, ctx, token) {
  const form = await request.formData();
  if (!validateCsrf(authSession, form.get("csrf_token"))) {
    return new Response("Invalid CSRF token", { status: 403 });
  }
  try {
    // Also remove the underlying Tigris object via the edge worker
    const delOrigin = ctx.baseUrl || env.PUBLIC_BASE_URL || "https://agentmesh-aoq.pages.dev";
    try {
      await fetch(`${delOrigin.replace(/\/+$/, "")}/Collab/MCP`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: 1,
          method: "tools/call",
          params: { name: "artifact_delete", arguments: { token } },
        }),
      });
    } catch (_) {}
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
