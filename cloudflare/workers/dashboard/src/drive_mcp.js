/**
 * Public Google Drive MCP bridge for the Cloudflare stack.
 *
 * The public /Drive/MCP endpoint (Cloudflare Pages worker) forwards Drive tool
 * calls here. This module resolves the project's stored Google connection
 * (Supabase provider_connections), refreshes the OAuth access token when it is
 * expired, and calls the Google Drive REST API v3 directly from Cloudflare.
 *
 * No AgentMesh authorization token is required on the public MCP endpoint.
 * Access is controlled by the project's Google Drive integration and tool
 * toggles. Provider credentials never leave the worker.
 */

import { resolveAccessToken } from "./colab_mcp.js";
import { sbSelect, sbInsert, sbUpdate, sbUpdateWhere, sbDeleteWhere } from "./supabase.js";

const DRIVE_API_URL = "https://www.googleapis.com/drive/v3";
const DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files";
const DEFAULT_TIMEOUT_MS = 60000;
const FILE_TIMEOUT_MS = 300000;
const MAX_RETRIES = 2;
const MAX_PAGES = 10;
const DRIVE_INLINE_MAX_BYTES = 4 * 1024 * 1024;
const JOB_LEASE_SECONDS = 870;
const JOB_CONTROL_TOOLS = new Set(["drive_job_status", "drive_job_cancel", "drive_job_list"]);

const RPC_APP_ERROR = -32000;
const RPC_INTEGRATION_DISABLED = -32001;
const RPC_INTEGRATION_NOT_CONFIGURED = -32002;
const RPC_TOOL_NOT_PERMITTED = -32003;

const CANONICAL_TOOLS = [
  "search_files",
  "list_recent_files",
  "get_file_metadata",
  "get_file_permissions",
  "read_file_content",
  "download_file_content",
  "create_file",
  "copy_file",
  "delete_file",
];

const TOOL_ALIASES = {};
for (const name of CANONICAL_TOOLS) {
  TOOL_ALIASES[name] = name;
  TOOL_ALIASES[`drive_${name}`] = name;
}

const FILE_TOOLS = new Set([
  "read_file_content",
  "download_file_content",
  "create_file",
  "copy_file",
]);

const FILE_FIELDS_BASE = (
  "id,name,description,mimeType,createdTime,modifiedTime,size,parents,"
  + "webViewLink,trashed,"
  + "owners(displayName,emailAddress),"
  + "permissions(id,type,role,emailAddress,displayName)"
);

const PERMISSION_FIELDS = (
  "id,type,role,emailAddress,displayName,allowFileDiscovery,"
  + "expirationTime,deleted,photoLink"
);

const COMMENT_FIELDS = "id,author(displayName,emailAddress),content,createdTime,modifiedTime,resolved";
const PERMISSION_LIST_FIELDS = `nextPageToken,permissions(${PERMISSION_FIELDS})`;
const COMMENT_LIST_FIELDS = `nextPageToken,comments(${COMMENT_FIELDS})`;

const GOOGLE_EXPORT_TYPES = {
  "application/vnd.google-apps.document": "text/plain",
  "application/vnd.google-apps.spreadsheet": "text/csv",
  "application/vnd.google-apps.presentation": "text/plain",
};

class DriveRpcError extends Error {
  constructor(code, message, data = undefined) {
    super(message);
    this.name = "DriveRpcError";
    this.rpcCode = code;
    this.rpcData = data;
  }
}

function rpcError(code, message, data = undefined) {
  return new DriveRpcError(code, message, data);
}

function asError(err) {
  if (typeof err?.rpcCode === "number") return err;
  return rpcError(RPC_APP_ERROR, String(err?.message || err));
}

function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}

function mcpContent(payload) {
  const value = payload && typeof payload === "object" ? payload : { result: payload };
  return {
    content: [{ type: "text", text: JSON.stringify(value) }],
    structuredContent: value,
  };
}

