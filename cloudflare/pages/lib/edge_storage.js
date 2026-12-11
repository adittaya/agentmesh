/* Storage management for the edge console (D1 + Tigris artifact store).
 *
 * Lists, searches, downloads, extends, deletes and cleans up dropzone
 * artifacts. D1 is the primary index; S3 metadata objects
 * (`__agentmesh_meta/<token>.json`) are merged in for rows the D1 write
 * missed, mirroring the worker's dual-write read path.
 */

import { AwsClient } from 'aws4fetch';

import { currentSession, db, projectExists } from './edge_auth.js';

const EXPIRING_WINDOW_MS = 48 * 60 * 60 * 1000;
const MAX_LIST_ROWS = 2000;
const MAX_META_SCAN = 500;
const CLEANUP_BATCH = 500;

// ── Pure helpers (unit-tested) ──────────────────────────────────────────────

export function parseStorageExpiry(value, nowMs = Date.now()) {
  const raw = String(value == null ? '7d' : value).trim().toLowerCase();
  if (raw === 'never' || raw === 'none' || raw === '') return null;
  const match = raw.match(/^(\d+)\s*([smhd])$/) || raw.match(/^(\d+)$/);
  if (!match) throw new Error('Invalid expires_in. Use e.g. 30m, 24h, 7d, 30d or never.');
  const amount = parseInt(match[1], 10);
  const unit = match[2] || 'd';
  const mult = { s: 1000, m: 60000, h: 3600000, d: 86400000 }[unit];
  return new Date(nowMs + amount * mult).toISOString();
}

export function isExpiredRow(row, nowMs = Date.now()) {
  if (!row || !row.expires_at) return false;
  return new Date(row.expires_at).getTime() <= nowMs;
}

export function isExpiringSoonRow(row, nowMs = Date.now()) {
  if (!row || !row.expires_at) return false;
  const t = new Date(row.expires_at).getTime();
  return t > nowMs && t <= nowMs + EXPIRING_WINDOW_MS;
}

