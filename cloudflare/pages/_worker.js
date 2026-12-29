import { AwsClient } from 'aws4fetch';
import { handleConsoleApi, consoleAsset, handleGoogleStart, handleGoogleCallback } from './lib/edge_console.js';
/* Cloudflare Worker: AgentMesh public front door.
 *
 * - Proxies most requests to the application backend (Render) preserving
 *   methods/headers/cookies/redirects/streaming bodies.
 * - Handles direct-to-Tigris (S3-compatible) presigned artifact endpoints on the
 *   edge so large file bytes never pass through Render/Worker bandwidth.
 *   Gemini MCP orchestrates small JSON; Colab uploads/downloads bytes directly.
 */

async function hmac(key, data) {
  const cryptoKey = await crypto.subtle.importKey('raw', key, { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  return new Uint8Array(await crypto.subtle.sign('HMAC', cryptoKey, data));
}
async function sha256Hex(str) {
  const buf = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(str));
  return Array.from(new Uint8Array(buf)).map(b=>b.toString(16).padStart(2,'0')).join('');
}
function hex(buf) { return Array.from(new Uint8Array(buf)).map(b=>b.toString(16).padStart(2,'0')).join(''); }
async function getSignatureKey(secret, dateStamp, region, service) {
  const kDate = await hmac(new TextEncoder().encode('AWS4' + secret), new TextEncoder().encode(dateStamp));
  const kRegion = await hmac(kDate, new TextEncoder().encode(region));
  const kService = await hmac(kRegion, new TextEncoder().encode(service));
  return await hmac(kService, new TextEncoder().encode('aws4_request'));
}
function uriEncode(str) {
  return encodeURIComponent(str).replace(/[!'()*]/g, c => '%' + c.charCodeAt(0).toString(16).toUpperCase());
}
function encodePath(path) {
  return path.split('/').map(uriEncode).join('/');
}
async function presignV4(env, method, key, expiresIn = 3600, extraQuery = {}) {
  const endpoint = String(env.S3_ENDPOINT_URL || '').replace(/\/+$/, '');
  const bucket = env.S3_BUCKET;
  const region = env.S3_REGION || 'auto';
  const service = 's3';
  const accessKey = env.S3_ACCESS_KEY_ID;
  const secretKey = env.S3_SECRET_ACCESS_KEY;
  const forcePathStyle = String(env.S3_FORCE_PATH_STYLE || 'true').toLowerCase() !== 'false';

  const u = new URL(endpoint);
  let host = u.host;
  let canonicalUri;
  if (forcePathStyle) {
    canonicalUri = '/' + encodeURIComponent(bucket) + '/' + encodePath(key);
  } else {
    host = `${bucket}.${host}`;
    canonicalUri = '/' + encodePath(key);
  }

  const now = new Date();
  const amzDate = now.toISOString().replace(/[:-]|\.\d{3}/g, ''); // YYYYMMDDTHHMMSSZ
  const dateStamp = amzDate.slice(0,8);
  const credentialScope = `${dateStamp}/${region}/${service}/aws4_request`;
  const credential = `${accessKey}/${credentialScope}`;

  // Query params must be sorted
  const qp = new URLSearchParams();
  qp.set('X-Amz-Algorithm', 'AWS4-HMAC-SHA256');
  qp.set('X-Amz-Credential', credential);
  qp.set('X-Amz-Date', amzDate);
  qp.set('X-Amz-Expires', String(expiresIn));
  qp.set('X-Amz-SignedHeaders', 'host');
  for (const [k, v] of Object.entries(extraQuery || {})) qp.set(k, String(v));
  // sort
  // Byte-order sort (S3 canonical query); localeCompare would mis-order
  // mixed-case keys such as partNumber vs X-Amz-* and break signatures.
  const sorted = Array.from(qp.entries()).sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0));
  const canonicalQuery = sorted.map(([k,v]) => `${uriEncode(k)}=${uriEncode(v)}`).join('&');

  const canonicalHeaders = `host:${host}\n`;
  const signedHeaders = 'host';
  const payloadHash = 'UNSIGNED-PAYLOAD';
  const canonicalRequest = [method, canonicalUri, canonicalQuery, canonicalHeaders, signedHeaders, payloadHash].join('\n');
  const hashedRequest = await sha256Hex(canonicalRequest);
  const stringToSign = ['AWS4-HMAC-SHA256', amzDate, credentialScope, hashedRequest].join('\n');
  const signingKey = await getSignatureKey(secretKey, dateStamp, region, service);
  const signature = hex(await hmac(signingKey, new TextEncoder().encode(stringToSign)));

  const finalQuery = canonicalQuery + `&X-Amz-Signature=${signature}`;
  return `${u.protocol}//${host}${canonicalUri}?${finalQuery}`;
}

const REWRITABLE_TYPE =
  /^(?:text\/(?:html|plain|markdown|css)|application\/(?:json|javascript|xhtml\+xml|xml))/i;

const MAX_REWRITE_BYTES = 2 * 1024 * 1024; // Never buffer >2 MiB responses in _worker.js

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'content-type': 'application/json; charset=utf-8' },
  });
}

function publicOrigin(url) {
  return `${url.protocol}//${url.host}`;
}

function aliasesFor(env, backend) {
  const values = [backend?.origin].filter(Boolean);
  for (const value of String(env.LEGACY_ORIGINS || '').split(',')) {
    const trimmed = value.trim().replace(/\/+$/, '');
    if (trimmed) values.push(trimmed);
  }
  return [...new Set(values)];
}