function invalidArgs(message) {
  return rpcError(RPC_APP_ERROR, message, { code: "drive_invalid_arguments", status_code: 400 });
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function driveResult(canonical, payload) {
  return {
    ok: true,
    integration: "google_drive",
    tool: canonical,
    result: { content: [{ type: "text", text: JSON.stringify(payload) }] },
    endpoint: DRIVE_API_URL,
  };
}

function upstreamError(status, text) {
  let data = {};
  try {
    data = JSON.parse(text);
  } catch (_) {}
  const errObj = data && typeof data.error === "object" ? data.error : {};
  const rawMsg = String(errObj.message || "").trim();
  let message = rawMsg || `Google Drive request failed (${status}).`;
  let code = "drive_upstream_error";
  if (status === 401) {
    code = "drive_auth_failed";
  } else if (status === 403) {
    if (/insufficient authentication scopes|insufficient.*scope/i.test(rawMsg)) {
      code = "drive_reconnect_required";
      message = "Google Drive permission is missing. Reconnect the Google account in Connected accounts.";
    } else {
      code = "drive_permission_denied";
    }
  } else if (status === 404) {
    code = "drive_file_not_found";
  } else if (status === 429) {
    code = "drive_rate_limited";
  }
  return rpcError(RPC_APP_ERROR, message, { code, upstream_status: status });
}

function buildUrl(baseUrl, path, params = {}) {
  const url = new URL(baseUrl.replace(/\/+$/, "") + path);
  for (const [key, value] of Object.entries(params || {})) {
    if (value !== undefined && value !== null && value !== "") url.searchParams.set(key, String(value));
  }
  return url;
}

/**
 * Call the Drive REST API with a per-attempt timeout and retries for transient
 * 429/5xx responses. Returns parsed JSON or raw bytes.
 */
async function driveFetch(ctx, method, path, {
  params = {},
  jsonBody = undefined,
  body = undefined,
  headers = {},
  timeoutMs = DEFAULT_TIMEOUT_MS,
  binary = false,
  baseUrl = DRIVE_API_URL,
} = {}) {
  const url = buildUrl(baseUrl, path, params);
  const requestHeaders = {
    Authorization: `Bearer ${ctx.accessToken}`,
    Accept: "application/json",
    ...headers,
  };
  let payload = body;
  if (jsonBody !== undefined) {
    payload = JSON.stringify(jsonBody);
    requestHeaders["content-type"] = "application/json";
  }

  for (let attempt = 0; ; attempt += 1) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    let resp;
    try {
      resp = await fetch(url.toString(), {
        method,
        headers: requestHeaders,
        body: payload,
        redirect: "manual",
        signal: controller.signal,
      });
    } catch (err) {
      clearTimeout(timer);
      if (err?.name === "AbortError") {
        throw rpcError(RPC_APP_ERROR, "Timed out while contacting Google Drive.", {
          code: "drive_timeout",
          upstream_status: 504,
        });
      }
      throw rpcError(RPC_APP_ERROR, "Could not reach Google Drive.", {
        code: "drive_unreachable",
      });
    }

    if ([429, 500, 502, 503, 504].includes(resp.status) && attempt < MAX_RETRIES) {
      clearTimeout(timer);
      const retryAfter = parseInt(resp.headers.get("retry-after") || "", 10);
      const waitMs = Number.isFinite(retryAfter) && retryAfter > 0
        ? Math.min(retryAfter * 1000, 5000)
        : 500 * (attempt + 1);
      try { await resp.body?.cancel(); } catch (_) {}
      await sleep(waitMs);
      continue;
    }

    try {
      if (!resp.ok) {
        const text = await resp.text();
        throw upstreamError(resp.status, text);
      }
      if (binary) {
        return { status: resp.status, bytes: new Uint8Array(await resp.arrayBuffer()) };
      }
      const text = await resp.text();
      let json = {};
      if (text) {
        try {
          json = JSON.parse(text);
        } catch (_) {
          json = { raw: text.slice(0, 4000) };
        }
      }
      return { status: resp.status, text, json };
    } catch (err) {
      if (err?.name === "AbortError") {
        throw rpcError(RPC_APP_ERROR, "Timed out while contacting Google Drive.", {
          code: "drive_timeout",
          upstream_status: 504,
        });
      }
      throw err;
    } finally {
      clearTimeout(timer);
    }
  }
}

function filePath(fileId) {
  return `/files/${encodeURIComponent(fileId)}`;
}

function parsePageSize(args) {
  const raw = args?.pageSize ?? 100;
  const value = Number(raw);
  if (!Number.isFinite(value)) throw invalidArgs("pageSize must be a number.");
  return Math.max(1, Math.min(Math.trunc(value), 1000));
}

function pageParams(args, { fields, orderBy = "" } = {}) {
  const params = {
    pageSize: parsePageSize(args),
    fields,
    includeItemsFromAllDrives: "true",
    supportsAllDrives: "true",
  };
  if (orderBy) params.orderBy = orderBy;
  const pageToken = String(args?.pageToken ?? "").trim();
  if (pageToken) params.pageToken = pageToken;
  return params;
}

function normalizeQuery(args) {
  const raw = String(args?.query ?? args?.q ?? "").trim();
  return raw.replace(/\btitle\b/g, "name");
}

function orderByValue(args) {
  const value = String(args?.orderBy ?? args?.order_by ?? "recency").trim();
  return {
    recency: "modifiedTime desc",
    lastModified: "modifiedTime desc",
    lastModifiedByMe: "modifiedByMeTime desc",
  }[value] || value;
}

function requireFileId(args) {
  const fileId = String(args?.fileId ?? args?.file_id ?? "").trim();
  if (!fileId) throw invalidArgs("fileId is required.");
  return fileId;
}

function stripAsyncArg(args) {
  const out = { ...(args || {}) };
  delete out.async;
  return out;
}

function exportMimeFor(metadata, override) {
  const mime = String(metadata?.mimeType || "");
  if (!mime.startsWith("application/vnd.google-apps.")) return null;
  if (typeof override === "string" && override.trim()) return override.trim();
  return GOOGLE_EXPORT_TYPES[mime] || "text/plain";
}

async function getFile(ctx, fileId, { timeoutMs, excludeSnippets = false } = {}) {
  void excludeSnippets;
  const res = await driveFetch(ctx, "GET", filePath(fileId), {
    params: { fields: FILE_FIELDS_BASE, supportsAllDrives: "true" },
    timeoutMs,
  });
  return res.json;
}

async function fetchMedia(ctx, metadata, fileId, args, { timeoutMs, binary }) {
  const exportMime = exportMimeFor(metadata, args?.exportMimeType ?? args?.export_mime_type);
  if (exportMime) {
    const res = await driveFetch(ctx, "GET", `${filePath(fileId)}/export`, {
      params: { mimeType: exportMime },
      timeoutMs,
      binary,
    });
    return { response: res, contentType: exportMime };
  }
  const res = await driveFetch(ctx, "GET", filePath(fileId), {
    params: { alt: "media", supportsAllDrives: "true" },
    timeoutMs,
    binary,
  });
  return {
    response: res,
    contentType: binary
      ? String(metadata?.mimeType || "application/octet-stream")
      : String(metadata?.mimeType || "text/plain"),
  };
}