const SORTERS = {
  date_desc: (a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')),
  date_asc: (a, b) => String(a.created_at || '').localeCompare(String(b.created_at || '')),
  size_desc: (a, b) => (b.size_bytes || 0) - (a.size_bytes || 0),
  size_asc: (a, b) => (a.size_bytes || 0) - (b.size_bytes || 0),
  downloads_desc: (a, b) => (b.download_count || 0) - (a.download_count || 0),
  name_asc: (a, b) => String(a.original_name || '').localeCompare(String(b.original_name || '')),
};

export function storageSortClause(sort) {
  return SORTERS[sort] ? sort : 'date_desc';
}

function publicRow(row, nowMs) {
  return {
    token: row.token,
    filename: row.original_name || row.token,
    content_type: row.content_type || '',
    size_bytes: Number(row.size_bytes || 0),
    sha256: row.sha256 || '',
    expires_at: row.expires_at || null,
    expired: isExpiredRow(row, nowMs),
    expiring_soon: isExpiringSoonRow(row, nowMs),
    created_at: row.created_at || '',
    download_count: Number(row.download_count || 0),
    last_downloaded_at: row.last_downloaded_at || null,
    project_id: row.project_id || 'default',
  };
}

export function applyStorageQuery(rows, options = {}) {
  const nowMs = options.nowMs || Date.now();
  const q = String(options.q || '').trim().toLowerCase();
  const status = ['active', 'expired', 'expiring'].includes(options.status) ? options.status : 'all';
  const sorter = SORTERS[storageSortClause(options.sort)] || SORTERS.date_desc;
  const limit = Math.max(1, Math.min(Number(options.limit || 100) || 100, 500));
  const offset = Math.max(0, Number(options.offset || 0) || 0);

  const stats = {
    count: rows.length,
    total_bytes: rows.reduce((sum, r) => sum + Number(r.size_bytes || 0), 0),
    expired_count: rows.filter((r) => isExpiredRow(r, nowMs)).length,
    expiring_count: rows.filter((r) => isExpiringSoonRow(r, nowMs)).length,
    total_downloads: rows.reduce((sum, r) => sum + Number(r.download_count || 0), 0),
  };

  const filtered = rows.filter((row) => {
    if (q) {
      const haystack = `${row.original_name || ''} ${row.token || ''}`.toLowerCase();
      if (!haystack.includes(q)) return false;
    }
    if (status === 'expired') return isExpiredRow(row, nowMs);
    if (status === 'active') return !isExpiredRow(row, nowMs);
    if (status === 'expiring') return isExpiringSoonRow(row, nowMs);
    return true;
  });

  const sorted = [...filtered].sort(sorter);
  return {
    items: sorted.slice(offset, offset + limit).map((row) => publicRow(row, nowMs)),
    total: filtered.length,
    stats,
  };
}

// ── S3 helpers (mirrors _worker.js) ─────────────────────────────────────────

async function hmac(key, data) {
  const cryptoKey = await crypto.subtle.importKey('raw', key, { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  return new Uint8Array(await crypto.subtle.sign('HMAC', cryptoKey, data));
}
async function sha256Hex(str) {
  const buf = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(str));
  return hex(buf);
}
function hex(buf) {
  return Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, '0')).join('');
}
async function getSignatureKey(secret, dateStamp, region, service) {
  const kDate = await hmac(new TextEncoder().encode('AWS4' + secret), new TextEncoder().encode(dateStamp));
  const kRegion = await hmac(kDate, new TextEncoder().encode(region));
  const kService = await hmac(kRegion, new TextEncoder().encode(service));
  return await hmac(kService, new TextEncoder().encode('aws4_request'));
}
function uriEncode(str) {
  return encodeURIComponent(str).replace(/[!'()*]/g, (c) => '%' + c.charCodeAt(0).toString(16).toUpperCase());
}
function encodePath(path) {
  return path.split('/').map(uriEncode).join('/');
}
function encodeKey(key) {
  return key.split('/').map((p) => encodeURIComponent(p)).join('/');
}

function s3Configured(env) {
  return !!(env.S3_ENDPOINT_URL && env.S3_ACCESS_KEY_ID && env.S3_SECRET_ACCESS_KEY && env.S3_BUCKET);
}
function s3Client(env) {
  return new AwsClient({
    accessKeyId: env.S3_ACCESS_KEY_ID,
    secretAccessKey: env.S3_SECRET_ACCESS_KEY,
    service: 's3',
    region: env.S3_REGION || 'auto',
  });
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
function metaKeyFor(token) {
  return `__agentmesh_meta/${token}.json`;
}

async function presignGet(env, key, expiresIn = 300) {
  const endpoint = String(env.S3_ENDPOINT_URL || '').replace(/\/+$/, '');
  const bucket = env.S3_BUCKET;
  const region = env.S3_REGION || 'auto';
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
  const amzDate = now.toISOString().replace(/[:-]|\.\d{3}/g, '');
  const dateStamp = amzDate.slice(0, 8);
  const credentialScope = `${dateStamp}/${region}/s3/aws4_request`;
  const credential = `${accessKey}/${credentialScope}`;
  const qp = new URLSearchParams();
  qp.set('X-Amz-Algorithm', 'AWS4-HMAC-SHA256');
  qp.set('X-Amz-Credential', credential);
  qp.set('X-Amz-Date', amzDate);
  qp.set('X-Amz-Expires', String(expiresIn));
  qp.set('X-Amz-SignedHeaders', 'host');
  const sorted = Array.from(qp.entries()).sort((a, b) =>
    a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0,
  );
  const canonicalQuery = sorted.map(([k, v]) => `${uriEncode(k)}=${uriEncode(v)}`).join('&');
  const canonicalRequest = ['GET', canonicalUri, canonicalQuery, `host:${host}\n`, 'host', 'UNSIGNED-PAYLOAD'].join('\n');
  const hashedRequest = await sha256Hex(canonicalRequest);
  const stringToSign = ['AWS4-HMAC-SHA256', amzDate, credentialScope, hashedRequest].join('\n');
  const signingKey = await getSignatureKey(secretKey, dateStamp, region, 's3');
  const signature = hex(await hmac(signingKey, new TextEncoder().encode(stringToSign)));
  return `${u.protocol}//${host}${canonicalUri}?${canonicalQuery}&X-Amz-Signature=${signature}`;
}

// ── Meta / rows ─────────────────────────────────────────────────────────────

async function fetchMetaObject(env, token) {
  if (!s3Configured(env)) return null;
  try {
    const res = await s3Client(env).fetch(objectUrl(env, metaKeyFor(token)), { method: 'GET' });
    if (!res.ok) return null;
    return await res.json();
  } catch (_) {
    return null;
  }
}

async function listMetaObjects(env, knownTokens = new Set()) {
  if (!s3Configured(env)) return [];
  const url = new URL(objectUrl(env, ''));
  url.searchParams.set('list-type', '2');
  url.searchParams.set('prefix', '__agentmesh_meta/');
  url.searchParams.set('max-keys', '1000');
  const res = await s3Client(env).fetch(url.toString(), { method: 'GET' });
  if (!res.ok) return [];
  const text = await res.text();
  // Only fetch bodies for tokens D1 does not already know: each fetch is a
  // Workers subrequest (50/request budget), so avoid burning it on known rows.
  const keys = [...text.matchAll(/<Key>([^<]+)<\/Key>/g)]
    .map((m) => m[1])
    .filter((key) => {
      const token = key.split('/').pop().replace(/\.json$/, '');
      return !knownTokens.has(token);
    })
    .slice(0, MAX_META_SCAN);
  const records = [];
  for (let i = 0; i < keys.length; i += 20) {
    const batch = await Promise.all(
      keys.slice(i, i + 20).map(async (key) => {
        try {
          const r = await s3Client(env).fetch(objectUrl(env, key), { method: 'GET' });
          return r.ok ? await r.json() : null;
        } catch (_) {
          return null;
        }
      }),
    );
    for (const record of batch) if (record && record.token) records.push(record);
  }
  return records;
}

async function putMeta(env, record) {
  if (s3Configured(env)) {
    await s3Client(env).fetch(objectUrl(env, metaKeyFor(record.token)), {
      method: 'PUT',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(record),
    });
  }
  try {
    await db(env)
      .prepare(
        `INSERT INTO agent_files (token, project_id, original_name, stored_name, content_type, size_bytes, sha256, expires_at, created_at)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
         ON CONFLICT(token) DO UPDATE SET
           project_id = excluded.project_id,
           original_name = excluded.original_name,
           stored_name = excluded.stored_name,
           content_type = excluded.content_type,
           size_bytes = excluded.size_bytes,
           sha256 = excluded.sha256,
           expires_at = excluded.expires_at,
           created_at = excluded.created_at`,
      )
      .bind(
        record.token,
        record.project_id || 'default',
        record.original_name,
        record.stored_name,
        record.content_type,
        record.size_bytes || 0,
        record.sha256 || '',
        record.expires_at || null,
        record.created_at,
      )
      .run();
  } catch (_) {}
}

async function loadAllRows(env, projectId) {
  let d1rows = [];
  try {
    const result = await db(env)
      .prepare('SELECT * FROM agent_files WHERE project_id = ? ORDER BY created_at DESC LIMIT 2000')
      .bind(projectId)
      .all();
    d1rows = result.results || [];
  } catch (_) {
    d1rows = [];
  }
  const known = new Set(d1rows.map((r) => r.token));
  let extras = [];
  try {
    const metas = await listMetaObjects(env, known);
    extras = metas.filter(
      (m) => m && m.token && !known.has(m.token) && (m.project_id || 'default') === projectId,
    );
  } catch (_) {
    extras = [];
  }
  return [...d1rows, ...extras];
}

async function getRow(env, token, projectId) {
  try {
    const row = await db(env)
      .prepare('SELECT * FROM agent_files WHERE token = ? AND project_id = ?')
      .bind(token, projectId)
      .first();
    if (row) return row;
  } catch (_) {}
  const meta = await fetchMetaObject(env, token);
  if (meta && (meta.project_id || 'default') === projectId) return meta;
  return null;
}

async function deleteStored(env, row) {
  const freed = Number(row.size_bytes || 0);
  if (s3Configured(env)) {
    const client = s3Client(env);
    if (row.stored_name) {
      const res1 = await client.fetch(objectUrl(env, row.stored_name), { method: 'DELETE' });
      if (!res1.ok) {
        throw new Error(`Storage delete failed (${res1.status}) for ${row.original_name || row.token}`);
      }
    }
    const res2 = await client.fetch(objectUrl(env, metaKeyFor(row.token)), { method: 'DELETE' });
    if (!res2.ok) {
      throw new Error(`Metadata delete failed (${res2.status}) for ${row.token}`);
    }
  }
  await db(env).prepare('DELETE FROM agent_files WHERE token = ?').bind(row.token).run();
  return freed;
}

async function bumpDownloads(env, token) {
  try {
    await db(env)
      .prepare(
        'UPDATE agent_files SET download_count = COALESCE(download_count, 0) + 1, last_downloaded_at = ? WHERE token = ?',
      )
      .bind(new Date().toISOString(), token)
      .run();
  } catch (_) {}
}

// ── HTTP ────────────────────────────────────────────────────────────────────

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      'content-type': 'application/json; charset=utf-8',
      'cache-control': 'no-store',
      'x-content-type-options': 'nosniff',
    },
  });
}

