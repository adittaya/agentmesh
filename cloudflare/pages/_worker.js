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

function rewriteText(text, aliases, frontendOrigin) {
  let result = text;
  for (const alias of aliases) {
    if (alias && alias !== frontendOrigin) result = result.split(alias).join(frontendOrigin);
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
  const canRewrite =
    response.body !== null &&
    response.status !== 204 &&
    response.status !== 304 &&
    REWRITABLE_TYPE.test(contentType);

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

async function handlePresign(request, env, url) {
  if (!s3Configured(env)) {
    return json({ error: { code: 's3_not_configured', message: 'S3/Tigris storage is not configured on the Cloudflare worker.', missing: s3Missing(env) } }, 503);
  }
  const form = await request.formData().catch(() => null);
  const get = (k, d = '') => (form?.get(k) ?? url.searchParams.get(k) ?? d);
  const filename = safeName(get('filename', 'upload.bin'));
  const contentType = safeContentType(get('content_type', 'application/octet-stream'));
  const sizeBytes = parseInt(String(get('size_bytes', '0') || '0'), 10) || 0;
  const expiresAt = parseExpiresIn(get('expires_in', '7d'), 7);
  const maxBytes = parseInt(String(env.MAX_UPLOAD_BYTES || '2147483648'), 10);
  if (sizeBytes > maxBytes) return json({ error: { code: 'file_too_large', message: `size_bytes exceeds ${maxBytes}` } }, 413);

  const t = token();
  const storedName = `${Date.now()}_${t}_${filename}`;
  const uploadUrl = await presign(env, 'PUT', storedName, 3600, { 'content-type': contentType });
  const downloadUrl = `${publicOrigin(url)}/api/v1/agent/download/${t}`;

  const record = { token: t, project_id: 'default', original_name: filename, stored_name: storedName, content_type: contentType, size_bytes: sizeBytes, sha256: '', expires_at: expiresAt, created_at: new Date().toISOString() };
  await putMeta(env, record);

  return json({
    token: t,
    artifact_id: t,
    upload: { provider: 's3', method: 'PUT', url: uploadUrl, headers: {}, expires_in_seconds: 3600 },
    download_url: downloadUrl,
    expires_at: expiresAt,
    max_bytes: maxBytes,
    note: 'Upload bytes directly to upload.url via HTTP PUT from Colab (no Gemini curl, no backend proxy). Do not add extra headers unless required. Then call complete endpoint.',
  }, 201);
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
];

function mcpResult(id, result) { return json({ jsonrpc: '2.0', result, id: id ?? null }); }
function mcpError(id, code, message) { return json({ jsonrpc: '2.0', error: { code, message }, id: id ?? null }); }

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
    // Merge backend tools (if available) with artifact tools, preferring local artifact tools.
    let backendTools = [];
    if (env.BACKEND_ORIGIN) {
      try {
        const r = await fetch(new URL(url.pathname + url.search, env.BACKEND_ORIGIN), {
          method: 'POST', headers: { 'content-type': 'application/json', 'accept': 'application/json' },
          body: JSON.stringify({ jsonrpc: '2.0', id, method: 'tools/list', params: params || {} }),
        });
        const j = await r.json();
        backendTools = (j?.result?.tools) || [];
      } catch (_) {}
    }
    const names = new Set(ARTIFACT_TOOLS.map(t => t.name));
    const merged = [...ARTIFACT_TOOLS, ...backendTools.filter(t => !names.has(t.name))];
    return mcpResult(id, { tools: merged });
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
      // Fall through to backend for non-artifact tools
      if (env.BACKEND_ORIGIN) {
        const r = await fetch(new URL(url.pathname + url.search, env.BACKEND_ORIGIN), {
          method: 'POST', headers: { 'content-type': 'application/json', 'accept': 'application/json' },
          body: JSON.stringify(body),
        });
        const text = await r.text();
        return new Response(text, { status: r.status, headers: { 'content-type': r.headers.get('content-type') || 'application/json' } });
      }
      return mcpError(id, -32601, `Unknown tool: ${name}`);
    } catch (err) {
      return mcpResult(id, { content: [{ type: 'text', text: JSON.stringify({ error: String(err?.message || err) }) }], isError: true });
    }
  }
  // Default: proxy to backend if configured
  if (env.BACKEND_ORIGIN) {
    const r = await fetch(new URL(url.pathname + url.search, env.BACKEND_ORIGIN), {
      method: 'POST', headers: { 'content-type': 'application/json', 'accept': 'application/json' }, body: JSON.stringify(body),
    });
    const text = await r.text();
    return new Response(text, { status: r.status, headers: { 'content-type': r.headers.get('content-type') || 'application/json' } });
  }
  return mcpError(id, -32601, `Method not found: ${method}`);
}