function base64ToBytes(value) {
  const raw = String(value).replace(/\s+/g, "");
  if (!raw || raw.length % 4 !== 0 || !/^[A-Za-z0-9+/]*={0,2}$/.test(raw)) {
    throw invalidArgs("base64Content is not valid base64.");
  }
  try {
    const binary = atob(raw);
    const out = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) out[i] = binary.charCodeAt(i);
    return out;
  } catch (_) {
    throw invalidArgs("base64Content is not valid base64.");
  }
}

function bytesToBase64(bytes) {
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

function concatBytes(...parts) {
  const total = parts.reduce((sum, part) => sum + part.length, 0);
  const out = new Uint8Array(total);
  let offset = 0;
  for (const part of parts) {
    out.set(part, offset);
    offset += part.length;
  }
  return out;
}

async function searchFiles(ctx, args, timeoutMs) {
  const query = normalizeQuery(args);
  if (!query) throw invalidArgs("query is required.");
  const params = pageParams(args, {
    fields: `nextPageToken,files(${FILE_FIELDS_BASE})`,
    orderBy: "modifiedTime desc",
  });
  params.q = query;
  const res = await driveFetch(ctx, "GET", "/files", { params, timeoutMs });
  return driveResult("search_files", {
    files: res.json.files || [],
    nextPageToken: res.json.nextPageToken || "",
  });
}

async function listRecentFiles(ctx, args, timeoutMs) {
  const params = pageParams(args, {
    fields: `nextPageToken,files(${FILE_FIELDS_BASE})`,
    orderBy: orderByValue(args),
  });
  const res = await driveFetch(ctx, "GET", "/files", { params, timeoutMs });
  return driveResult("list_recent_files", {
    files: res.json.files || [],
    nextPageToken: res.json.nextPageToken || "",
  });
}

async function getFileMetadata(ctx, args, timeoutMs) {
  const metadata = await getFile(ctx, requireFileId(args), {
    timeoutMs,
    excludeSnippets: Boolean(args?.excludeContentSnippets),
  });
  return driveResult("get_file_metadata", metadata);
}

async function getFilePermissions(ctx, args, timeoutMs) {
  const fileId = requireFileId(args);
  const permissions = [];
  let pageToken = "";
  for (let page = 0; page < MAX_PAGES; page += 1) {
    const params = {
      fields: PERMISSION_LIST_FIELDS,
      pageSize: 100,
      supportsAllDrives: "true",
    };
    if (pageToken) params.pageToken = pageToken;
    const res = await driveFetch(ctx, "GET", `${filePath(fileId)}/permissions`, { params, timeoutMs });
    permissions.push(...(res.json.permissions || []));
    pageToken = String(res.json.nextPageToken || "");
    if (!pageToken) break;
  }
  return driveResult("get_file_permissions", permissions);
}

async function fetchComments(ctx, fileId, timeoutMs) {
  const comments = [];
  let pageToken = "";
  for (let page = 0; page < 5; page += 1) {
    const params = { fields: COMMENT_LIST_FIELDS, pageSize: 100 };
    if (pageToken) params.pageToken = pageToken;
    const res = await driveFetch(ctx, "GET", `${filePath(fileId)}/comments`, { params, timeoutMs });
    comments.push(...(res.json.comments || []));
    pageToken = String(res.json.nextPageToken || "");
    if (!pageToken) break;
  }
  return comments;
}

async function readFileContent(ctx, args, timeoutMs) {
  const fileId = requireFileId(args);
  const metadata = await getFile(ctx, fileId, { timeoutMs });
  const { response, contentType } = await fetchMedia(ctx, metadata, fileId, args, {
    timeoutMs,
    binary: true,
  });
  const text = new TextDecoder("utf-8", { fatal: false }).decode(response.bytes || new Uint8Array());
  const payload = {
    fileId,
    name: metadata.name || "",
    mimeType: contentType,
    content: text,
  };
  if (args?.includeComments) payload.comments = await fetchComments(ctx, fileId, timeoutMs);
  return driveResult("read_file_content", payload);
}

async function openDriveMediaStream(ctx, url, timeoutMs) {
  for (let attempt = 0; ; attempt += 1) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    let resp;
    try {
      resp = await fetch(url.toString(), {
        headers: { Authorization: `Bearer ${ctx.accessToken}`, Accept: "*/*" },
        redirect: "manual",
        signal: controller.signal,
      });
    } catch (err) {
      clearTimeout(timer);
      if (err?.name === "AbortError") {
        throw rpcError(RPC_APP_ERROR, "Timed out while contacting Google Drive.", {
          code: "drive_timeout",
          upstream_status: 504,
        });
      }
      throw rpcError(RPC_APP_ERROR, "Could not reach Google Drive.", { code: "drive_unreachable" });
    }
    if ([429, 500, 502, 503, 504].includes(resp.status) && attempt < MAX_RETRIES) {
      clearTimeout(timer);
      try { await resp.body?.cancel(); } catch (_) {}
      await sleep(500 * (attempt + 1));
      continue;
    }
    if (!resp.ok) {
      const text = await resp.text().catch(() => "");
      clearTimeout(timer);
      throw upstreamError(resp.status, text);
    }
    const length = parseInt(resp.headers.get("content-length") || "", 10);
    return {
      resp,
      contentLength: Number.isFinite(length) && length >= 0 ? length : 0,
      finish: () => clearTimeout(timer),
    };
  }
}