async function readJson(request) {
  try {
    return await request.json();
  } catch (_) {
    return {};
  }
}

function storageError(error, status = 400) {
  return json(
    { error: { code: (error && error.code) || 'storage_error', message: String((error && error.message) || error) } },
    status,
  );
}

export async function handleStorage(request, env, url) {
  const session = await currentSession(env, request);
  if (!session) return storageError(new Error('Sign in first.'), 401);

  const path = url.pathname;
  const requestedProject = String(url.searchParams.get('project_id') || session.projectId || 'default');
  const projectId = (await projectExists(env, requestedProject)) ? requestedProject : 'default';

  try {
    if (request.method === 'GET' && path === '/api/console/storage') {
      const rows = await loadAllRows(env, projectId);
      const result = applyStorageQuery(rows, {
        q: url.searchParams.get('q') || '',
        status: url.searchParams.get('status') || 'all',
        sort: url.searchParams.get('sort') || 'date_desc',
        limit: url.searchParams.get('limit') || 100,
        offset: url.searchParams.get('offset') || 0,
      });
      return json({ project_id: projectId, ...result });
    }

    if (request.method === 'POST' && path === '/api/console/storage/cleanup') {
      const body = await readJson(request);
      const nowMs = Date.now();
      const rows = await loadAllRows(env, projectId);
      const expired = rows.filter((row) => isExpiredRow(row, nowMs));
      const freedBytes = expired.reduce((sum, r) => sum + Number(r.size_bytes || 0), 0);
      if (body.dry_run) {
        return json({ dry_run: true, count: expired.length, freed_bytes: freedBytes, tokens: expired.map((r) => r.token) });
      }
      let deleted = 0;
      let freed = 0;
      const failures = [];
      for (const row of expired.slice(0, CLEANUP_BATCH)) {
        try {
          freed += await deleteStored(env, row);
          deleted += 1;
        } catch (_) {
          failures.push(row.token);
        }
      }
      return json({ ok: true, deleted, freed_bytes: freed, failures });
    }

    if (request.method === 'POST' && path === '/api/console/storage/bulk-delete') {
      const body = await readJson(request);
      const tokens = Array.isArray(body.tokens) ? body.tokens.map(String).filter(Boolean) : [];
      let deleted = 0;
      let freed = 0;
      const missing = [];
      const failures = [];
      for (const token of tokens.slice(0, CLEANUP_BATCH)) {
        const row = await getRow(env, token, projectId);
        if (!row) {
          missing.push(token);
          continue;
        }
        try {
          freed += await deleteStored(env, row);
          deleted += 1;
        } catch (_) {
          failures.push(token);
        }
      }
      return json({ ok: true, deleted, freed_bytes: freed, missing, failures });
    }

    const action = path.match(/^\/api\/console\/storage\/([^/]+)\/(extend|download-url)$/);
    if (request.method === 'POST' && action) {
      const token = decodeURIComponent(action[1]);
      const row = await getRow(env, token, projectId);
      if (!row) return storageError(new Error('File not found.'), 404);
      if (action[2] === 'extend') {
        const body = await readJson(request);
        const expiresAt = parseStorageExpiry(body.expires_in || '7d');
        const updated = { ...row, expires_at: expiresAt };
        await putMeta(env, updated);
        try {
          await db(env)
            .prepare('UPDATE agent_files SET expires_at = ? WHERE token = ?')
            .bind(expiresAt, token)
            .run();
        } catch (_) {}
        return json({ ok: true, token, expires_at: expiresAt });
      }
      // download-url
      if (!s3Configured(env)) return storageError(new Error('Storage is not configured on the worker.'), 503);
      await bumpDownloads(env, token);
      const downloadUrl = await presignGet(env, row.stored_name, 300);
      return json({
        ok: true,
        token,
        filename: row.original_name,
        content_type: row.content_type || '',
        size_bytes: Number(row.size_bytes || 0),
        download_url: downloadUrl,
        expires_in_seconds: 300,
        expired: isExpiredRow(row, Date.now()),
      });
    }

    const single = path.match(/^\/api\/console\/storage\/([^/]+)$/);
    if (request.method === 'DELETE' && single) {
      const token = decodeURIComponent(single[1]);
      const row = await getRow(env, token, projectId);
      if (!row) return storageError(new Error('File not found.'), 404);
      const freed = await deleteStored(env, row);
      return json({ ok: true, deleted: 1, freed_bytes: freed, token });
    }

    return storageError(new Error('Unknown storage endpoint.'), 404);
  } catch (error) {
    return storageError(error, 400);
  }
}