export function rewriteText(text, aliases, frontendOrigin) {
  let result = text;
  for (const alias of aliases) {
    if (!alias || alias === frontendOrigin) continue;
    result = result.replaceAll(alias, (match, offset, whole) => {
      const after = whole.slice(offset + match.length, offset + match.length + 90);
      // Client-facing AI API URLs intentionally point at the direct backend
      // origin: Cloudflare BIC on *.pages.dev blocks Python-urllib and absent
      // User-Agent with 403 / error 1010. Keep those URLs in the copy buttons,
      // setup snippets and profile base URL cards.
      if (/^\/v1(?:\/|\?|"|'|<|\s|$)/.test(after)
        || /^\/p\/[A-Za-z0-9_-]+\/[A-Za-z0-9_-]+\/v1(?:\/|\?|"|'|<|\s|$)/.test(after)) {
        return match;
      }
      return frontendOrigin;
    });
  }
  return result;
}

function rewriteLocation(value, aliases, frontendOrigin) {
  try {
    const location = new URL(value);
    if (aliases.includes(location.origin)) {
      return `${frontendOrigin}${location.pathname}${location.search}${location.hash}`;
    }
  } catch {
    // Relative Location headers already resolve against the public origin.
  }
  return value;
}

async function proxyResponse(response, requestUrl, aliases) {
  const headers = new Headers(response.headers);
  const frontendOrigin = publicOrigin(requestUrl);

  for (const name of [...headers.keys()]) {
    if (/^(?:rndr-|x-render-)/i.test(name)) headers.delete(name);
  }

  const location = headers.get('location');
  if (location) headers.set('location', rewriteLocation(location, aliases, frontendOrigin));

  const contentType = headers.get('content-type') || '';
  const contentLength = parseInt(headers.get('content-length') || '0', 10) || 0;
  const canRewrite =
    response.body !== null &&
    response.status !== 204 &&
    response.status !== 304 &&
    REWRITABLE_TYPE.test(contentType) &&
    contentLength <= MAX_REWRITE_BYTES &&
    aliases.some((alias) => alias && alias !== frontendOrigin);

  if (!canRewrite) {
    return new Response(response.body, { status: response.status, statusText: response.statusText, headers });
  }

  const text = await response.text();
  const rewritten = rewriteText(text, aliases, frontendOrigin);
  headers.delete('content-length');
  headers.delete('content-encoding');
  headers.delete('etag');
  headers.delete('last-modified');
  return new Response(rewritten, { status: response.status, statusText: response.statusText, headers });
}

function s3Configured(env) {
  return !!(env.S3_ENDPOINT_URL && env.S3_ACCESS_KEY_ID && env.S3_SECRET_ACCESS_KEY && env.S3_BUCKET);
}
function s3Missing(env) {
  const missing = [];
  for (const k of ['S3_ENDPOINT_URL','S3_ACCESS_KEY_ID','S3_SECRET_ACCESS_KEY','S3_BUCKET']) {
    if (!env[k]) missing.push(k);
  }
  return missing;
}

function s3Client(env) {
  return new AwsClient({
    accessKeyId: env.S3_ACCESS_KEY_ID,
    secretAccessKey: env.S3_SECRET_ACCESS_KEY,
    service: 's3',
    region: env.S3_REGION || 'auto',
  });
}

function encodeKey(key) {
  return key.split('/').map((p) => encodeURIComponent(p)).join('/');
}

function objectUrl(env, key) {
  const base = String(env.S3_ENDPOINT_URL || '').replace(/\/+$/, '');
  const bucket = env.S3_BUCKET;
  const forcePathStyle = String(env.S3_FORCE_PATH_STYLE || 'true').toLowerCase() !== 'false';
  if (forcePathStyle) return `${base}/${encodeURIComponent(bucket)}/${encodeKey(key)}`;
  const u = new URL(base);
  u.hostname = `${bucket}.${u.hostname}`;
  u.pathname = `/${encodeKey(key)}`;
  return u.toString();
}

async function presign(env, method, key, expiresIn = 3600, _extraHeaders = {}, extraQuery = {}) {
  return await presignV4(env, method, key, expiresIn, extraQuery);
}

function parseExpiresIn(raw, defaultDays = 7) {
  const v = String(raw || `${defaultDays}d`).trim().toLowerCase();
  if (!v || v === 'never') return null;
  const m = v.match(/^(\d+)\s*([smhd])$/) || v.match(/^(\d+)$/);
  if (!m) throw new Error('Invalid expires_in. Use 30m, 24h, 7d, or never.');
  const n = parseInt(m[1], 10);
  const unit = m[2] || 'd';
  const mult = { s: 1000, m: 60000, h: 3600000, d: 86400000 }[unit];
  return new Date(Date.now() + n * mult).toISOString();
}

function safeName(name) {
  const base = String(name || 'upload.bin').split(/[\\/]/).pop() || 'upload.bin';
  return base.replace(/[^A-Za-z0-9._-]+/g, '_').slice(0, 180) || 'upload.bin';
}

function safeContentType(v) {
  const ct = String(v || 'application/octet-stream').split(';')[0].trim();
  return ct && ct.length <= 120 ? ct : 'application/octet-stream';
}

function token() {
  const bytes = crypto.getRandomValues(new Uint8Array(24));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

async function ensureSchema(env) {
  if (!env.DB) return;
  try {
    await env.DB.prepare(`CREATE TABLE IF NOT EXISTS agent_files (
      token TEXT PRIMARY KEY,
      project_id TEXT NOT NULL DEFAULT 'default',
      original_name TEXT NOT NULL,
      stored_name TEXT NOT NULL,
      content_type TEXT NOT NULL,
      size_bytes INTEGER NOT NULL DEFAULT 0,
      sha256 TEXT NOT NULL DEFAULT '',
      expires_at TEXT,
      created_at TEXT NOT NULL
    )`).run();
  } catch (_) {}
}

function metaKey(token) { return `__agentmesh_meta/${token}.json`; }

async function putMeta(env, record) {
  // Store metadata as JSON object in S3 (no D1 required). Also best-effort D1.
  // D1 is the primary read path for the edge; S3 metadata is the durable
  // fallback. The upsert keeps columns the edge does not own (id, counters)
  // intact instead of replacing the whole row.
  const body = JSON.stringify(record);
  const url = objectUrl(env, metaKey(record.token));
  const client = s3Client(env);
  await client.fetch(url, { method: 'PUT', headers: { 'content-type': 'application/json' }, body });
  if (env.DB) {
    try {
      await ensureSchema(env);
      await env.DB.prepare(`INSERT INTO agent_files (token, project_id, original_name, stored_name, content_type, size_bytes, sha256, expires_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(token) DO UPDATE SET
          project_id = excluded.project_id,
          original_name = excluded.original_name,
          stored_name = excluded.stored_name,
          content_type = excluded.content_type,
          size_bytes = excluded.size_bytes,
          sha256 = excluded.sha256,
          expires_at = excluded.expires_at,
          created_at = excluded.created_at`)
        .bind(record.token, record.project_id || 'default', record.original_name, record.stored_name, record.content_type, record.size_bytes||0, record.sha256||'', record.expires_at||null, record.created_at).run();
    } catch (_) {}
  }
}

async function getMeta(env, token) {
  // Try D1 first, then S3 metadata object.
  if (env.DB) {
    try {
      const row = await env.DB.prepare(`SELECT * FROM agent_files WHERE token = ?`).bind(token).first();
      if (row) return row;
    } catch (_) {}
  }
  try {
    const url = objectUrl(env, metaKey(token));
    const client = s3Client(env);
    const res = await client.fetch(url, { method: 'GET' });
    if (!res.ok) return null;
    return await res.json();
  } catch (_) {
    return null;
  }
}

async function patchMeta(env, token, patch) {
  const row = await getMeta(env, token);
  if (!row) return null;
  const updated = { ...row, ...patch };
  await putMeta(env, updated);
  return updated;
}

async function listMetaObjects(env, limit = 100, cursor = '') {
  // List metadata JSON objects from S3 (prefix __agentmesh_meta/). Used for
  // artifact management tools. D1 is not required.
  const client = s3Client(env);
  const max = Math.min(Math.max(parseInt(String(limit || 100), 10) || 100, 1), 1000);
  const endpoint = String(env.S3_ENDPOINT_URL || 'https://fly.storage.tigris.dev').replace(/\/+$/, '');
  const bucket = env.S3_BUCKET || '';
  const forcePathStyle = String(env.S3_FORCE_PATH_STYLE || 'true').toLowerCase() !== 'false';
  const url = forcePathStyle
    ? new URL(`${endpoint}/${encodeURIComponent(bucket)}`)
    : new URL(`${new URL(endpoint).protocol}//${bucket}.${new URL(endpoint).host}/`);
  url.searchParams.set('list-type', '2');
  url.searchParams.set('prefix', '__agentmesh_meta/');
  url.searchParams.set('max-keys', String(max));
  if (cursor) url.searchParams.set('continuation-token', cursor);
  const res = await client.fetch(url.toString(), { method: 'GET' });
  if (!res.ok) {
    // fallback: D1
    if (env.DB) {
      try {
        await ensureSchema(env);
        const rows = await env.DB.prepare(`SELECT token FROM agent_files ORDER BY created_at DESC LIMIT ?`).bind(max).all();
        const items = (rows?.results || []).map(r => ({ key: metaKey(r.token) }));
        return { items, is_truncated: false, next_cursor: '' };
      } catch (_) {}
    }
    return { items: [], is_truncated: false, next_cursor: '' };
  }
  const text = await res.text();
  // Minimal XML parse (no DOMParser in workers by default? it exists in some runtimes; be safe with regex)
  const items = [];
  const keyRe = /<Key>([^<]+)<\/Key>/g;
  let m;
  while ((m = keyRe.exec(text)) !== null) items.push({ key: m[1].replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>') });
  const truncated = /<IsTruncated>true<\/IsTruncated>/.test(text);
  const next = (text.match(/<NextContinuationToken>([^<]+)<\/NextContinuationToken>/) || [,''])[1];
  return { items, is_truncated: truncated, next_cursor: next };
}

async function deleteArtifact(env, token) {
  const meta = await getMeta(env, token);
  if (!meta) return { ok: false, error: 'not_found', token };
  const client = s3Client(env);
  const deleted = [];
  if (meta.stored_name) {
    try { const r = await client.fetch(objectUrl(env, meta.stored_name), { method: 'DELETE' }); if (r.ok || r.status === 404) deleted.push(meta.stored_name); } catch (_) {}
  }
  try { const r = await client.fetch(objectUrl(env, metaKey(token)), { method: 'DELETE' }); if (r.ok || r.status === 404) deleted.push(metaKey(token)); } catch (_) {}
  if (env.DB) { try { await env.DB.prepare(`DELETE FROM agent_files WHERE token = ?`).bind(token).run(); } catch (_) {} }
  return { ok: true, token, deleted, filename: meta.original_name || '', size_bytes: meta.size_bytes || 0 };
}

async function handlePresign(request, env, url) {
  if (!s3Configured(env)) {
    return json({ error: { code: 's3_not_configured', message: 'S3/Tigris storage is not configured on the Cloudflare worker.', missing: s3Missing(env) } }, 503);
  }
  const form = await request.formData().catch(() => null);
  const get = (k, d = '') => (form?.get(k) ?? url.searchParams.get(k) ?? d);
  const filename = safeName(get('filename', 'upload.bin'));
  const contentType = safeContentType(get('content_type', 'application/octet-stream'));
  const sizeBytes = parseInt(String(get('size_bytes', '0') || '0'), 10) || 0;
  const projectId = String(get('project_id', 'default') || 'default').slice(0, 120);
  const expiresAt = parseExpiresIn(get('expires_in', '7d'), 7);
  const maxBytes = parseInt(String(env.MAX_UPLOAD_BYTES || '2147483648'), 10);
  if (sizeBytes > maxBytes) return json({ error: { code: 'file_too_large', message: `size_bytes exceeds ${maxBytes}` } }, 413);

  const t = token();
  const storedName = `${Date.now()}_${t}_${filename}`;
  const uploadUrl = await presign(env, 'PUT', storedName, 3600, { 'content-type': contentType });
  const downloadUrl = `${publicOrigin(url)}/api/v1/agent/download/${t}`;

  const record = { token: t, project_id: projectId, original_name: filename, stored_name: storedName, content_type: contentType, size_bytes: sizeBytes, sha256: '', expires_at: expiresAt, created_at: new Date().toISOString() };
  await putMeta(env, record);

  return json({
    token: t,
    artifact_id: t,
    stored_name: storedName,
    project_id: projectId,
    upload: { provider: 's3', method: 'PUT', url: uploadUrl, headers: {}, expires_in_seconds: 3600 },
    download_url: downloadUrl,
    expires_at: expiresAt,
    max_bytes: maxBytes,
    note: 'Upload bytes directly to upload.url via HTTP PUT (zero Worker body buffering). Do not add extra headers unless required. Then call complete endpoint.',
  }, 201);
}

async function handleMultipartInit(request, env, url) {
  if (!s3Configured(env)) {
    return json({ error: { code: 's3_not_configured', message: 'S3/Tigris storage is not configured.', missing: s3Missing(env) } }, 503);
  }
  const body = await request.json().catch(() => ({}));
  const filename = safeName(body.filename || 'upload.bin');
  const contentType = safeContentType(body.content_type || 'application/octet-stream');
  const sizeBytes = parseInt(String(body.size_bytes || '0'), 10) || 0;
  const projectId = String(body.project_id || 'default').slice(0, 120);
  const maxBytes = parseInt(String(env.MAX_UPLOAD_BYTES || '2147483648'), 10);
  if (sizeBytes > maxBytes) {
    return json({ error: { code: 'file_too_large', message: `size_bytes exceeds ${maxBytes}` } }, 413);
  }
  const minPart = 5 * 1024 * 1024;
  let partSize = parseInt(String(body.part_size_bytes || String(16 * 1024 * 1024)), 10) || 16 * 1024 * 1024;
  if (partSize < minPart) partSize = minPart;
  let partCount;
  if (sizeBytes > 0) {
    partCount = Math.ceil(sizeBytes / partSize);
    if (partCount > 1000) {
      partSize = Math.ceil(Math.ceil(sizeBytes / 1000) / (1024 * 1024)) * 1024 * 1024;
      partCount = Math.ceil(sizeBytes / partSize);
    }
  } else {
    partCount = Math.max(1, Math.min(parseInt(String(body.part_count || '1'), 10) || 1, 1000));
  }
  const t = token();
  const storedName = `${Date.now()}_${t}_${filename}`;
  const client = s3Client(env);
  const createRes = await client.fetch(`${objectUrl(env, storedName)}?uploads`, {
    method: 'POST', headers: { 'content-type': contentType },
  });
  const createText = await createRes.text();
  const upMatch = createText.match(/<UploadId>([^<]+)<\/UploadId>/);
  if (!createRes.ok || !upMatch) {
    return json({ error: { code: 'multipart_init_failed', message: `Multipart init failed (${createRes.status})` } }, 502);
  }
  const uploadId = upMatch[1];
  const expiresAt = parseExpiresIn(body.expires_in || '7d', 7);
  const record = {
    token: t,
    project_id: projectId,
    original_name: filename,
    stored_name: storedName,
    content_type: contentType,
    size_bytes: sizeBytes,
    sha256: '',
    expires_at: expiresAt,
    created_at: new Date().toISOString(),
    upload_id: uploadId,
  };
  await putMeta(env, record);
  const parts = [];
  for (let n = 1; n <= partCount; n += 1) {
    parts.push({ part_number: n, url: await presign(env, 'PUT', storedName, 3600, {}, { partNumber: String(n), uploadId }) });
  }
  return json({
    token: t,
    artifact_id: t,
    upload_id: uploadId,
    key: storedName,
    stored_name: storedName,
    filename,
    part_size_bytes: partSize,
    parts,
    download_url: `${publicOrigin(url)}/api/v1/agent/download/${t}`,
    expires_at: expiresAt,
  }, 201);
}

async function handleMultipartComplete(request, env, url) {
  if (!s3Configured(env)) {
    return json({ error: { code: 's3_not_configured', message: 'S3/Tigris storage is not configured.', missing: s3Missing(env) } }, 503);
  }
  const body = await request.json().catch(() => ({}));
  const t = String(body.token || '');
  if (!t) return json({ error: { code: 'missing_token', message: 'token is required' } }, 400);
  const row = await getMeta(env, t);
  if (!row) return json({ error: { code: 'not_found', message: 'Upload not found.' } }, 404);
  const uploadId = String(body.upload_id || row.upload_id || '');
  if (!uploadId) return json({ error: { code: 'missing_upload_id', message: 'upload_id is required' } }, 400);
  const rawParts = Array.isArray(body.parts) ? body.parts : [];
  const parts = rawParts
    .map((p) => ({ part_number: parseInt(String(p?.part_number ?? p?.PartNumber ?? '0'), 10) || 0, etag: String(p?.etag ?? p?.ETag ?? '') }))
    .filter((p) => p.part_number >= 1 && p.etag)
    .sort((a, b) => a.part_number - b.part_number);
  if (!parts.length) return json({ error: { code: 'missing_parts', message: 'parts with part_number and etag are required' } }, 400);
  const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const xml = `<?xml version="1.0" encoding="UTF-8"?><CompleteMultipartUpload>${parts.map((p) => `<Part><PartNumber>${p.part_number}</PartNumber><ETag>${esc(p.etag)}</ETag></Part>`).join('')}</CompleteMultipartUpload>`;
  const client = s3Client(env);
  const res = await client.fetch(`${objectUrl(env, row.stored_name)}?uploadId=${encodeURIComponent(uploadId)}`, {
    method: 'POST', headers: { 'content-type': 'application/xml' }, body: xml,
  });
  const text = await res.text();
  if (!res.ok || /<Error>/.test(text)) {
    return json({ error: { code: 'multipart_complete_failed', message: `Multipart complete failed (${res.status})` } }, 502);
  }
  const patch = {};
  const sizeBytes = parseInt(String(body.size_bytes || '0'), 10);
  const sha256 = String(body.sha256 || '').slice(0, 64);
  if (sizeBytes > 0) patch.size_bytes = sizeBytes;
  if (sha256) patch.sha256 = sha256;
  const updated = Object.keys(patch).length ? (await patchMeta(env, t, patch)) : row;
  return json({
    ok: true,
    token: t,
    artifact_id: t,
    filename: updated.original_name,
    stored_name: updated.stored_name,
    size_bytes: updated.size_bytes || 0,
    sha256: updated.sha256 || '',
    download_url: `${publicOrigin(url)}/api/v1/agent/download/${t}`,
    expires_at: updated.expires_at || '',
  });
}

async function handleComplete(request, env, url) {
  if (!s3Configured(env)) return json({ error: { code: 's3_not_configured', message: 'S3/Tigris storage is not configured.', missing: s3Missing(env) } }, 503);
  const form = await request.formData().catch(() => null);
  const get = (k, d = '') => String(form?.get(k) ?? url.searchParams.get(k) ?? d);
  const t = get('token');
  if (!t) return json({ error: { code: 'missing_token', message: 'token is required' } }, 400);
  const row = await getMeta(env, t);
  if (!row) return json({ error: { code: 'not_found', message: 'Upload not found.' } }, 404);
  const sizeBytes = parseInt(get('size_bytes', '0') || '0', 10);
  const sha256 = get('sha256', '').slice(0, 64);
  const patch = {};
  if (sizeBytes > 0) patch.size_bytes = sizeBytes;
  if (sha256) patch.sha256 = sha256;
  const updated = Object.keys(patch).length ? (await patchMeta(env, t, patch)) : row;
  return json({
    ok: true,
    token: updated.token,
    artifact_id: updated.token,
    stored_name: updated.stored_name,
    download_url: `${publicOrigin(url)}/api/v1/agent/download/${updated.token}`,
    filename: updated.original_name,
    size_bytes: updated.size_bytes || 0,
    sha256: updated.sha256 || '',
    expires_at: updated.expires_at || '',
  });
}

async function bumpDownload(env, tokenValue) {
  if (!env.DB) return;
  try {
    await env.DB.prepare(`UPDATE agent_files SET download_count = COALESCE(download_count, 0) + 1, last_downloaded_at = ? WHERE token = ?`)
      .bind(new Date().toISOString(), tokenValue).run();
  } catch (_) {}
}

async function handleDownloadUrl(env, url, tokenValue) {
  if (!s3Configured(env)) return json({ error: { code: 's3_not_configured', message: 'S3/Tigris storage is not configured.', missing: s3Missing(env) } }, 503);
  const row = await getMeta(env, tokenValue);
  if (!row) return json({ error: { code: 'not_found', message: 'File not found.' } }, 404);
  if (row.expires_at && new Date(row.expires_at).getTime() <= Date.now()) {
    return json({ error: { code: 'expired', message: 'File has expired.' } }, 410);
  }
  await bumpDownload(env, tokenValue);
  let download = '';
  try { download = await presign(env, 'GET', row.stored_name, 300); } catch {}
  if (!download && env.S3_PUBLIC_URL) download = `${String(env.S3_PUBLIC_URL).replace(/\/+$/, '')}/${encodeKey(row.stored_name)}`;
  if (!download) download = `${publicOrigin(url)}/api/v1/agent/download/${tokenValue}`;
  return json({
    token: row.token,
    artifact_id: row.token,
    filename: row.original_name,
    content_type: row.content_type,
    size_bytes: row.size_bytes || 0,
    sha256: row.sha256 || '',
    expires_at: row.expires_at || '',
    download_url: download,
    direct: !!download,
  });
}

async function handleDirectDownload(env, tokenValue) {
  if (!s3Configured(env)) return null; // fall back to backend
  const row = await getMeta(env, tokenValue);
  if (!row) return null;
  if (row.expires_at && new Date(row.expires_at).getTime() <= Date.now()) return json({ error: { code: 'expired', message: 'File has expired.' } }, 410);
  await bumpDownload(env, tokenValue);
  const signed = await presign(env, 'GET', row.stored_name, 300);
  return Response.redirect(signed, 302);
}

const ARTIFACT_TOOLS = [
  {
    name: 'artifact_upload_init',
    description: 'Create a direct presigned upload URL for a large artifact. Returns small JSON only. Upload bytes directly to upload.url from Google Colab using HTTP PUT (not Gemini curl, not backend). Then call artifact_upload_complete.',
    inputSchema: {
      type: 'object',
      properties: {
        filename: { type: 'string', description: 'Filename to store (e.g. output.zip)' },
        content_type: { type: 'string', description: 'MIME type', default: 'application/octet-stream' },
        size_bytes: { type: 'integer', description: 'Optional file size in bytes' },
        expires_in: { type: 'string', description: 'Expiry (e.g. 30m, 24h, 7d)', default: '7d' },
      },
      required: ['filename'],
    },
  },
  {
    name: 'artifact_upload_complete',
    description: 'Finalize a direct-uploaded artifact after Colab PUT to the presigned URL. Returns compact artifact reference.',
    inputSchema: {
      type: 'object',
      properties: {
        token: { type: 'string', description: 'Artifact token from artifact_upload_init' },
        size_bytes: { type: 'integer', description: 'Final uploaded size in bytes' },
        sha256: { type: 'string', description: 'Optional SHA256 hex' },
      },
      required: ['token'],
    },
  },
  {
    name: 'artifact_get_download_url',
    description: 'Get a direct download URL for an artifact token. Colab should download bytes directly via HTTP GET (not Gemini curl, not backend). Returns compact JSON.',
    inputSchema: {
      type: 'object',
      properties: { token: { type: 'string', description: 'Artifact token' } },
      required: ['token'],
    },
  },
  {
    name: 'artifact_multipart_create',
    description: 'Start a multipart direct upload for very large files. Returns presigned part URLs; PUT each part from Colab, collect ETags, then artifact_multipart_complete. Compact JSON only.',
    inputSchema: {
      type: 'object',
      properties: {
        filename: { type: 'string', description: 'Filename to store' },
        content_type: { type: 'string', description: 'MIME type', default: 'application/octet-stream' },
        expires_in: { type: 'string', description: 'Expiry (e.g. 7d)', default: '7d' },
        size_bytes: { type: 'integer', description: 'Total file size in bytes (auto part count)' },
        part_size_bytes: { type: 'integer', description: 'Part size in bytes (min 5242880)', default: 8388608 },
        part_count: { type: 'integer', description: 'Number of parts when size_bytes omitted (1-1000)' },
      },
      required: ['filename'],
    },
  },
  {
    name: 'artifact_multipart_complete',
    description: 'Assemble a multipart upload from part ETags collected by Colab PUTs.',
    inputSchema: {
      type: 'object',
      properties: {
        token: { type: 'string', description: 'Multipart token' },
        upload_id: { type: 'string', description: 'Upload ID from create' },
        parts: {
          type: 'array',
          description: 'Completed parts',
          items: {
            type: 'object',
            properties: {
              part_number: { type: 'integer', description: 'Part number (1-based)' },
              etag: { type: 'string', description: 'ETag response header from the part PUT' },
            },
            required: ['part_number', 'etag'],
          },
          minItems: 1,
        },
        size_bytes: { type: 'integer', description: 'Final total size in bytes' },
        sha256: { type: 'string', description: 'SHA-256 of complete file' },
      },
      required: ['token', 'upload_id', 'parts'],
    },
  },
  {
    name: 'artifact_multipart_abort',
    description: 'Abort a multipart upload and delete its pending artifact record.',
    inputSchema: {
      type: 'object',
      properties: {
        token: { type: 'string', description: 'Multipart token' },
        upload_id: { type: 'string', description: 'Upload ID from create' },
      },
      required: ['token', 'upload_id'],
    },
  },
  {
    name: 'artifact_list',
    description: 'List stored artifacts (compact metadata) so Gemini can manage storage. Use to find old/large files before cleanup.',
    inputSchema: {
      type: 'object',
      properties: {
        limit: { type: 'integer', description: 'Max items to return (1-200)', default: 50 },
        include_expired: { type: 'boolean', description: 'Include expired artifacts', default: true },
      },
    },
  },
  {
    name: 'artifact_delete',
    description: 'Delete an artifact (S3 object + metadata) by token. Use for storage cleanup.',
    inputSchema: {
      type: 'object',
      properties: { token: { type: 'string', description: 'Artifact token to delete' } },
      required: ['token'],
    },
  },
  {
    name: 'artifact_cleanup_expired',
    description: 'Delete expired artifacts to free storage. Safe cleanup: only deletes artifacts whose expires_at is in the past.',
    inputSchema: {
      type: 'object',
      properties: {
        limit: { type: 'integer', description: 'Max artifacts to scan/delete (1-500)', default: 200 },
        dry_run: { type: 'boolean', description: 'If true, only report what would be deleted', default: false },
      },
    },
  },
  {
    name: 'artifact_storage_stats',
    description: 'Get storage usage stats for artifacts (count/bytes/expired count). Useful before cleanup.',
    inputSchema: { type: 'object', properties: { limit: { type: 'integer', description: 'Max artifacts to scan (1-1000)', default: 500 } } },
  },
  {
    name: 'artifact_update_expiry',
    description: 'Extend or set artifact expiry time (e.g. 30m, 24h, 7d, never).',
    inputSchema: {
      type: 'object',
      properties: {
        token: { type: 'string', description: 'Artifact token' },
        expires_in: { type: 'string', description: 'New expiry (30m, 24h, 7d, never)' },
      },
      required: ['token', 'expires_in'],
    },
  },
  {
    name: 'system_fix_guide',
    description: 'Return a full, ordered troubleshooting and repair guide for AgentMesh MCP, Colab, artifacts/storage, quotas and deployments. Includes safe live diagnostics (no secrets).',
    inputSchema: {
      type: 'object',
      properties: {
        problem: { type: 'string', description: 'Optional symptom/error to prioritize, e.g. "create_runtime quota", "401 on /mcp", "unknown tool".' },
        include_live_checks: { type: 'boolean', description: 'Include non-secret edge/storage diagnostics. Default true.', default: true },
        brief: { type: 'boolean', description: 'Return only the targeted fix and fastest verification steps. Default false.', default: false },
      },
    },
  },
  {
    name: 'agentmesh_system_fix_guide',
    description: 'Alias for system_fix_guide. Full repair guide for AgentMesh MCP/Colab/storage problems.',
    inputSchema: {
      type: 'object',
      properties: {
        problem: { type: 'string', description: 'Optional symptom/error to prioritize.' },
        include_live_checks: { type: 'boolean', description: 'Include non-secret edge/storage diagnostics. Default true.', default: true },
        brief: { type: 'boolean', description: 'Return only the targeted fix and fastest verification steps. Default false.', default: false },
      },
    },
  },
];

function mcpResult(id, result) { return json({ jsonrpc: '2.0', result, id: id ?? null }); }
function mcpError(id, code, message) { return json({ jsonrpc: '2.0', error: { code, message }, id: id ?? null }); }

function humanBytes(value) {
  let n = Number(value || 0);
  if (!Number.isFinite(n) || n <= 0) return '0 B';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i ? 1 : 0)} ${units[i]}`;
}

async function systemFixDiagnostics(env, url, projectId) {
  const checks = {
    generated_at: new Date().toISOString(),
    endpoint: `${publicOrigin(url)}${url.pathname}`,
    project: projectId || 'default',
    edge_worker: 'active',
    d1_bound: !!env.DB,
    backend_proxy_configured: false,
    max_upload_bytes: parseInt(String(env.MAX_UPLOAD_BYTES || '2147483648'), 10) || 2147483648,
    file_ttl_days: parseInt(String(env.FILE_TTL_DAYS || '7'), 10) || 7,
    storage: { configured: s3Configured(env), missing_vars: s3Missing(env) },
  };
  if (checks.storage.configured) {
    try {
      const listed = await listMetaObjects(env, 100, '');
      let count = 0, totalBytes = 0, expiredCount = 0, expiredBytes = 0;
      for (const item of listed.items) {
        const tokenValue = item.key.replace(/^__agentmesh_meta\//, '').replace(/\.json$/, '');
        const meta = await getMeta(env, tokenValue);
        if (!meta) continue;
        count++;
        const size = parseInt(String(meta.size_bytes || 0), 10) || 0;
        totalBytes += size;
        if (meta.expires_at && new Date(meta.expires_at).getTime() <= Date.now()) {
          expiredCount++;
          expiredBytes += size;
        }
      }
      checks.artifacts = {
        scanned: count,
        total_bytes: totalBytes,
        total_human: humanBytes(totalBytes),
        expired_count: expiredCount,
        expired_bytes: expiredBytes,
        expired_human: humanBytes(expiredBytes),
        truncated: listed.is_truncated,
      };
    } catch (err) {
      checks.artifacts = { error: String(err?.message || err) };
    }
  }
  return checks;
}

function targetedSystemFix(problem) {
  const p = String(problem || '').toLowerCase().trim();
  if (!p) return '';
  if (/quota|429|create_runtime|create runtime|rate.?limit/.test(p)) {
    return 'PRIORITY: runtime creation is Google-side quota-limited (observed 2/min/user; free tier has no guaranteed capacity). Do not retry create_runtime rapidly. Reuse an existing runtime from colab_list_runtimes, or start one in the Colab UI/CLI for the same Google account, then call colab_create_session with parent=<runtime name>.';
  }
  if (/401|login|browser|dashboard|\/mcp page/.test(p)) {
    return 'PRIORITY: use POST for MCP JSON-RPC. GET /Collab/MCP is only a status probe. Browser GET /mcp intentionally falls through to the dashboard/login page; 401 there means “not logged into the dashboard”, not “MCP is broken”. For MCP clients use https://agentmesh-aoq.pages.dev/Collab/MCP (or /<project>/Collab/MCP).';
  }
  if (/unknown tool|-32601|tools\/list|not exposed|missing tool/.test(p)) {
    return 'PRIORITY: an unknown tool means the running edge worker/backend is stale. Check tools/list, redeploy the Pages worker (`npx wrangler@4 pages deploy cloudflare/pages --project-name agentmesh --branch main`), then check tools/list again. Do not assume a tool exists only because it is in source.';
  }
  if (/deleteartifact is not defined|listmetaobjects is not defined|artifact.*(list|delete|cleanup|stats)/.test(p)) {
    return 'PRIORITY: these were real stale-deployment bugs; the current edge worker defines deleteArtifact and listMetaObjects. Redeploy the Pages worker and retry. If it still fails, verify the deployment URL matches production.';
  }
  if (/runtime|session|execute_code|marker|invalid argument/.test(p)) {
    return 'PRIORITY: Colab runtime tools are strict. list_runtimes first; create_session uses parent=<runtimes/...>; execute_code uses session OR runtime, never both; nested helper tools also use one target only. If no runtime exists, create/attach it from the Colab UI/CLI for the connected Google account before running code.';
  }
  if (/parallel|run_parallel/.test(p)) {
    return 'PRIORITY: colab_run_parallel tasks must be top-level objects with name/code (or file_token) plus session/runtime; do not nest tool/arguments. Use max_concurrency 2-4 on one session.';
  }
  if (/s3_not_configured|storage|presign|upload|download|artifact|tigris/.test(p)) {
    return 'PRIORITY: artifact bytes must go Colab <-> Tigris directly. Call artifact_upload_init, HTTP PUT bytes to upload.url from Colab/Python, artifact_upload_complete, artifact_get_download_url, then HTTP GET from Colab. Never pass large bytes through Gemini or the backend.';
  }
  return `PRIORITY: no specific matcher for "${String(problem).slice(0, 160)}". Follow the ordered checklist below; start with the live checks and the fastest verification commands.`;
}

function systemFixGuideText(checks, problem, brief) {
  const targeted = targetedSystemFix(problem);
  const storageLine = checks.storage?.configured
    ? `configured (missing vars: ${checks.storage.missing_vars.length ? checks.storage.missing_vars.join(', ') : 'none'})`
    : `NOT configured (missing vars: ${checks.storage.missing_vars.join(', ')})`;
  const artifactLine = checks.artifacts?.error
    ? `artifact scan error: ${checks.artifacts.error}`
    : checks.artifacts
      ? `${checks.artifacts.scanned} scanned, ${checks.artifacts.total_human} total, ${checks.artifacts.expired_count} expired (${checks.artifacts.expired_human})`
      : 'skipped (storage not configured)';

  const header = [
    '# AgentMesh system fix guide',
    '',
    `Generated: ${checks.generated_at}`,
    `Endpoint: ${checks.endpoint}`,
    `Project scope: ${checks.project}`,
    '',
    '## Safe live diagnostics (no secrets)',
    `- Edge worker: ${checks.edge_worker}`,
    `- D1 binding: ${checks.d1_bound ? 'present' : 'absent'}`,
    `- Backend proxy: ${checks.backend_proxy_configured ? 'configured' : 'not configured'}`,
    `- Tigris/S3 storage: ${storageLine}`,
    `- Upload limit: ${humanBytes(checks.max_upload_bytes)}; default TTL: ${checks.file_ttl_days} days`,
    `- Artifacts: ${artifactLine}`,
    '',
  ];

  if (targeted) header.push('## Targeted fix', targeted, '');

  if (brief) {
    return [
      ...header,
      '## Fastest verification',
      '1. `POST initialize` to the MCP URL; expect 200 and `AgentMesh Public MCP`.',
      '2. `POST tools/list`; confirm the tool you need is present.',
      '3. For Colab: `colab_list_runtimes`; reuse a runtime or start one in Colab UI/CLI; `colab_create_session` with `parent=<runtime>`.',
      '4. For files: `artifact_upload_init` -> direct PUT -> `artifact_upload_complete` -> `artifact_get_download_url` -> direct GET; compare SHA-256.',
      '5. If a tool is unknown or broken after a source fix, redeploy the Pages worker and re-check `tools/list`.',
      '',
      'For the full ordered checklist, call this tool with `brief:false`.',
    ].join('\n');
  }

  return [
    ...header,
    '## 1. Confirm the endpoint and transport',
    '- MCP client URL: `https://agentmesh-aoq.pages.dev/Collab/MCP` (default project) or `https://agentmesh-aoq.pages.dev/<project>/Collab/MCP` (project-scoped).',
    '- Use `POST` with JSON-RPC 2.0: `initialize`, `tools/list`, `tools/call`. `notifications/*` receive 204; `ping` returns `{}`.',
    '- `GET /Collab/MCP` is only a status probe. Browser `GET /mcp` falls through to the dashboard/login page; a 401 there is expected before dashboard login and is not an MCP failure.',
    '- If the browser shows raw JSON, check the host: it must be `agentmesh-aoq.pages.dev`, not `mesh-aoq.pages.dev`.',
    '',
    '## 2. Fix Colab account/runtime problems',
    '- Verify auth with `colab_get_subscription` and list capacity with `colab_list_runtimes`. A real response means the AgentMesh credential works; `SUBSCRIPTION_TIER_FREE` is normal for free accounts.',
    '- Runtime creation is Google-side quota-limited (observed 2/min/user for create_runtime) and capacity-gated. Do not retry rapidly. If `429`/`quota exceeded`, wait for the minute window or create one from the Colab UI/CLI for the same Google account.',
    '- If `create_runtime` returns `Request contains an invalid argument`, reuse an existing runtime instead. The reliable pattern is: UI/CLI creates runtime -> MCP `colab_list_runtimes` -> `colab_create_session` -> execute tools.',
    '- `create_session`/`list_sessions` take `parent` = `runtimes/<id>`. `execute_code` takes `session` OR `runtime`, never both. Helper tools (`colab_system_info`, `colab_list_files`, etc.) take one target too.',
    '- `colab_run_parallel` tasks are top-level: `{name, code, session, max_concurrency?}` or `{name, file_token, session}`. Do not use nested `tool`/`arguments`.',
    '- If execution says `colab_exec_marker_missing`, retry once with a smaller snippet; a transient upstream/marker failure is not proof the file operation failed. Re-read the target path to confirm.',
    '',
    '## 3. Fix artifact/file-transfer problems',
    '- Correct flow: `artifact_upload_init` -> Colab/Python `requests.put(upload.url, data=...)` -> `artifact_upload_complete` -> `artifact_get_download_url` -> Colab/Python `requests.get(download_url)`. Do not use Gemini shell/curl and do not send file bytes through the MCP response.',
    '- For files above ~2 GiB use `artifact_multipart_create`, PUT each presigned part from Colab, collect ETags, then `artifact_multipart_complete`. Abort failed uploads with `artifact_multipart_abort`.',
    '- Always verify: compare SHA-256 computed locally with the value returned by `artifact_upload_complete`/download. If a download is short, check expiry and regenerate the download URL.',
    '- Large-result helpers (list/read/grep/zip/file_info) intentionally return metadata, hashes and capped previews only; use `artifact_*` tools for the bytes.',
    '',
    '## 4. Fix storage-management problems',
    '- Use `artifact_storage_stats` before cleanup; `artifact_list` to inspect; `artifact_cleanup_expired` with `dry_run:true` first; then `artifact_delete` and `artifact_update_expiry` as needed.',
    '- If `artifact_list`/`artifact_storage_stats` return `listMetaObjects is not defined` or delete returns `deleteArtifact is not defined`, the deployed worker is stale. Redeploy and re-check.',
    '- If storage is not configured, set Tigris secrets on the Pages project with `wrangler pages secret put` (`S3_ENDPOINT_URL`, `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, optional `S3_REGION`, `S3_FORCE_PATH_STYLE`). Never commit secret values.',
    '',
    '## 5. Fix tool/deployment problems',
    '- `-32601 Unknown tool`: the tool is not in the running deployment. Check `tools/list`, then redeploy the Pages worker. Backend-only source changes do not update the edge worker.',
    '- Tool present in source but missing at runtime: the edge `ARTIFACT_TOOLS` list and `handleMcp` dispatch must both include it. The edge list is merged ahead of backend tools.',
    `- Current safe upload limit is ${humanBytes(checks.max_upload_bytes)}; raise MAX_UPLOAD_BYTES in Worker config if your use case needs more, but prefer multipart for very large files.`,
    '- Deploy command: `npx wrangler@4 pages deploy cloudflare/pages --project-name agentmesh --branch main`. Validate with `node --check cloudflare/pages/_worker.js` and `tools/list`.',
    '',
    '## 6. Recommended end-to-end validation order',
    '1. `initialize` -> 200; `tools/list` -> expected tools; unknown-tool error -> -32601.',
    '2. Colab account: `colab_get_subscription`, `colab_list_runtimes` (reuse/attach runtime), `colab_create_session(parent)`, `colab_execute_code(session, code)`.',
    '3. Colab helpers: `colab_system_info`, `colab_list_files`, `colab_file_info`, `colab_read_range`, `colab_write_chunk`, `colab_manage_file`, `colab_grep_files`, `colab_zip_files`, `colab_unzip_file`, `colab_run_parallel`.',
    '4. Artifacts: direct upload/download with SHA-256 match; multipart create/abort; stats/list/update-expiry/cleanup-dry-run/delete.',
    '5. Re-run the same calls on the project-scoped URL if the bug is project-specific.',
    '',
    '## 7. Decision rule: system vs account',
    '- MCP accepts JSON-RPC, tools/list works, and Colab calls return real Google errors (`quota`, `invalid argument`, `FAILED_PRECONDITION`) => AgentMesh system is working; fix the Google account/runtime state.',
    '- initialize/tools-list fail, tools are missing, or edge helpers report undefined functions => AgentMesh deployment/config problem; fix and redeploy the edge worker.',
    '- Artifact presign/direct PUT/GET work but backend-only tools fail => edge path is healthy; fix/redeploy backend integration.',
    '',
  ].join('\n');
}

async function handleSystemFixGuide(id, args, env, url, projectId) {
  const checks = await systemFixDiagnostics(env, url, projectId);
  const problem = String(args?.problem || '').slice(0, 400);
  const brief = !!args?.brief;
  const text = systemFixGuideText(checks, problem, brief);
  return mcpResult(id, {
    content: [{ type: 'text', text }],
    structuredContent: {
      ok: true,
      tool: 'system_fix_guide',
      problem,
      brief,
      checks,
      targeted_fix: targetedSystemFix(problem),
      guide: text,
    },
  });
}

// Integration roots that own a top-level /<root>/MCP endpoint. A project id
// must never shadow them, so these are not treated as project prefixes.
const MCP_INTEGRATION_ROOTS = new Set([
  'Collab', 'Sandbox', 'Package', 'GitHub', 'Drive', 'UniversalAPI', 'Universal',
]);

export function mcpProjectForPath(path) {
  if (path === '/Collab/MCP' || path === '/mcp') return 'default';
  const match = path.match(/^\/([^/]+)\/(?:Collab\/)?MCP$/);
  if (!match) return '';
  const first = decodeURIComponent(match[1]);
  return MCP_INTEGRATION_ROOTS.has(first) ? '' : first;
}

export async function handleMcp(request, env, url, projectId = 'default') {
  let body;
  try { body = await request.json(); } catch { return mcpError(null, -32700, 'Parse error'); }
  const { id, method, params } = body || {};
  if (method === 'initialize') {
    return mcpResult(id, {
      protocolVersion: '2024-11-05',
      capabilities: { tools: {} },
      serverInfo: { name: 'AgentMesh Public MCP', version: '1.1.0' },
    });
  }
  if (typeof method === 'string' && method.startsWith('notifications/')) {
    return new Response(null, { status: 204 });
  }
  if (method === 'ping') return mcpResult(id, {});
  if (method === 'tools/list') {
    return mcpResult(id, { tools: ARTIFACT_TOOLS });
  }
  if (method === 'tools/call') {
    const name = params?.name;
    const args = params?.arguments || {};
    try {
      if (name === 'artifact_upload_init') {
        const filename = safeName(args.filename || 'upload.bin');
        const contentType = safeContentType(args.content_type || 'application/octet-stream');
        const sizeBytes = parseInt(String(args.size_bytes || '0'), 10) || 0;
        const expiresAt = parseExpiresIn(args.expires_in || '7d', 7);
        const maxBytes = parseInt(String(env.MAX_UPLOAD_BYTES || '2147483648'), 10);
        if (sizeBytes > maxBytes) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: `size_bytes exceeds ${maxBytes}` }) }], isError: true });
        const t = token();
        const storedName = `${Date.now()}_${t}_${filename}`;
        const uploadUrl = await presign(env, 'PUT', storedName, 3600, {});
        const downloadUrl = `${publicOrigin(url)}/api/v1/agent/download/${t}`;
        const record = { token: t, project_id: projectId, original_name: filename, stored_name: storedName, content_type: contentType, size_bytes: sizeBytes, sha256: '', expires_at: expiresAt, created_at: new Date().toISOString() };
        await putMeta(env, record);
        return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ token: t, artifact_id: t, project_id: projectId, upload: { provider: 's3', method: 'PUT', url: uploadUrl, headers: {}, expires_in_seconds: 3600 }, download_url: downloadUrl, expires_at: expiresAt, max_bytes: maxBytes, note: 'Upload bytes directly to upload.url via HTTP PUT from Google Colab. Do not use Gemini shell/curl. Then call artifact_upload_complete.' }) }] });
      }
      if (name === 'artifact_upload_complete') {
        const t = String(args.token || '');
        if (!t) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: 'token is required' }) }], isError: true });
        const row = await getMeta(env, t);
        if (!row) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: 'Upload not found' }) }], isError: true });
        const patch = {};
        const sizeBytes = parseInt(String(args.size_bytes || '0'), 10);
        const sha256 = String(args.sha256 || '').slice(0, 64);
        if (sizeBytes > 0) patch.size_bytes = sizeBytes;
        if (sha256) patch.sha256 = sha256;
        const updated = Object.keys(patch).length ? (await patchMeta(env, t, patch)) : row;
        return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ ok: true, token: updated.token, artifact_id: updated.token, download_url: `${publicOrigin(url)}/api/v1/agent/download/${updated.token}`, filename: updated.original_name, size_bytes: updated.size_bytes || 0, sha256: updated.sha256 || '', expires_at: updated.expires_at || '' }) }] });
      }
      if (name === 'artifact_get_download_url') {
        const t = String(args.token || '');
        if (!t) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: 'token is required' }) }], isError: true });
        const row = await getMeta(env, t);
        if (!row) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: 'File not found' }) }], isError: true });
        if (row.expires_at && new Date(row.expires_at).getTime() <= Date.now()) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: 'File expired' }) }], isError: true });
        let download = '';
        try { download = await presign(env, 'GET', row.stored_name, 300); } catch {}
        if (!download) download = `${publicOrigin(url)}/api/v1/agent/download/${t}`;
        return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ token: row.token, artifact_id: row.token, filename: row.original_name, content_type: row.content_type, size_bytes: row.size_bytes || 0, sha256: row.sha256 || '', expires_at: row.expires_at || '', download_url: download, direct: true }) }] });
      }
      if (name === 'artifact_multipart_create') {
        const filename = safeName(args.filename || 'upload.bin');
        const contentType = safeContentType(args.content_type || 'application/octet-stream');
        const sizeBytes = parseInt(String(args.size_bytes || '0'), 10) || 0;
        const maxBytes = parseInt(String(env.MAX_UPLOAD_BYTES || '2147483648'), 10);
        if (sizeBytes > maxBytes) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: `size_bytes exceeds ${maxBytes}` }) }], isError: true });
        const minPart = 5 * 1024 * 1024;
        let partSize = parseInt(String(args.part_size_bytes || String(8 * minPart)), 10) || 8 * minPart;
        if (partSize < minPart) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: `part_size_bytes must be at least ${minPart}` }) }], isError: true });
        let partCount;
        if (sizeBytes > 0) {
          partCount = Math.ceil(sizeBytes / partSize);
          if (partCount > 1000) {
            partSize = Math.ceil(Math.ceil(sizeBytes / 1000) / (1024 * 1024)) * 1024 * 1024;
            partCount = Math.ceil(sizeBytes / partSize);
          }
        } else {
          partCount = Math.max(1, Math.min(parseInt(String(args.part_count || '1'), 10) || 1, 1000));
        }
        const t = token();
        const storedName = `${Date.now()}_${t}_${filename}`;
        const client = s3Client(env);
        const createRes = await client.fetch(`${objectUrl(env, storedName)}?uploads`, {
          method: 'POST', headers: { 'content-type': contentType },
        });
        const createText = await createRes.text();
        const upMatch = createText.match(/<UploadId>([^<]+)<\/UploadId>/);
        if (!createRes.ok || !upMatch) {
          return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: `Multipart init failed (${createRes.status})` }) }], isError: true });
        }
        const uploadId = upMatch[1];
        const expiresAt = parseExpiresIn(args.expires_in || '7d', 7);
        const record = { token: t, project_id: projectId, original_name: filename, stored_name: storedName, content_type: contentType, size_bytes: sizeBytes, sha256: '', expires_at: expiresAt, created_at: new Date().toISOString(), upload_id: uploadId };
        await putMeta(env, record);
        const parts = [];
        for (let n = 1; n <= partCount; n += 1) {
          parts.push({ part_number: n, url: await presign(env, 'PUT', storedName, 3600, {}, { partNumber: String(n), uploadId }) });
        }
        return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ token: t, artifact_id: t, upload_id: uploadId, key: storedName, filename, part_size_bytes: partSize, parts, download_url: `${publicOrigin(url)}/api/v1/agent/download/${t}`, expires_at: expiresAt, note: 'PUT each part bytes to its URL from Colab (collect ETag response headers), then call artifact_multipart_complete.' }) }] });
      }
      if (name === 'artifact_multipart_complete') {
        const t = String(args.token || '');
        if (!t) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: 'token is required' }) }], isError: true });
        const row = await getMeta(env, t);
        if (!row) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: 'Upload not found' }) }], isError: true });
        const uploadId = String(args.upload_id || row.upload_id || '');
        if (!uploadId) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: 'upload_id is required' }) }], isError: true });
        const rawParts = Array.isArray(args.parts) ? args.parts : [];
        const parts = rawParts
          .map((p) => ({ part_number: parseInt(String(p?.part_number ?? p?.PartNumber ?? '0'), 10) || 0, etag: String(p?.etag ?? p?.ETag ?? '') }))
          .filter((p) => p.part_number >= 1 && p.etag)
          .sort((a, b) => a.part_number - b.part_number);
        if (!parts.length) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: 'parts with part_number and etag are required' }) }], isError: true });
        const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
        const xml = `<?xml version="1.0" encoding="UTF-8"?><CompleteMultipartUpload>${parts.map((p) => `<Part><PartNumber>${p.part_number}</PartNumber><ETag>${esc(p.etag)}</ETag></Part>`).join('')}</CompleteMultipartUpload>`;
        const client = s3Client(env);
        const res = await client.fetch(`${objectUrl(env, row.stored_name)}?uploadId=${encodeURIComponent(uploadId)}`, {
          method: 'POST', headers: { 'content-type': 'application/xml' }, body: xml,
        });
        const text = await res.text();
        if (!res.ok || /<Error>/.test(text)) {
          return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: `Multipart complete failed (${res.status})` }) }], isError: true });
        }
        const patch = {};
        const sizeBytes = parseInt(String(args.size_bytes || '0'), 10);
        const sha256 = String(args.sha256 || '').slice(0, 64);
        if (sizeBytes > 0) patch.size_bytes = sizeBytes;
        if (sha256) patch.sha256 = sha256;
        const updated = Object.keys(patch).length ? (await patchMeta(env, t, patch)) : row;
        const etagMatch = text.match(/<ETag>([^<]+)<\/ETag>/);
        return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ ok: true, token: t, artifact_id: t, filename: updated.original_name, size_bytes: updated.size_bytes || 0, sha256: updated.sha256 || '', download_url: `${publicOrigin(url)}/api/v1/agent/download/${t}`, expires_at: updated.expires_at || '', etag: etagMatch ? etagMatch[1] : '' }) }] });
      }
      if (name === 'artifact_multipart_abort') {
        const t = String(args.token || '');
        if (!t) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: 'token is required' }) }], isError: true });
        const row = await getMeta(env, t);
        if (!row) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: 'Upload not found' }) }], isError: true });
        const uploadId = String(args.upload_id || row.upload_id || '');
        const client = s3Client(env);
        if (uploadId) {
          try { await client.fetch(`${objectUrl(env, row.stored_name)}?uploadId=${encodeURIComponent(uploadId)}`, { method: 'DELETE' }); } catch (_) {}
        }
        try { await client.fetch(objectUrl(env, metaKey(t)), { method: 'DELETE' }); } catch (_) {}
        if (env.DB) {
          try { await env.DB.prepare('DELETE FROM agent_files WHERE token = ?').bind(t).run(); } catch (_) {}
        }
        return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ ok: true, aborted: true, token: t }) }] });
      }
      if (name === 'artifact_list') {
        const limit = Math.min(Math.max(parseInt(String(args.limit || 50), 10) || 50, 1), 200);
        const includeExpired = args.include_expired !== false;
        const listed = await listMetaObjects(env, Math.min(limit, 1000), '');
        const out = [];
        for (const item of listed.items) {
          const tokenValue = item.key.replace(/^__agentmesh_meta\//, '').replace(/\.json$/, '');
          const meta = await getMeta(env, tokenValue);
          if (!meta) continue;
          const expired = !!(meta.expires_at && new Date(meta.expires_at).getTime() <= Date.now());
          if (!includeExpired && expired) continue;
          out.push({ token: meta.token || tokenValue, filename: meta.original_name || '', size_bytes: meta.size_bytes || 0, content_type: meta.content_type || '', expires_at: meta.expires_at || '', created_at: meta.created_at || '', expired });
          if (out.length >= limit) break;
        }
        return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ count: out.length, truncated: listed.is_truncated, artifacts: out }) }] });
      }
      if (name === 'artifact_delete') {
        const t = String(args.token || '');
        if (!t) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: 'token is required' }) }], isError: true });
        const result = await deleteArtifact(env, t);
        return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify(result) }], isError: !result.ok && result.error !== 'not_found' ? true : false });
      }
      if (name === 'artifact_cleanup_expired') {
        const limit = Math.min(Math.max(parseInt(String(args.limit || 200), 10) || 200, 1), 500);
        const dryRun = !!args.dry_run;
        const listed = await listMetaObjects(env, Math.min(limit, 1000), '');
        const deleted = [];
        const wouldDelete = [];
        let scanned = 0;
        for (const item of listed.items) {
          if (scanned >= limit) break;
          const tokenValue = item.key.replace(/^__agentmesh_meta\//, '').replace(/\.json$/, '');
          const meta = await getMeta(env, tokenValue);
          if (!meta) continue;
          scanned++;
          const expired = !!(meta.expires_at && new Date(meta.expires_at).getTime() <= Date.now());
          if (!expired) continue;
          if (dryRun) wouldDelete.push({ token: meta.token || tokenValue, filename: meta.original_name || '', size_bytes: meta.size_bytes || 0, expires_at: meta.expires_at || '' });
          else { const r = await deleteArtifact(env, tokenValue); deleted.push({ token: tokenValue, ok: r.ok, size_bytes: r.size_bytes || 0, filename: r.filename || '' }); }
        }
        return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ ok: true, dry_run: dryRun, scanned, deleted_count: deleted.length, would_delete_count: wouldDelete.length, deleted, would_delete: wouldDelete }) }] });
      }
      if (name === 'artifact_storage_stats') {
        const limit = Math.min(Math.max(parseInt(String(args.limit || 500), 10) || 500, 1), 1000);
        const listed = await listMetaObjects(env, Math.min(limit, 1000), '');
        let count = 0, totalBytes = 0, expiredCount = 0, expiredBytes = 0;
        for (const item of listed.items) {
          if (count >= limit) break;
          const tokenValue = item.key.replace(/^__agentmesh_meta\//, '').replace(/\.json$/, '');
          const meta = await getMeta(env, tokenValue);
          if (!meta) continue;
          count++; const size = parseInt(String(meta.size_bytes || 0), 10) || 0; totalBytes += size;
          const expired = !!(meta.expires_at && new Date(meta.expires_at).getTime() <= Date.now());
          if (expired) { expiredCount++; expiredBytes += size; }
        }
        return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ count, total_bytes: totalBytes, expired_count: expiredCount, expired_bytes: expiredBytes, truncated: listed.is_truncated }) }] });
      }
      if (name === 'artifact_update_expiry') {
        const t = String(args.token || ''); const expiresIn = String(args.expires_in || '');
        if (!t || !expiresIn) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: 'token and expires_in are required' }) }], isError: true });
        const row = await getMeta(env, t);
        if (!row) return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: 'File not found' }) }], isError: true });
        const expiresAt = parseExpiresIn(expiresIn, 7);
        const updated = await patchMeta(env, t, { expires_at: expiresAt });
        return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ ok: true, token: updated.token, filename: updated.original_name, expires_at: updated.expires_at || '' }) }] });
      }
      if (name === 'system_fix_guide' || name === 'agentmesh_system_fix_guide') {
        return await handleSystemFixGuide(id, args, env, url, projectId);
      }
      return mcpError(id, -32601, `Unknown tool: ${name}`);
    } catch (err) {
      return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: String(err?.message || err) }) }], isError: true });
    }
  }
  return mcpError(id, -32601, `Method not found: ${method}`);
}