function dropzoneOrigin(ctx) {
  const origin = String(ctx.publicOrigin || "").replace(/\/+$/, "");
  if (!origin) {
    throw rpcError(RPC_APP_ERROR, "Downloaded file is too large for an inline MCP response.", {
      code: "drive_dropzone_unavailable",
    });
  }
  return origin;
}

function storagePayload(completeData, initData, filename, sizeBytes) {
  const token = completeData.token || initData.token;
  const downloadUrl = completeData.download_url || initData.download_url || "";
  const savedSize = Number(completeData.size_bytes || sizeBytes || 0);
  const expiresAt = completeData.expires_at || initData.expires_at || "";
  return {
    saved_to_storage: true,
    token,
    artifact_id: token,
    filename: completeData.filename || filename,
    size_bytes: savedSize,
    download_url: downloadUrl,
    expires_at: expiresAt,
    artifact: {
      artifact_id: token,
      token,
      download_url: downloadUrl,
      filename: completeData.filename || filename,
      size_bytes: savedSize,
      expires_at: expiresAt,
    },
  };
}

async function saveDropzoneBytes(ctx, filename, contentType, bytes, expiresIn) {
  const origin = dropzoneOrigin(ctx);
  const initForm = new FormData();
  initForm.set("filename", filename);
  initForm.set("content_type", contentType);
  initForm.set("size_bytes", String(bytes.length));
  initForm.set("project_id", ctx.projectId || "default");
  initForm.set("expires_in", expiresIn || "7d");
  const initResp = await fetch(`${origin}/api/v1/agent/uploads/init`, { method: "POST", body: initForm });
  const initData = await initResp.json().catch(() => ({}));
  if (!initResp.ok || !initData.upload?.url) {
    throw rpcError(RPC_APP_ERROR, `Could not create artifact upload (${initResp.status}).`, {
      code: "artifact_init_failed",
    });
  }
  const putResp = await fetch(initData.upload.url, {
    method: "PUT",
    body: bytes,
    headers: { "content-type": contentType },
  });
  if (!putResp.ok) {
    throw rpcError(RPC_APP_ERROR, `Artifact upload failed (${putResp.status}).`, {
      code: "artifact_upload_failed",
    });
  }
  const completeForm = new FormData();
  completeForm.set("token", initData.token);
  completeForm.set("size_bytes", String(bytes.length));
  const completeResp = await fetch(`${origin}/api/v1/agent/uploads/complete`, {
    method: "POST",
    body: completeForm,
  });
  const completeData = await completeResp.json().catch(() => ({}));
  if (!completeResp.ok || !completeData.ok) {
    throw rpcError(RPC_APP_ERROR, `Artifact finalize failed (${completeResp.status}).`, {
      code: "artifact_complete_failed",
    });
  }
  return storagePayload(completeData, initData, filename, bytes.length);
}

/**
 * Stream a large Drive response to AgentMesh storage through S3 multipart
 * upload. Only one part (about 8 MB) is held in memory at a time, so large
 * downloads never hit response or memory limits from base64 inflation.
 */
async function saveDropzoneStream(ctx, filename, contentType, stream, knownSize, expiresIn) {
  const origin = dropzoneOrigin(ctx);
  const minPart = 8 * 1024 * 1024;
  const scaled = Math.ceil(Math.ceil(knownSize / 1000) / (1024 * 1024)) * 1024 * 1024;
  const partSize = Math.max(minPart, scaled);
  const initResp = await fetch(`${origin}/api/v1/agent/uploads/multipart/init`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      filename,
      content_type: contentType,
      size_bytes: knownSize,
      part_size_bytes: partSize,
      project_id: ctx.projectId || "default",
      expires_in: expiresIn || "7d",
    }),
  });
  const initData = await initResp.json().catch(() => ({}));
  if (!initResp.ok || !Array.isArray(initData.parts) || !initData.parts.length) {
    throw rpcError(RPC_APP_ERROR, `Could not create multipart upload (${initResp.status}).`, {
      code: "artifact_init_failed",
    });
  }
  const partUrls = initData.parts;
  const uploaded = [];
  let partIndex = 0;
  let total = 0;
  let pending = [];
  let pendingLen = 0;

  const flushPart = async () => {
    if (pendingLen === 0) return;
    if (partIndex >= partUrls.length) {
      throw rpcError(RPC_APP_ERROR, "Drive file is larger than its reported size.", {
        code: "drive_size_mismatch",
      });
    }
    const part = new Uint8Array(pendingLen);
    let offset = 0;
    for (const chunk of pending) {
      part.set(chunk, offset);
      offset += chunk.length;
    }
    pending = [];
    pendingLen = 0;
    const partNumber = Number(partUrls[partIndex].part_number || partIndex + 1);
    const putResp = await fetch(partUrls[partIndex].url, { method: "PUT", body: part });
    if (!putResp.ok) {
      throw rpcError(RPC_APP_ERROR, `Artifact part upload failed (${putResp.status}).`, {
        code: "artifact_upload_failed",
      });
    }
    const etag = putResp.headers.get("etag") || "";
    if (!etag) {
      throw rpcError(RPC_APP_ERROR, "Artifact part upload returned no ETag.", {
        code: "artifact_upload_failed",
      });
    }
    uploaded.push({ part_number: partNumber, etag });
    partIndex += 1;
  };

  const reader = stream.getReader();
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!value || !value.length) continue;
      total += value.length;
      let offset = 0;
      while (offset < value.length) {
        const take = Math.min(partSize - pendingLen, value.length - offset);
        pending.push(value.subarray(offset, offset + take));
        pendingLen += take;
        offset += take;
        if (pendingLen >= partSize) await flushPart();
      }
    }
    if (pendingLen > 0) await flushPart();
  } catch (err) {
    try { await reader.cancel(); } catch (_) {}
    try {
      await fetch(`${origin}/api/v1/agent/uploads/multipart/abort`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ token: initData.token, upload_id: initData.upload_id }),
      });
    } catch (_) {}
    throw err;
  } finally {
    try { reader.releaseLock(); } catch (_) {}
  }

  if (!uploaded.length) {
    throw rpcError(RPC_APP_ERROR, "Google Drive returned an empty file.", { code: "drive_empty_file" });
  }
  const completeResp = await fetch(`${origin}/api/v1/agent/uploads/multipart/complete`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      token: initData.token,
      upload_id: initData.upload_id,
      parts: uploaded,
      size_bytes: total,
    }),
  });
  const completeData = await completeResp.json().catch(() => ({}));
  if (!completeResp.ok || !completeData.ok) {
    throw rpcError(RPC_APP_ERROR, `Artifact finalize failed (${completeResp.status}).`, {
      code: "artifact_complete_failed",
    });
  }
  return storagePayload(completeData, initData, filename, total);
}