export default {
  async fetch(request, env) {
    const requestUrl = new URL(request.url);
    const path = requestUrl.pathname;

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
      // The console opts in with edge=1. The legacy dashboard's Google flow
      // uses the same paths without the marker and must reach the backend.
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

    // MCP endpoint handled at edge (artifact tools) with backend fallback.
    // Project-prefixed URLs (/<project>/Collab/MCP, /<project>/MCP) keep the
    // project context so artifacts are indexed under the right project.
    const mcpProject = mcpProjectForPath(path);
    if (mcpProject && request.method === 'POST') {
      try { return await handleMcp(request, env, requestUrl, mcpProject); } catch (err) {
        return json({ jsonrpc: '2.0', error: { code: -32000, message: String(err?.message || err) }, id: null });
      }
    }
    if ((path === '/Collab/MCP' || path === '/mcp') && request.method === 'GET') {
      const accept = request.headers.get('accept') || '';
      // Lowercase /mcp is also the dashboard page route in the backend.
      // Browser navigations must fall through to the website (login/dashboard)
      // instead of receiving this API status JSON. MCP clients send POST
      // JSON-RPC (handled above) or non-HTML GETs and keep the JSON response.
      if (!(path === '/mcp' && accept.includes('text/html'))) {
        return json({ status: 'ok', name: 'AgentMesh Public MCP', version: '1.1.0', transport: 'streamable-http-stateless', endpoint: path });
      }
    }

    // Direct-to-storage artifact endpoints (no Render byte proxy / no Render limits)
    try {
      if (request.method === 'POST' && path === '/api/v1/agent/uploads/init') {
        return await handlePresign(request, env, requestUrl);
      }
      if (request.method === 'POST' && path === '/api/v1/agent/uploads/complete') {
        return await handleComplete(request, env, requestUrl);
      }
      const dlMatch = path.match(/^\/api\/v1\/agent\/files\/([^/]+)\/download-url$/);
      if (request.method === 'GET' && dlMatch) {
        return await handleDownloadUrl(env, requestUrl, decodeURIComponent(dlMatch[1]));
      }
      const fileDl = path.match(/^\/api\/v1\/agent\/download\/([^/]+)$/);
      if (request.method === 'GET' && fileDl) {
        const r = await handleDirectDownload(env, decodeURIComponent(fileDl[1]));
        if (r) return r;
        // fallthrough to backend if not found in D1
      }
    } catch (err) {
      return json({ error: { code: 'worker_artifact_error', message: String(err?.message || err) } }, 500);
    }

    if (!env.BACKEND_ORIGIN) {
      // If backend not configured, still serve health for worker-handled routes.
      if (path === '/healthz') return json({ status: 'ok', worker: true, backend: false });
      return new Response('Backend origin is not configured.', { status: 500 });
    }

    const backend = new URL(env.BACKEND_ORIGIN);
    const target = new URL(requestUrl.pathname + requestUrl.search, backend);
    const aliases = aliasesFor(env, backend);

    const headers = new Headers(request.headers);
    headers.delete('host');
    headers.set('x-forwarded-host', requestUrl.host);
    headers.set('x-forwarded-proto', requestUrl.protocol.replace(':', ''));
    const clientIp = request.headers.get('cf-connecting-ip');
    if (clientIp) headers.set('x-forwarded-for', clientIp);
    headers.set('accept-encoding', 'identity');

    const init = { method: request.method, headers, redirect: 'manual' };
    if (request.method !== 'GET' && request.method !== 'HEAD') {
      init.body = request.body;
      init.duplex = 'half';
    }

    const upstream = await fetch(target, init);
    return proxyResponse(upstream, requestUrl, aliases);
  },
};