/**
 * Returns true when the URL path is a human-facing dashboard HTML page that
 * should be served by the Dashboard Worker instead of the Render backend.
 * Matches both root-level routes (/dashboard, /keys, ...) and project-prefixed
 * routes (/{project_id}/dashboard, /{project_id}/keys, ...).
 */
export function isDashboardHtmlRoute(path) {
  const exactRoutes = new Set([
    "/",
    "/dashboard",
    "/login",
    "/signup",
    "/logout",
    "/account",
    "/account/password",
    "/keys",
    "/dashboard/keys",
    "/mcp",
    "/dashboard/mcp",
    "/files",
    "/dashboard/files/upload",
    "/dashboard/files/complete",
    "/agent-guide",
    "/agent.md",
    "/token-manager",
    "/developer",
    "/security",
    "/integrations",
    "/connections",
    "/dashboard/oauth/config",
    "/dashboard/connections/github",
    "/dashboard/google/token/refresh-token/start",
    "/dashboard/google/token/access",
    "/projects",
    "/projects/select",
    "/colab",
    "/colab/token",
    "/dashboard/colab/token",
    "/sandboxes",
    "/orchestration",
    "/github",
    "/universal-api",
    "/packages",
    "/docs",
    "/auth/verify",
    "/api/v1/auth/verify",
  ]);
  if (exactRoutes.has(path)) return true;

  // All AI Control Center pages & form actions (/ai, /ai/*)
  if (path === "/ai" || path.startsWith("/ai/")) return true;
  // Dashboard mutation routes (/dashboard/*)
  if (path.startsWith("/dashboard/")) return true;
  // Project action routes (/projects/:id/select|rename|delete)
  if (path.startsWith("/projects/")) return true;
  // UI async action endpoints (/ui/*)
  if (path.startsWith("/ui/")) return true;
  // Public AI instance MCP info/stub (/AI/:slug/MCP)
  if (path.startsWith("/AI/")) return true;
  // Google OAuth routes (served by Dashboard Worker natively via Supabase)
  if (path === "/auth/google/start" || path === "/auth/google/callback" || /^\/[^/]+\/auth\/google\/(?:start|callback)$/.test(path)) return true;

  // Project-prefixed routes: /{project_id}/dashboard, /{project_id}/keys, /{project_id}/ai/*, etc.
  const segments = path.split("/").filter(Boolean);
  if (segments.length >= 2) {
    const [first, second] = segments;
    if (first === "api" || first === "v1" || first === "v1beta" || first === "p" || first === "models" || first === "static" || first === "console") return false;
    const projectRoutes = new Set([
      "dashboard", "keys", "mcp", "files", "account", "agent-guide", "agent.md",
      "connections", "projects", "integrations", "token-manager", "developer",
      "security", "colab", "ai", "sandboxes", "orchestration", "github",
      "universal-api", "packages", "login", "signup", "logout", "ui",
    ]);
    if (projectRoutes.has(second)) return true;
  }
  return false;
}