async function downloadFileContent(ctx, args, timeoutMs) {
  const fileId = requireFileId(args);
  const metadata = await getFile(ctx, fileId, { timeoutMs });
  const forceStorage = Boolean(args?.save_to_dropzone ?? args?.saveToDropzone ?? args?.save_to_storage);
  const expiresIn = String(args?.expires_in ?? args?.expiresIn ?? "7d");
  const exportMime = exportMimeFor(metadata, args?.exportMimeType ?? args?.export_mime_type);
  const url = exportMime
    ? buildUrl(DRIVE_API_URL, `${filePath(fileId)}/export`, { mimeType: exportMime })
    : buildUrl(DRIVE_API_URL, filePath(fileId), { alt: "media", supportsAllDrives: "true" });
  const contentType = exportMime || String(metadata?.mimeType || "application/octet-stream");
  const filename = String(metadata?.name || `${fileId}.bin`);
  const opened = await openDriveMediaStream(ctx, url, timeoutMs);
  const { resp } = opened;
  try {
    const metaSize = parseInt(String(metadata?.size || ""), 10) || 0;
    const knownSize = opened.contentLength || metaSize;
    if (knownSize > DRIVE_INLINE_MAX_BYTES) {
      const saved = await saveDropzoneStream(ctx, filename, contentType, resp.body, knownSize, expiresIn);
      return driveResult("download_file_content", {
        fileId,
        name: metadata.name || filename,
        mimeType: contentType,
        ...saved,
      });
    }
    const bytes = new Uint8Array(await resp.arrayBuffer());
    if (forceStorage || bytes.length > DRIVE_INLINE_MAX_BYTES) {
      const saved = await saveDropzoneBytes(ctx, filename, contentType, bytes, expiresIn);
      return driveResult("download_file_content", {
        fileId,
        name: metadata.name || filename,
        mimeType: contentType,
        ...saved,
      });
    }
    return driveResult("download_file_content", {
      fileId,
      name: metadata.name || "",
      mimeType: contentType,
      encoding: "base64",
      content: bytesToBase64(bytes),
      size_bytes: bytes.length,
    });
  } catch (err) {
    if (err?.name === "AbortError") {
      throw rpcError(RPC_APP_ERROR, "Timed out while downloading from Google Drive.", {
        code: "drive_timeout",
        upstream_status: 504,
      });
    }
    throw err;
  } finally {
    opened.finish();
  }
}

async function createMultipartFile(ctx, metadata, content, mime, timeoutMs) {
  const boundary = `agentmesh${crypto.randomUUID().replace(/-/g, "")}`;
  const prefix = new TextEncoder().encode(
    `--${boundary}\r\n`
    + "Content-Type: application/json; charset=UTF-8\r\n\r\n"
    + `${JSON.stringify(metadata)}\r\n`
    + `--${boundary}\r\n`
    + `Content-Type: ${mime}\r\n\r\n`,
  );
  const suffix = new TextEncoder().encode(`\r\n--${boundary}--\r\n`);
  const body = concatBytes(prefix, content, suffix);
  const res = await driveFetch(ctx, "POST", "", {
    baseUrl: DRIVE_UPLOAD_URL,
    params: { uploadType: "multipart", fields: FILE_FIELDS_BASE, supportsAllDrives: "true" },
    body,
    headers: { "content-type": `multipart/related; boundary=${boundary}` },
    timeoutMs,
  });
  return res.json;
}

async function createFile(ctx, args, timeoutMs) {
  const title = String(args?.title ?? args?.name ?? "").trim();
  if (!title) throw invalidArgs("title is required.");
  const textContent = args?.textContent;
  const base64Content = args?.base64Content;
  if (textContent !== undefined && base64Content !== undefined) {
    throw invalidArgs("Provide either textContent or base64Content, not both.");
  }
  let mime = String(args?.contentMimeType ?? "text/plain").trim() || "text/plain";
  let content = null;
  if (textContent !== undefined) {
    content = new TextEncoder().encode(String(textContent));
  } else if (base64Content !== undefined) {
    content = base64ToBytes(base64Content);
    mime = String(args?.contentMimeType ?? "application/octet-stream").trim() || "application/octet-stream";
  }

  const metadata = { name: title, mimeType: mime };
  const parentId = String(args?.parentId ?? "").trim();
  if (parentId) metadata.parents = [parentId];

  let data;
  if (content === null) {
    const res = await driveFetch(ctx, "POST", "/files", {
      params: { fields: FILE_FIELDS_BASE, supportsAllDrives: "true" },
      jsonBody: metadata,
      timeoutMs,
    });
    data = res.json;
  } else {
    data = await createMultipartFile(ctx, metadata, content, mime, timeoutMs);
  }
  return driveResult("create_file", data);
}

async function copyFile(ctx, args, timeoutMs) {
  const fileId = requireFileId(args);
  const metadata = {};
  const title = String(args?.title ?? args?.name ?? "").trim();
  if (title) metadata.name = title;
  const parentId = String(args?.parentId ?? "").trim();
  if (parentId) metadata.parents = [parentId];
  const res = await driveFetch(ctx, "POST", `${filePath(fileId)}/copy`, {
    params: { fields: FILE_FIELDS_BASE, supportsAllDrives: "true" },
    jsonBody: metadata,
    timeoutMs,
  });
  return driveResult("copy_file", res.json);
}

async function deleteFile(ctx, args, timeoutMs) {
  const fileId = requireFileId(args);
  await driveFetch(ctx, "DELETE", filePath(fileId), {
    params: { supportsAllDrives: "true" },
    timeoutMs,
  });
  return driveResult("delete_file", { fileId, deleted: true });
}

const HANDLERS = {
  search_files: searchFiles,
  list_recent_files: listRecentFiles,
  get_file_metadata: getFileMetadata,
  get_file_permissions: getFilePermissions,
  read_file_content: readFileContent,
  download_file_content: downloadFileContent,
  create_file: createFile,
  copy_file: copyFile,
  delete_file: deleteFile,
};

async function dispatchDriveTool(ctx, canonical, args) {
  const handler = HANDLERS[canonical];
  if (!handler) throw rpcError(-32601, `Unknown Drive tool: ${canonical}`);
  const timeoutMs = FILE_TOOLS.has(canonical) ? FILE_TIMEOUT_MS : DEFAULT_TIMEOUT_MS;
  return await handler(ctx, args || {}, timeoutMs);
}

function jobPublicView(job) {
  const out = {
    job_id: job.id,
    id: job.id,
    project_id: job.project_id,
    tool: job.tool_name,
    status: job.status,
    progress: Number(job.progress || 0),
    progress_message: job.progress_message || null,
    attempts: Number(job.attempts || 0),
    created_at: job.created_at,
    started_at: job.started_at || null,
    finished_at: job.finished_at || null,
    updated_at: job.updated_at,
  };
  if (job.status === "completed" && job.result !== undefined) out.result = job.result;
  if (job.error) {
    out.error = job.error;
    out.error_code = job.error_code || null;
  }
  return out;
}

async function findDriveJob(env, projectId, jobId) {
  const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "drive_jobs", {
    select: "*",
    filters: { id: `eq.${jobId}`, project_id: `eq.${projectId}` },
    limit: 1,
  }).catch(() => []);
  return Array.isArray(rows) && rows[0] ? rows[0] : null;
}

/** Plain HTTP polling endpoint: GET /internal/drive/jobs/{id}?project_id=... */
export async function handleDriveJobStatusHttp(request, env, jobId) {
  const url = new URL(request.url);
  const projectId = String(url.searchParams.get("project_id") || "default").trim() || "default";
  try {
    const job = await findDriveJob(env, projectId, jobId);
    if (!job) {
      return jsonResponse({ ok: false, error: { code: "job_not_found", message: `Job not found: ${jobId}` } }, 404);
    }
    return jsonResponse({ ok: true, ...jobPublicView(job) });
  } catch (err) {
    const e = asError(err);
    return jsonResponse({ ok: false, error: { code: e.rpcData?.code || "job_error", message: e.message } }, 500);
  }
}

async function handleDriveJobControl(env, projectId, toolName, args) {
  if (toolName === "drive_job_list") {
    const limit = Math.max(1, Math.min(parseInt(String(args.limit || 20), 10) || 20, 50));
    const filters = { project_id: `eq.${projectId}` };
    if (args.status) filters.status = `eq.${String(args.status).trim()}`;
    const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "drive_jobs", {
      select: "id,project_id,tool_name,status,progress,progress_message,error,error_code,attempts,created_at,started_at,finished_at,updated_at",
      filters,
      order: "created_at.desc",
      limit,
    }).catch(() => []);
    const list = Array.isArray(rows) ? rows : [];
    return mcpContent({ count: list.length, jobs: list.map(jobPublicView) });
  }

  const jobId = String(args.job_id || args.id || "").trim();
  if (!jobId) throw rpcError(-32602, "job_id is required.");
  const job = await findDriveJob(env, projectId, jobId);
  if (!job) throw rpcError(-32000, `Job not found: ${jobId}`);

  if (toolName === "drive_job_status") return mcpContent(jobPublicView(job));

  // drive_job_cancel: pending jobs stop immediately. A running job is marked
  // cancelled and its result is discarded.
  if (job.status === "pending" || job.status === "running") {
    const now = new Date().toISOString();
    const running = job.status === "running";
    const updated = await sbUpdateWhere(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "drive_jobs", {
      id: `eq.${jobId}`,
      status: `in.(${job.status})`,
    }, {
      status: "cancelled",
      error: running
        ? "Cancel requested. A Drive transfer already in progress may finish in the background."
        : "Cancelled by client.",
      error_code: running ? "job_cancel_requested" : "job_cancelled",
      finished_at: now,
      updated_at: now,
    });
    const changed = Array.isArray(updated) && updated.length > 0;
    if (!changed) {
      const fresh = await findDriveJob(env, projectId, jobId);
      if (fresh && fresh.status === "cancelled") return mcpContent({ ok: true, job_id: jobId, status: "cancelled" });
      throw rpcError(-32000, `Job can no longer be cancelled (job is ${fresh?.status || "unknown"}).`);
    }
    return mcpContent({
      ok: true,
      job_id: jobId,
      status: "cancelled",
      ...(running ? { note: "The running Drive transfer may finish in the background." } : {}),
    });
  }
  if (job.status === "cancelled") return mcpContent({ ok: true, job_id: jobId, status: "cancelled" });
  throw rpcError(-32000, `Only pending or running jobs can be cancelled (job is ${job.status}).`);
}