export default {
  async fetch(request, env) {
    const requestUrl = new URL(request.url);
    const path = requestUrl.pathname;

    // ── Serve static assets (/static/*, /robots.txt, /favicon.*) BEFORE Workers ─
    if (env.ASSETS && (request.method === 'GET' || request.method === 'HEAD') &&
        (path.startsWith('/static/') || path === '/robots.txt' || path === '/favicon.ico' || path === '/favicon.svg')) {
      try {
        const asset = await env.ASSETS.fetch(request);
        if (asset.status !== 404) return asset;
      } catch { /* fall through */ }
      if (path === '/favicon.ico') {
        try {
          const svgUrl = new URL('/static/favicon.svg', requestUrl.origin);
          const svg = await env.ASSETS.fetch(new Request(svgUrl.toString(), { method: request.method }));
          if (svg.status !== 404) return svg;
        } catch { /* fall through */ }
      }
    }

    // ── Worker-native auth / control console (Phase 4) ──────────────────────
    try {
      if (path === '/console' || path === '/console/') {
        return consoleAsset('html');
      }
      if (path === '/console/app.css') return consoleAsset('css');
      if (path === '/console/app.js') return consoleAsset('js');
      if (path.startsWith('/api/console/')) {
        const response = await handleConsoleApi(request, env, requestUrl);
        if (response) return response;
      }
      // The console opts in with edge=1. Route /auth/google/* to Dashboard Worker
      // when not handled by edge_console so Google OAuth never falls back to Render.
      if (request.method === 'GET' && path === '/auth/google/start' && requestUrl.searchParams.get('edge') === '1') {
        return await handleGoogleStart(request, env, requestUrl);
      }
      if (
        request.method === 'GET' &&
        (path === '/auth/google/callback' || /^\/[^/]+\/auth\/google\/callback$/.test(path)) &&
        (request.headers.get('cookie') || '').includes('agentmesh_edge_session=')
      ) {
        // Returns null when this callback belongs to a backend-started flow;
        // only callbacks matching the edge session's pending state are handled.
        const handled = await handleGoogleCallback(request, env, requestUrl);
        if (handled) return handled;
      }
    } catch (err) {
      return json({ error: { code: 'edge_console_error', message: String(err?.message || err) } }, 500);
    }

    // ── Route MCP endpoints to edge handler (artifact tools + D1/Supabase) ─
    // Project-prefixed URLs (/<project>/Collab/MCP, /<project>/MCP) keep the
    // project context so artifacts are indexed under the right project.
    const isTopLevelMcpPost = (
      path === '/MCP' || path === '/UniversalMCP' || path === '/Collab/MCP' ||
      path === '/Sandbox/MCP' || path === '/Package/MCP' || path === '/GitHub/MCP' ||
      path === '/Drive/MCP' || path === '/UniversalAPI/MCP'
    );
    const mcpIntegrationProjectMatch = path.match(/^\/([^/]+)\/(?:Sandbox|Package|GitHub|Drive|UniversalAPI|Universal)\/MCP$/);
    const mcpProject = mcpProjectForPath(path) ||
      (isTopLevelMcpPost ? 'default' : '') ||
      (mcpIntegrationProjectMatch ? decodeURIComponent(mcpIntegrationProjectMatch[1]) : '');
    if (mcpProject && request.method === 'POST') {
      try { return await handleMcp(request, env, requestUrl, mcpProject); } catch (err) {
        return json({ jsonrpc: '2.0', error: { code: -32000, message: String(err?.message || err) }, id: null });
      }
    }
    if ((isTopLevelMcpPost || path === '/mcp' || mcpIntegrationProjectMatch) && request.method === 'GET') {
      const accept = request.headers.get('accept') || '';
      if (!(path === '/mcp' && accept.includes('text/html'))) {
        return json({ status: 'ok', name: 'AgentMesh Public MCP', version: '1.1.0', transport: 'streamable-http-stateless', endpoint: path });
      }
    }

    // Direct-to-storage artifact endpoints (no Render byte proxy / no Worker limits)
    try {
      if (request.method === 'POST' && path === '/api/v1/agent/uploads/init') {
        return await handlePresign(request, env, requestUrl);
      }
      if (request.method === 'POST' && path === '/api/v1/agent/uploads/complete') {
        return await handleComplete(request, env, requestUrl);
      }
      if (request.method === 'POST' && path === '/api/v1/agent/uploads/multipart/init') {
        return await handleMultipartInit(request, env, requestUrl);
      }
      if (request.method === 'POST' && path === '/api/v1/agent/uploads/multipart/complete') {
        return await handleMultipartComplete(request, env, requestUrl);
      }
      const dlMatch = path.match(/^\/api\/v1\/agent\/files\/([^/]+)\/download-url$/);
      if (request.method === 'GET' && dlMatch) {
        return await handleDownloadUrl(env, requestUrl, decodeURIComponent(dlMatch[1]));
      }
      const fileDl = path.match(/^\/api\/v1\/agent\/download\/([^/]+)$/);
      if (request.method === 'GET' && fileDl) {
        const r = await handleDirectDownload(env, decodeURIComponent(fileDl[1]));
        if (r) return r;
        // Return clean 404 when not found in edge storage instead of falling
        // through to the misconfigured agentmesh-files worker.
        return json({ error: { code: 'not_found', message: 'File not found or expired.' } }, 404);
      }
    } catch (err) {
      return json({ error: { code: 'worker_artifact_error', message: String(err?.message || err) } }, 500);
    }

    // ── Route remaining API routes to Cloudflare Dashboard API Worker ─────
    // Universal API, integrations, projects, agent files (non-artifact), and
    // AI admin routes are served by the Dashboard API Worker to replace the
    // Render backend. Artifact upload/download routes are handled above.
    const DASHBOARD_API_WORKER_URL = env.DASHBOARD_API_WORKER_URL;
    const isDashboardApiRoute =
      path.startsWith('/api/v1/universal-api') ||
      path.startsWith('/api/v1/integrations') ||
      path === '/api/v1/projects' ||
      path === '/api/v1/agent/files' ||
      path === '/api/v1/agent/files/' ||
      path.startsWith('/api/v1/ai');

    if (isDashboardApiRoute && DASHBOARD_API_WORKER_URL) {
      try {
        const target = new URL(requestUrl.pathname + requestUrl.search, DASHBOARD_API_WORKER_URL);
        const headers = new Headers(request.headers);
        headers.delete('host');
        headers.set('x-forwarded-host', requestUrl.host);
        headers.set('x-forwarded-proto', requestUrl.protocol.replace(':', ''));
        const clientIp = request.headers.get('cf-connecting-ip');
        if (clientIp) headers.set('x-forwarded-for', clientIp);
        headers.set('accept-encoding', 'identity');
        const init = {
          method: request.method,
          headers,
          redirect: 'manual',
        };
        if (request.method !== 'GET' && request.method !== 'HEAD') {
          init.body = request.body;
          init.duplex = 'half';
        }
        const upstream = await fetch(target, init);
        return new Response(upstream.body, {
          status: upstream.status,
          statusText: upstream.statusText,
          headers: upstream.headers,
        });
      } catch (err) {
        return json({ error: { code: 'dashboard_api_worker_error', message: String(err?.message || err) } }, 502);
      }
    }

    // ── Route AI API routes to Cloudflare Gateway Worker ──────────────────
    // AI gateway API routes (/v1/*, /p/*/v1/*, /models/*) are served by the
    // Gateway Worker to replace Render bandwidth for all AI inference traffic.
    // Dashboard HTML pages (/ai/*) are NOT routed here - they fall through to
    // Render to preserve the exact existing dashboard UI/UX.
    const GATEWAY_WORKER_URL = env.GATEWAY_WORKER_URL;
    const isAiApiRoute =
      path.startsWith('/v1/') ||
      path.startsWith('/v1beta/') ||
      path.startsWith('/p/') ||
      path.startsWith('/models/') ||
      path === '/healthz' ||
      path === '/responses';

    if (isAiApiRoute && GATEWAY_WORKER_URL) {
      try {
        const target = new URL(requestUrl.pathname + requestUrl.search, GATEWAY_WORKER_URL);
        const headers = new Headers(request.headers);
        headers.delete('host');
        headers.set('x-forwarded-host', requestUrl.host);
        headers.set('x-forwarded-proto', requestUrl.protocol.replace(':', ''));
        const clientIp = request.headers.get('cf-connecting-ip');
        if (clientIp) headers.set('x-forwarded-for', clientIp);
        headers.set('accept-encoding', 'identity');
        const init = {
          method: request.method,
          headers,
          redirect: 'manual',
        };
        if (request.method !== 'GET' && request.method !== 'HEAD') {
          init.body = request.body;
          init.duplex = 'half';
        }
        const upstream = await fetch(target, init);
        return new Response(upstream.body, {
          status: upstream.status,
          statusText: upstream.statusText,
          headers: upstream.headers,
        });
      } catch (err) {
        return json({ error: { code: 'gateway_worker_error', message: String(err?.message || err) } }, 502);
      }
    }

    // ── Route Colab execution routes to Colab Worker ─────────────────────
    // /api/v1/colab/* is served by the standalone Colab Worker to replace
    // Render bandwidth for Colab GPU execution. The /api/v1 prefix is
    // stripped so the Colab Worker receives /colab/* paths.
    const COLAB_WORKER_URL = env.COLAB_WORKER_URL;
    const isColabRoute = path.startsWith('/api/v1/colab/');

    if (isColabRoute && COLAB_WORKER_URL) {
      try {
        const target = new URL(
          requestUrl.pathname.replace(/^\/api\/v1/, '') + requestUrl.search,
          COLAB_WORKER_URL,
        );
        const headers = new Headers(request.headers);
        headers.delete('host');
        headers.set('x-forwarded-host', requestUrl.host);
        headers.set('x-forwarded-proto', requestUrl.protocol.replace(':', ''));
        const clientIp = request.headers.get('cf-connecting-ip');
        if (clientIp) headers.set('x-forwarded-for', clientIp);
        headers.set('accept-encoding', 'identity');
        const init = {
          method: request.method,
          headers,
          redirect: 'manual',
        };
        if (request.method !== 'GET' && request.method !== 'HEAD') {
          init.body = request.body;
          init.duplex = 'half';
        }
        const upstream = await fetch(target, init);
        return new Response(upstream.body, {
          status: upstream.status,
          statusText: upstream.statusText,
          headers: upstream.headers,
        });
      } catch (err) {
        return json({ error: { code: 'colab_worker_error', message: String(err?.message || err) } }, 502);
      }
    }

    // ── Route Sandbox & Orchestrate API routes to Cloudflare Sandbox Worker ─
    // Sandbox profiles, execution (proxied to Colab MCP), and parallel
    // orchestration are served by the standalone agentmesh-sandbox Worker.
    const SANDBOX_WORKER_URL = env.SANDBOX_WORKER_URL;
    const isSandboxApiRoute =
      path.startsWith('/api/v1/sandboxes') ||
      path.startsWith('/api/v1/sandbox/') ||
      path.startsWith('/api/v1/orchestrate/');

    if (isSandboxApiRoute && SANDBOX_WORKER_URL) {
      try {
        const target = new URL(requestUrl.pathname + requestUrl.search, SANDBOX_WORKER_URL);
        const headers = new Headers(request.headers);
        headers.delete('host');
        headers.set('x-forwarded-host', requestUrl.host);
        headers.set('x-forwarded-proto', requestUrl.protocol.replace(':', ''));
        const clientIp = request.headers.get('cf-connecting-ip');
        if (clientIp) headers.set('x-forwarded-for', clientIp);
        headers.set('accept-encoding', 'identity');
        const init = {
          method: request.method,
          headers,
          redirect: 'manual',
        };
        if (request.method !== 'GET' && request.method !== 'HEAD') {
          init.body = request.body;
          init.duplex = 'half';
        }
        const upstream = await fetch(target, init);
        return new Response(upstream.body, {
          status: upstream.status,
          statusText: upstream.statusText,
          headers: upstream.headers,
        });
      } catch (err) {
        return json({ error: { code: 'sandbox_worker_error', message: String(err?.message || err) } }, 502);
      }
    }


        // ── Route Integrations API routes to Integrations Worker ────────────────
    // GitHub, Google Drive, and Universal API calls are proxied to the
    // standalone Integrations Worker to replace Render bandwidth for external
    // API proxying.
    const INTEGRATIONS_WORKER_URL = env.INTEGRATIONS_WORKER_URL;
    const isIntegrationsRoute =
      path.startsWith('/api/v1/github/') ||
      path.startsWith('/api/v1/drive/') ||
      path.startsWith('/api/v1/integrations/github-mcp/') ||
      path.startsWith('/api/v1/integrations/google-drive/') ||
      path.startsWith('/api/v1/integrations/universal-api/');

    if (isIntegrationsRoute && INTEGRATIONS_WORKER_URL) {
      try {
        const target = new URL(requestUrl.pathname + requestUrl.search, INTEGRATIONS_WORKER_URL);
        const headers = new Headers(request.headers);
        headers.delete('host');
        headers.set('x-forwarded-host', requestUrl.host);
        headers.set('x-forwarded-proto', requestUrl.protocol.replace(':', ''));
        const clientIp = request.headers.get('cf-connecting-ip');
        if (clientIp) headers.set('x-forwarded-for', clientIp);
        headers.set('accept-encoding', 'identity');
        const init = {
          method: request.method,
          headers,
          redirect: 'manual',
        };
        if (request.method !== 'GET' && request.method !== 'HEAD') {
          init.body = request.body;
          init.duplex = 'half';
        }
        const upstream = await fetch(target, init);
        return new Response(upstream.body, {
          status: upstream.status,
          statusText: upstream.statusText,
          headers: upstream.headers,
        });
      } catch (err) {
        return json({ error: { code: 'integrations_worker_error', message: String(err?.message || err) } }, 502);
      }
    }

    // ── Route File routes to Files Worker ──────────────────────────────────
    // Artifact upload/download are served by the standalone Files Worker to
    // replace Render bandwidth for file transfer. Bytes go directly to
    // Tigris/S3 storage, never through Render.
    const FILES_WORKER_URL = env.FILES_WORKER_URL;
    const isFilesRoute =
      path.startsWith('/api/v1/agent/uploads/') ||
      path.startsWith('/api/v1/agent/files/') ||
      path.startsWith('/api/v1/agent/download/');

    if (isFilesRoute && FILES_WORKER_URL) {
      try {
        const target = new URL(requestUrl.pathname + requestUrl.search, FILES_WORKER_URL);
        const headers = new Headers(request.headers);
        headers.delete('host');
        headers.set('x-forwarded-host', requestUrl.host);
        headers.set('x-forwarded-proto', requestUrl.protocol.replace(':', ''));
        const clientIp = request.headers.get('cf-connecting-ip');
        if (clientIp) headers.set('x-forwarded-for', clientIp);
        headers.set('accept-encoding', 'identity');
        const init = {
          method: request.method,
          headers,
          redirect: 'manual',
        };
        if (request.method !== 'GET' && request.method !== 'HEAD') {
          init.body = request.body;
          init.duplex = 'half';
        }
        const upstream = await fetch(target, init);
        return new Response(upstream.body, {
          status: upstream.status,
          statusText: upstream.statusText,
          headers: upstream.headers,
        });
      } catch (err) {
        return json({ error: { code: 'files_worker_error', message: String(err?.message || err) } }, 502);
      }
    }

    // ── Route dashboard HTML pages to Cloudflare Dashboard Worker ─────────
    // All human-facing dashboard pages (login, signup, dashboard, keys,
    // account, mcp, files, agent-guide, connections, projects, integrations,
    // etc.) are served by the Dashboard Worker to remove Render dependency.
    // Project-prefixed variants (/{project_id}/dashboard, etc.) are also
    // routed here. Static assets (/static/*, /favicon.ico, /robots.txt)
    // are handled above by the Pages build output.
    const DASHBOARD_WORKER_URL = env.DASHBOARD_WORKER_URL;
    const isDashboardRoute = isDashboardHtmlRoute(path);

    if (isDashboardRoute && DASHBOARD_WORKER_URL) {
      try {
        const target = new URL(requestUrl.pathname + requestUrl.search, DASHBOARD_WORKER_URL);
        const headers = new Headers(request.headers);
        headers.delete('host');
        headers.set('x-forwarded-host', requestUrl.host);
        headers.set('x-forwarded-proto', requestUrl.protocol.replace(':', ''));
        const clientIp = request.headers.get('cf-connecting-ip');
        if (clientIp) headers.set('x-forwarded-for', clientIp);
        headers.set('accept-encoding', 'identity');
        const init = {
          method: request.method,
          headers,
          redirect: 'manual',
        };
        if (request.method !== 'GET' && request.method !== 'HEAD') {
          init.body = request.body;
          init.duplex = 'half';
        }
        const upstream = await fetch(target, init);
        const respHeaders = new Headers(upstream.headers);
        const loc = respHeaders.get('location');
        if (loc) {
          try {
            const locUrl = new URL(loc, target);
            if (locUrl.origin === target.origin) {
              respHeaders.set('location', `${requestUrl.origin}${locUrl.pathname}${locUrl.search}${locUrl.hash}`);
            }
          } catch {}
        }
        return new Response(upstream.body, {
          status: upstream.status,
          statusText: upstream.statusText,
          headers: respHeaders,
        });
      } catch (err) {
        return json({ error: { code: 'dashboard_worker_error', message: String(err?.message || err) } }, 502);
      }
    }

    // Serve dashboard static assets from Pages build output (/static/*, /robots.txt, /favicon.*)
    // (Already handled at the top of fetch() before Worker routing.)
    if (path === '/healthz') return json({ status: 'ok', worker: true, backend: false });
    return json({ error: { code: 'not_found', message: `No Cloudflare route matched ${request.method} ${path}.` } }, 404);
  },
};