async function claimDriveJob(env) {
  const supabaseUrl = String(env.SUPABASE_URL || "").replace(/\/+$/, "");
  if (!supabaseUrl) return null;
  const headers = {
    apikey: env.SUPABASE_SERVICE_ROLE_KEY,
    Authorization: `Bearer ${env.SUPABASE_SERVICE_ROLE_KEY}`,
    "content-type": "application/json",
    accept: "application/json",
  };
  try {
    const resp = await fetch(`${supabaseUrl}/rest/v1/rpc/agentmesh_claim_drive_job`, {
      method: "POST",
      headers,
      body: JSON.stringify({ p_status: "pending" }),
    });
    if (resp.ok) {
      const data = await resp.json();
      const row = Array.isArray(data) ? data[0] : data;
      if (row && typeof row === "object" && row.id) return row;
      if (Array.isArray(data)) return null;
    }
  } catch (_) {}
  const pending = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "drive_jobs", {
    select: "*",
    filters: { status: "eq.pending" },
    order: "created_at.asc",
    limit: 5,
  }).catch(() => []);
  for (const row of (Array.isArray(pending) ? pending : [])) {
    const now = new Date().toISOString();
    try {
      const updated = await sbUpdateWhere(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "drive_jobs", {
        id: `eq.${row.id}`,
        status: "eq.pending",
      }, {
        status: "running",
        attempts: Number(row.attempts || 0) + 1,
        claimed_at: now,
        started_at: now,
        updated_at: now,
      });
      const claimed = Array.isArray(updated) ? updated[0] : null;
      if (claimed && claimed.id) return claimed;
    } catch (_) {}
  }
  return null;
}

async function processDriveJob(env, job) {
  const nowIso = () => new Date().toISOString();
  const updateRunning = async (patch) => {
    try {
      await sbUpdateWhere(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "drive_jobs", {
        id: `eq.${job.id}`,
        status: "eq.running",
      }, patch);
    } catch (_) {}
  };
  try {
    await updateRunning({ progress: 10, progress_message: "Running on Google Drive", updated_at: nowIso() });
    const canonical = TOOL_ALIASES[job.tool_name];
    if (!canonical) throw rpcError(-32601, `Unknown Drive tool: ${job.tool_name}`);
    const args = job.arguments && typeof job.arguments === "object" ? stripAsyncArg(job.arguments) : {};
    const accessToken = await resolveAccessToken(env, job.project_id || "default", {
      label: "Google Drive",
      code: "drive_not_configured",
    });
    const ctx = {
      accessToken,
      projectId: job.project_id || "default",
      publicOrigin: String(env.PUBLIC_BASE_URL || "https://agentmesh-aoq.pages.dev").replace(/\/+$/, ""),
    };
    const result = mcpContent(await dispatchDriveTool(ctx, canonical, args));
    // Conditional on status=running so a client cancellation is never overwritten.
    await updateRunning({
      status: "completed",
      progress: 100,
      progress_message: "Completed",
      result,
      error: null,
      error_code: null,
      finished_at: nowIso(),
      updated_at: nowIso(),
    });
  } catch (err) {
    const e = asError(err);
    await updateRunning({
      status: "failed",
      error: e.message,
      error_code: e.rpcData?.code || null,
      finished_at: nowIso(),
      updated_at: nowIso(),
    });
  }
}

export async function runPendingDriveJobs(env, maxJobs = 4) {
  if (!env?.SUPABASE_URL || !env?.SUPABASE_SERVICE_ROLE_KEY) return { processed: 0 };
  // Retention: finished jobs are deleted after 14 days (best effort).
  try {
    const cutoff = new Date(Date.now() - 14 * 24 * 60 * 60 * 1000).toISOString();
    await sbDeleteWhere(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "drive_jobs", {
      status: "in.(completed,failed,cancelled)",
      finished_at: `lt.${cutoff}`,
    });
  } catch (_) {}
  const supabaseUrl = String(env.SUPABASE_URL).replace(/\/+$/, "");
  try {
    const resp = await fetch(`${supabaseUrl}/rest/v1/rpc/agentmesh_reap_stale_drive_jobs`, {
      method: "POST",
      headers: {
        apikey: env.SUPABASE_SERVICE_ROLE_KEY,
        Authorization: `Bearer ${env.SUPABASE_SERVICE_ROLE_KEY}`,
        "content-type": "application/json",
        accept: "application/json",
      },
      body: JSON.stringify({ p_lease_seconds: JOB_LEASE_SECONDS }),
    });
    if (!resp.ok) {
      const cutoff = new Date(Date.now() - JOB_LEASE_SECONDS * 1000).toISOString();
      await sbUpdateWhere(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "drive_jobs", {
        status: "eq.running",
        claimed_at: `lt.${cutoff}`,
      }, {
        status: "failed",
        error: "Job timed out or the worker stopped before finishing.",
        error_code: "job_timeout",
        finished_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      }).catch(() => {});
    }
  } catch (_) {}
  const slots = Math.max(1, Math.min(parseInt(String(maxJobs || 4), 10) || 4, 8));
  const claimed = [];
  for (let i = 0; i < slots; i += 1) {
    const job = await claimDriveJob(env);
    if (!job) break;
    claimed.push(job);
  }
  await Promise.all(claimed.map((job) => processDriveJob(env, job)));
  return { processed: claimed.length };
}

/**
 * Handle one public Drive MCP tool call forwarded by the Cloudflare Pages
 * worker. Body: { project_id, tool, arguments, public_origin }.
 */
export async function handleDriveMcpCall(request, env) {
  let body = {};
  try {
    body = await request.json();
  } catch (_) {
    return jsonResponse({ ok: false, error: { code: -32700, message: "Request body must be valid JSON." } }, 400);
  }
  const projectId = String(body?.project_id || "default").trim() || "default";
  const toolName = String(body?.tool || "").trim();
  const args = body?.arguments && typeof body.arguments === "object" && !Array.isArray(body.arguments)
    ? body.arguments
    : {};
  const publicOrigin = String(body?.public_origin || env.PUBLIC_BASE_URL || "https://agentmesh-aoq.pages.dev").trim();

  if (JOB_CONTROL_TOOLS.has(toolName)) {
    try {
      const result = await handleDriveJobControl(env, projectId, toolName, args);
      return jsonResponse({ ok: true, result });
    } catch (err) {
      const e = asError(err);
      return jsonResponse({
        ok: false,
        error: { code: typeof e.rpcCode === "number" ? e.rpcCode : RPC_APP_ERROR, message: e.message, ...(e.rpcData ? { data: e.rpcData } : {}) },
      });
    }
  }

  const canonical = TOOL_ALIASES[toolName];
  if (!toolName || !canonical) {
    return jsonResponse({ ok: false, error: { code: -32601, message: `Unknown Drive tool: ${toolName}` } });
  }

  let integration = null;
  try {
    // Integration gate: the project's Google Drive integration must be enabled.
    const intRows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "integrations", {
      select: "id,key,enabled,status,last_error",
      filters: { project_id: `eq.${projectId}`, key: "in.(google_drive,drive,drivemcp)" },
      limit: 1,
    }).catch(() => []);
    integration = Array.isArray(intRows) && intRows[0] ? intRows[0] : null;
    if (integration && !Number(integration.enabled)) {
      throw rpcError(
        RPC_INTEGRATION_DISABLED,
        "This MCP integration is disabled. Enable it in MCP Connections.",
        { integration: "google_drive" },
      );
    }

    // Per-tool permission gate (website permission names are drive_*).
    const permName = `drive_${canonical}`;
    const permRows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "tool_permissions", {
      select: "tool_name,enabled",
      filters: { project_id: `eq.${projectId}`, integration_key: "in.(google_drive,drive)" },
      limit: 200,
    }).catch(() => []);
    const permList = Array.isArray(permRows) ? permRows : [];
    const match = permList.find((row) => row.tool_name === permName)
      || permList.find((row) => row.tool_name === toolName);
    if (match && match.enabled === false) {
      throw rpcError(
        RPC_TOOL_NOT_PERMITTED,
        `Tool '${permName}' is disabled in MCP Connections.`,
        { integration: "google_drive", tool: permName },
      );
    }

    // Async job mode for long transfers: explicit async=true queues a job.
    if (args.async === true) {
      const now = new Date().toISOString();
      const job = await sbInsert(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "drive_jobs", {
        project_id: projectId,
        tool_name: toolName,
        arguments: stripAsyncArg(args),
        status: "pending",
        progress: 0,
        created_at: now,
        updated_at: now,
      });
      if (integration && integration.last_error) {
        try {
          await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "integrations", integration.id, {
            last_error: null,
            last_checked_at: now,
            updated_at: now,
          });
        } catch (_) {}
      }
      return jsonResponse({
        ok: true,
        result: mcpContent({
          ok: true,
          job_id: job.id,
          id: job.id,
          tool: toolName,
          status: "pending",
          progress: 0,
          poll: "Call drive_job_status with { job_id } until status is completed or failed.",
          poll_interval_seconds: 5,
        }),
      });
    }

    const accessToken = await resolveAccessToken(env, projectId, {
      label: "Google Drive",
      code: "drive_not_configured",
    });
    const ctx = { accessToken, projectId, publicOrigin };
    const result = mcpContent(await dispatchDriveTool(ctx, canonical, stripAsyncArg(args)));
    if (integration && integration.last_error) {
      const now = new Date().toISOString();
      try {
        await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "integrations", integration.id, {
          last_error: null,
          last_checked_at: now,
          updated_at: now,
        });
      } catch (_) {}
    }
    return jsonResponse({ ok: true, result });
  } catch (err) {
    const e = asError(err);
    if (integration) {
      const now = new Date().toISOString();
      try {
        await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "integrations", integration.id, {
          last_error: e.message,
          last_checked_at: now,
          updated_at: now,
        });
      } catch (_) {}
    }
    return jsonResponse({
      ok: false,
      error: {
        code: typeof e.rpcCode === "number" ? e.rpcCode : RPC_APP_ERROR,
        message: e.message,
        ...(e.rpcData ? { data: e.rpcData } : {}),
      },
    });
  }
}

// Kept for tests and diagnostics.
export const __test = {
  CANONICAL_TOOLS,
  TOOL_ALIASES,
  DRIVE_API_URL,
  DRIVE_UPLOAD_URL,
  invalidArgs,
};
