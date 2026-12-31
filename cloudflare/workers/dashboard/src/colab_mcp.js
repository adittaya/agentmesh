/**
 * Public Colab MCP bridge for the Cloudflare stack.
 *
 * The public /Collab/MCP endpoint (Cloudflare Pages worker) forwards Colab tool
 * calls here. This module resolves the project's stored Google connection
 * (Supabase provider_connections), refreshes the OAuth access token when it is
 * expired, and calls Google's Colab MCP endpoint directly from Cloudflare.
 *
 * No AgentMesh authorization token is required on the public MCP endpoint.
 * Access is controlled by the project's Colab integration and tool toggles.
 */

import { fernetDecrypt, fernetEncrypt } from "./auth.js";
import { sbSelect, sbInsert, sbUpdate, sbUpdateWhere, sbDeleteWhere } from "./supabase.js";
import { getSharedGoogleClient } from "./google_config.js";

const COLAB_MCP_URL = "https://colaboratory.googleapis.com/mcp";
const GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token";
const MAX_INLINE_FILE_BYTES = 5 * 1024 * 1024;
const MAX_CHUNK_BYTES = 4 * 1024 * 1024;
const MAX_RANGE_BYTES = 1000000;
const DEFAULT_TIMEOUT_MS = 60000;
const LONG_TIMEOUT_MS = 300000;
const MAX_TIMEOUT_MS = 840000; // 14 min: stays inside the 15 min Cloudflare cron limit
const FILE_TIMEOUT_MS = 300000;
const ASYNC_AUTO_TIMEOUT_SECONDS = 90;
const JOB_LEASE_SECONDS = 870;
const MAX_JOB_ATTEMPTS = 20;
const JOB_CONTROL_TOOLS = new Set(["colab_job_status", "colab_job_cancel", "colab_job_list"]);
// Tools whose Colab execution can be safely reattached with the same session +
// executionId after an upstream timeout or disconnect (per Google Colab docs).
const RESUMABLE_TOOLS = new Set([
  "execute_code", "__install_packages__", "__execute_script__", "__run_file__",
  "__list_files__", "__file_info__", "__read_range__", "__write_chunk__",
  "__manage_file__", "__grep_files__", "__zip_files__", "__unzip_file__", "__system_info__",
]);

const RPC_APP_ERROR = -32000;
const RPC_INTEGRATION_DISABLED = -32001;
const RPC_INTEGRATION_NOT_CONFIGURED = -32002;
const RPC_TOOL_NOT_PERMITTED = -32003;

const CANONICAL_COLAB_TOOLS = new Set([
  "create_runtime", "list_runtimes", "get_runtime", "delete_runtime",
  "create_session", "list_sessions", "delete_session", "execute_code",
  "get_subscription", "list_runtime_specs",
]);

const TOOL_ALIASES = {
  colab_start_runtime: "create_runtime",
  colab_create_runtime: "create_runtime",
  colab_list_runtimes: "list_runtimes",
  colab_get_runtime: "get_runtime",
  colab_check_gpu: "list_runtime_specs",
  colab_list_runtime_specs: "list_runtime_specs",
  colab_create_session: "create_session",
  colab_execute_code: "execute_code",
  colab_get_execution: "execute_code",
  colab_install_packages: "__install_packages__",
  colab_upload_file: "__upload_file__",
  colab_upload_file_from_agent_file: "__upload_file_from_agent_file__",
  colab_download_file: "__download_file__",
  colab_list_sessions: "list_sessions",
  colab_delete_session: "delete_session",
  colab_stop_runtime: "delete_runtime",
  colab_delete_runtime: "delete_runtime",
  colab_get_subscription: "get_subscription",
  colab_run_parallel: "__run_parallel__",
  colab_execute_script: "__execute_script__",
  colab_download_file_to_dropzone: "__download_file__",
  colab_upload_file_from_url: "__upload_file_from_url__",
  colab_list_files: "__list_files__",
  colab_file_info: "__file_info__",
  colab_read_range: "__read_range__",
  colab_write_chunk: "__write_chunk__",
  colab_manage_file: "__manage_file__",
  colab_grep_files: "__grep_files__",
  colab_zip_files: "__zip_files__",
  colab_unzip_file: "__unzip_file__",
  colab_system_info: "__system_info__",
  colab_run_file: "__run_file__",
  colab_upload_file_to_dropzone: "__upload_to_dropzone__",
  colab_fetch_url_to_dropzone: "__fetch_url_to_dropzone__",
};

for (const name of CANONICAL_COLAB_TOOLS) TOOL_ALIASES[name] = name;

// Public tool name -> permission tool name (matches the website toggles).
const PERMISSION_NAMES = {
  create_runtime: "colab_start_runtime",
  colab_create_runtime: "colab_start_runtime",
  list_runtimes: "colab_list_runtimes",
  get_runtime: "colab_get_runtime",
  delete_runtime: "colab_stop_runtime",
  colab_delete_runtime: "colab_stop_runtime",
  list_runtime_specs: "colab_check_gpu",
  colab_list_runtime_specs: "colab_check_gpu",
  create_session: "colab_create_session",
  list_sessions: "colab_list_sessions",
  delete_session: "colab_delete_session",
  execute_code: "colab_execute_code",
  get_subscription: "colab_get_subscription",
  run_parallel: "colab_run_parallel",
  colab_run_parallel: "colab_run_parallel",
  execute_script: "colab_execute_script",
  colab_execute_script: "colab_execute_script",
  download_file_to_dropzone: "colab_download_file_to_dropzone",
  upload_file_from_url: "colab_upload_file_from_url",
};

function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}

class ColabRpcError extends Error {
  constructor(code, message, data = undefined) {
    super(message);
    this.name = "ColabRpcError";
    this.rpcCode = code;
    this.rpcData = data;
  }
}

function rpcError(code, message, data = undefined) {
  return new ColabRpcError(code, message, data);
}

function asError(err) {
  if (err instanceof ColabRpcError) return err;
  return rpcError(RPC_APP_ERROR, String(err?.message || err));
}

function pyLit(value) {
  if (value === null || value === undefined) return "None";
  if (value === true) return "True";
  if (value === false) return "False";
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : "0";
  if (typeof value === "string") return JSON.stringify(value);
  if (Array.isArray(value)) return "[" + value.map(pyLit).join(", ") + "]";
  if (typeof value === "object") {
    return "{" + Object.entries(value).map(([k, v]) => `${JSON.stringify(k)}: ${pyLit(v)}`).join(", ") + "}";
  }
  return JSON.stringify(String(value));
}

function permissionNameFor(toolName) {
  return PERMISSION_NAMES[toolName] || toolName;
}

function decodeMcpText(text, contentType = "") {
  const body = String(text || "");
  const raw = body.trim();
  if (!raw) return {};
  if (contentType.toLowerCase().includes("text/event-stream") || /^data:/m.test(raw)) {
    let payload = {};
    for (const line of raw.split(/\r?\n/)) {
      if (!line.startsWith("data:")) continue;
      const part = line.slice(5).trim();
      if (!part || part === "[DONE]") continue;
      try {
        const event = JSON.parse(part);
        if (event && typeof event === "object" && ("result" in event || "error" in event)) payload = event;
      } catch (_) {}
    }
    return Object.keys(payload).length ? payload : { raw: raw.slice(0, 200000) };
  }
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : { raw: String(parsed) };
  } catch (_) {
    // Concatenated JSON objects (progress + final result) streamed as text.
    let payload = {};
    const decoder = jsonScanner();
    let index = 0;
    while (index < raw.length) {
      while (index < raw.length && raw[index] !== "{" && raw[index] !== "[") index += 1;
      if (index >= raw.length) break;
      const found = decoder(raw, index);
      if (!found) { index += 1; continue; }
      if (found.value && typeof found.value === "object" && ("result" in found.value || "error" in found.value)) {
        payload = found.value;
      }
      index = found.end;
    }
    return Object.keys(payload).length ? payload : { raw: raw.slice(0, 200000) };
  }
}

/** Small brace-balanced JSON scanner (mirrors Python json.JSONDecoder.raw_decode). */
function jsonScanner() {
  return function rawDecode(text, start) {
    const begin = start;
    if (text[begin] !== "{" && text[begin] !== "[") return null;
    let depth = 0;
    let inString = false;
    let escaped = false;
    for (let i = begin; i < text.length; i += 1) {
      const ch = text[i];
      if (inString) {
        if (escaped) escaped = false;
        else if (ch === "\\") escaped = true;
        else if (ch === '"') inString = false;
        continue;
      }
      if (ch === '"') inString = true;
      else if (ch === "{" || ch === "[") depth += 1;
      else if (ch === "}" || ch === "]") {
        depth -= 1;
        if (depth === 0) {
          try {
            return { value: JSON.parse(text.slice(begin, i + 1)), end: i + 1 };
          } catch (_) {
            return null;
          }
        }
      }
    }
    return null;
  };
}

function toolPayload(result) {
  if (!result || typeof result !== "object") return {};
  const structured = result.structuredContent;
  if (structured && typeof structured === "object" && !Array.isArray(structured)) return structured;
  const content = result.content;
  if (Array.isArray(content) && content.length) {
    const item = content[0];
    if (item && typeof item === "object" && item.type === "text") {
      const text = String(item.text || "");
      try {
        const parsed = JSON.parse(text);
        return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : { text: String(parsed) };
      } catch (_) {
        return { text };
      }
    }
  }
  return result;
}

function mcpContent(payload) {
  const value = payload && typeof payload === "object" ? payload : { result: payload };
  return {
    content: [{ type: "text", text: JSON.stringify(value) }],
    structuredContent: value,
  };
}

export async function resolveAccessToken(env, projectId, { label = "Google Colab", code = "colab_not_configured" } = {}) {
  const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", {
    select: "id,account,label,credential_encrypted,is_active,is_enabled,status,expires_at",
    filters: { project_id: `eq.${projectId}`, provider: "in.(google,colab,google_drive)" },
    order: "is_active.desc,updated_at.desc",
    limit: 10,
  }).catch(() => []);
  const list = Array.isArray(rows) ? rows : [];
  const conn = list.find((row) => row.is_active && row.is_enabled) || list.find((row) => row.is_enabled);
  if (!conn || !conn.credential_encrypted) {
    throw rpcError(
      RPC_INTEGRATION_NOT_CONFIGURED,
      `${label} integration is not authorized. Connect a Google account in Connected accounts.`,
      { code },
    );
  }
  const secretKey = env.SECRET_KEY || "default-secret";
  let cred;
  try {
    cred = JSON.parse(await fernetDecrypt(conn.credential_encrypted, secretKey));
  } catch (_) {
    throw rpcError(
      RPC_INTEGRATION_NOT_CONFIGURED,
      "Stored Google credential could not be read. Reconnect the account in Connected accounts.",
      { code: "google_reconnect_required" },
    );
  }
  if (!cred || typeof cred !== "object") cred = {};

  const rawExpiry = cred.expires_at || conn.expires_at || "";
  const expiryMs = rawExpiry ? Date.parse(rawExpiry) : NaN;
  let accessToken = String(cred.access_token || "").trim();
  const needsRefresh = !accessToken || (Number.isFinite(expiryMs) && expiryMs <= Date.now() + 60000);
  if (!needsRefresh) return accessToken;

  const refreshToken = String(cred.refresh_token || "").trim();
  if (!refreshToken) {
    throw rpcError(
      RPC_INTEGRATION_NOT_CONFIGURED,
      "Google connection expired and has no refresh token. Connect the account again in Connected accounts.",
      { code: "google_reconnect_required" },
    );
  }
  const shared = getSharedGoogleClient(env);
  if (!shared) {
    throw rpcError(
      RPC_INTEGRATION_NOT_CONFIGURED,
      "Google OAuth is not configured on the server. Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET as Worker secrets.",
      { code: "google_oauth_not_configured" },
    );
  }
  const resp = await fetch(GOOGLE_TOKEN_URL, {
    method: "POST",
    headers: { "content-type": "application/x-www-form-urlencoded", accept: "application/json" },
    body: new URLSearchParams({
      client_id: shared.clientId,
      client_secret: shared.clientSecret,
      refresh_token: refreshToken,
      grant_type: "refresh_token",
    }).toString(),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.access_token) {
    const googleError = String(data.error || "");
    if (googleError === "invalid_grant") {
      try {
        await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", conn.id, {
          status: "expired",
          updated_at: new Date().toISOString(),
        });
      } catch (_) {}
      throw rpcError(
        RPC_INTEGRATION_NOT_CONFIGURED,
        "Google refresh token expired or was revoked. Reconnect the account in Connected accounts.",
        { code: "google_reconnect_required" },
      );
    }
    throw rpcError(
      RPC_APP_ERROR,
      `Google token refresh failed (${resp.status}${googleError ? `, ${googleError}` : ""}).`,
      { code: "google_refresh_failed" },
    );
  }
  accessToken = String(data.access_token);
  const expiresAt = data.expires_in
    ? new Date(Date.now() + Number(data.expires_in) * 1000).toISOString()
    : (cred.expires_at || "");
  const updated = {
    ...cred,
    access_token: accessToken,
    refresh_token: data.refresh_token || refreshToken,
    scope: data.scope || cred.scope || "",
    token_type: data.token_type || cred.token_type || "Bearer",
    expires_in: data.expires_in || null,
    expires_at: expiresAt || "",
    obtained_at: new Date().toISOString(),
  };
  try {
    await sbUpdate(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "provider_connections", conn.id, {
      credential_encrypted: await fernetEncrypt(JSON.stringify(updated), secretKey),
      status: "connected",
      expires_at: expiresAt || null,
      updated_at: new Date().toISOString(),
    });
  } catch (_) {}
  return accessToken;
}

async function callUpstream(ctx, toolName, args, { timeoutMs = DEFAULT_TIMEOUT_MS, retries = 0, onProgress = null } = {}) {
  const payloadArgs = { ...(args || {}) };
  if (toolName === "create_session") {
    delete payloadArgs.sessionId;
    delete payloadArgs.session_id;
  }
  if (toolName === "execute_code") {
    const timeoutValue = payloadArgs.timeout_seconds ?? payloadArgs.timeout;
    const timeoutSeconds = typeof timeoutValue === "number" ? timeoutValue : Number(timeoutValue);
    if (Number.isFinite(timeoutSeconds) && timeoutSeconds > 0) {
      timeoutMs = Math.min(Math.max(timeoutMs, timeoutSeconds * 1000), MAX_TIMEOUT_MS);
    }
    delete payloadArgs.timeout;
    delete payloadArgs.timeout_seconds;
  }
  const body = JSON.stringify({
    jsonrpc: "2.0",
    id: "agentmesh-colab_gpu",
    method: "tools/call",
    params: { name: toolName, arguments: payloadArgs },
  });
  let lastError = null;
  for (let attempt = 0; attempt <= retries; attempt += 1) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    let resp;
    try {
      resp = await fetch(COLAB_MCP_URL, {
        method: "POST",
        headers: {
          "content-type": "application/json",
          accept: "application/json, text/event-stream, */*",
          authorization: `Bearer ${ctx.accessToken}`,
          "user-agent": "AgentMesh-AI/1.0",
        },
        body,
        redirect: "manual",
        signal: controller.signal,
      });
    } catch (err) {
      clearTimeout(timer);
      if (err?.name === "AbortError") throw rpcError(RPC_APP_ERROR, "Colab request timed out.", { code: "upstream_timeout" });
      // Do not retry a network failure: the request may already have reached
      // Colab, and retrying execute_code could run code twice.
      throw rpcError(RPC_APP_ERROR, `Could not reach Google Colab: ${String(err?.message || err)}`, { code: "upstream_unreachable" });
    }
    let text = "";
    try {
      if (onProgress && resp.body && typeof resp.body.getReader === "function") {
        // Stream the body and report lightweight progress messages while the
        // Colab call is still running (used by async background jobs).
        const reader = resp.body.getReader();
        const decoder = new TextDecoder();
        let lastPush = 0;
        let seen = "";
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          const chunk = decoder.decode(value, { stream: true });
          text += chunk;
          const now = Date.now();
          if (now - lastPush >= 2000 && chunk) {
            lastPush = now;
            seen = text.length > 8000 ? text.slice(-8000) : text;
            const msg = extractProgressText(seen);
            if (msg) {
              try { await onProgress(msg); } catch (_) {}
            }
          }
        }
        text += decoder.decode();
      } else {
        text = await resp.text();
      }
    } catch (err) {
      clearTimeout(timer);
      if (err?.name === "AbortError") throw rpcError(RPC_APP_ERROR, "Colab request timed out.", { code: "upstream_timeout" });
      throw rpcError(RPC_APP_ERROR, `Colab response failed: ${String(err?.message || err)}`, { code: "upstream_read_failed" });
    }
    clearTimeout(timer);
    const data = decodeMcpText(text, resp.headers.get("content-type") || "");
    if (resp.status === 429 && attempt < retries) {
      lastError = rpcError(RPC_APP_ERROR, "Google Colab returned 429 (too many requests).", { code: "upstream_rate_limited", upstream_status: 429 });
      await sleep(attempt === 0 ? 3000 : 10000);
      continue;
    }
    if (resp.status >= 400) {
      let message = `Google Colab request failed (${resp.status}).`;
      if (data && typeof data === "object") {
        if (data.error && typeof data.error === "object" && data.error.message) message = String(data.error.message);
        else if (typeof data.error === "string") message = data.error;
        else if (data.message) message = String(data.message);
      }
      throw rpcError(RPC_APP_ERROR, message, { code: "upstream_request_failed", upstream_status: resp.status, upstream: data });
    }
    if (data && typeof data === "object" && data.error) {
      const errObj = data.error;
      const message = typeof errObj === "object" && errObj.message ? String(errObj.message) : String(errObj);
      throw rpcError(RPC_APP_ERROR, message, { code: "upstream_request_failed", upstream: data });
    }
    if (data && typeof data === "object" && "result" in data) return data.result;
    return data;
  }
  throw lastError || rpcError(RPC_APP_ERROR, "Google Colab request failed.");
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/** Pull the latest human-readable progress text from a partial MCP stream. */
function extractProgressText(text) {
  let best = "";
  const re = /"(?:message|stdout)"\s*:\s*"((?:[^"\\]|\\.)*)"/g;
  let match;
  while ((match = re.exec(text)) !== null) {
    try {
      const decoded = JSON.parse(`"${match[1]}"`);
      if (typeof decoded === "string" && decoded.trim()) best = decoded.trim();
    } catch (_) {}
  }
  return best.slice(-300);
}

function pickTargetArgs(args) {
  const out = {};
  for (const key of ["runtime", "session", "executionId"]) {
    if (args[key] !== undefined && args[key] !== null && args[key] !== "") out[key] = String(args[key]);
  }
  if (!out.session && !out.runtime) {
    const target = args.session || args.runtime || args.target || args.name;
    if (target) {
      if (String(target).includes("/sessions/")) out.session = String(target);
      else out.runtime = String(target);
    }
  }
  return out;
}

function runtimeNameOf(args) {
  const value = args.name || args.runtime || args.runtime_name || args.parent || args.session || "";
  const name = String(value).trim();
  if (!name) throw rpcError(-32602, "A runtime name is required.", { code: "colab_runtime_required" });
  const parts = name.split("/").filter(Boolean);
  const idx = parts.indexOf("runtimes");
  if (idx !== -1 && idx + 1 < parts.length) return `runtimes/${parts[idx + 1]}`;
  return parts.length ? `runtimes/${parts[parts.length - 1]}` : name;
}

function remotePathOf(args) {
  const value = args.path || args.file_path || args.remote_path || "";
  let path = String(value).trim().replace(/\\/g, "/").replace(/^\/+/, "");
  if (!path || path.startsWith("..") || path.split("/").includes("..")) {
    throw rpcError(-32602, "A safe runtime file path is required.", { code: "colab_file_path_invalid" });
  }
  if (!path.startsWith("content/")) path = `content/${path}`;
  return path;
}

function normalizeColabPath(value) {
  let p = String(value || "").trim();
  if (p.startsWith("~/")) p = p.slice(2);
  if (p === "" || p === "content") return "/content";
  if (p.startsWith("content/")) return `/${p}`;
  if (p.startsWith("/")) return p;
  return `/content/${p}`;
}

async function runtimeConnection(ctx, args) {
  const result = await callUpstream(ctx, "get_runtime", { name: runtimeNameOf(args) });
  const payload = toolPayload(result);
  const info = payload.connectionInfo;
  if (!info || typeof info !== "object") {
    throw rpcError(RPC_APP_ERROR, "The runtime did not return connection information.", { code: "colab_connection_missing" });
  }
  const baseUrl = String(info.url || "").trim().replace(/\/+$/, "");
  const token = String(info.token || "").trim();
  let parsedUrl = null;
  try { parsedUrl = new URL(baseUrl); } catch (_) {}
  if (!parsedUrl || parsedUrl.protocol !== "https:" || !parsedUrl.hostname.toLowerCase().endsWith(".colab.dev") || !token) {
    throw rpcError(RPC_APP_ERROR, "The runtime connection URL is not trusted.", { code: "colab_connection_unsafe" });
  }
  return { baseUrl, token };
}

function bytesToBase64(bytes) {
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

function base64ToBytes(b64) {
  const binary = atob(String(b64 || ""));
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

async function sha256HexBytes(bytes) {
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function putRuntimeFile(ctx, args, path, bytes) {
  const { baseUrl, token } = await runtimeConnection(ctx, args);
  const resp = await fetch(`${baseUrl}/api/contents/${path}`, {
    method: "PUT",
    headers: { "content-type": "application/json", "X-Colab-Runtime-Proxy-Token": token },
    body: JSON.stringify({ type: "file", format: "base64", content: bytesToBase64(bytes) }),
    redirect: "manual",
  });
  if (!resp.ok) {
    throw rpcError(RPC_APP_ERROR, `Colab upload failed with HTTP ${resp.status}.`, { code: "colab_upload_failed" });
  }
  return resp.status;
}

async function uploadFile(ctx, args) {
  const path = remotePathOf(args);
  let payloadText;
  let fileFormat;
  if (args.content_base64 !== undefined && args.content === undefined) {
    payloadText = String(args.content_base64);
    fileFormat = "base64";
  } else {
    payloadText = args.content;
    fileFormat = String(args.format || "text");
  }
  if (payloadText === undefined || payloadText === null) {
    throw rpcError(-32602, "Upload content is required.", { code: "colab_upload_content_required" });
  }
  const payload = String(payloadText);
  if (new TextEncoder().encode(payload).length > MAX_INLINE_FILE_BYTES) {
    throw rpcError(RPC_APP_ERROR, "Inline upload content is too large for MCP tool calls. Use colab_upload_file_from_agent_file or colab_upload_file_from_url for larger files.", { code: "colab_upload_too_large" });
  }
  const result = await runtimeConnection(ctx, args);
  const resp = await fetch(`${result.baseUrl}/api/contents/${path}`, {
    method: "PUT",
    headers: { "content-type": "application/json", "X-Colab-Runtime-Proxy-Token": result.token },
    body: JSON.stringify({ type: "file", format: fileFormat, content: payload }),
    redirect: "manual",
  });
  if (!resp.ok) {
    throw rpcError(RPC_APP_ERROR, `Colab upload failed with HTTP ${resp.status}.`, { code: "colab_upload_failed" });
  }
  return { ok: true, path: `/${path}`, status_code: resp.status, bytes_written: new TextEncoder().encode(payload).length };
}

async function saveDropzoneArtifact(ctx, filename, bytes, expiresIn, contentType = "application/octet-stream") {
  const origin = String(ctx.publicOrigin || "").replace(/\/+$/, "");
  if (!origin) {
    throw rpcError(RPC_APP_ERROR, "Downloaded file is too large for an inline MCP response.", { code: "colab_download_too_large" });
  }
  const sha256 = await sha256HexBytes(bytes);
  const initForm = new FormData();
  initForm.set("filename", filename);
  initForm.set("content_type", contentType);
  initForm.set("size_bytes", String(bytes.length));
  initForm.set("project_id", ctx.projectId);
  initForm.set("expires_in", expiresIn || "7d");
  const initResp = await fetch(`${origin}/api/v1/agent/uploads/init`, { method: "POST", body: initForm });
  const initData = await initResp.json().catch(() => ({}));
  if (!initResp.ok || !initData.upload?.url) {
    throw rpcError(RPC_APP_ERROR, `Could not create artifact upload (${initResp.status}).`, { code: "artifact_init_failed" });
  }
  const putResp = await fetch(initData.upload.url, { method: "PUT", body: bytes, headers: { "content-type": contentType } });
  if (!putResp.ok) {
    throw rpcError(RPC_APP_ERROR, `Artifact upload failed (${putResp.status}).`, { code: "artifact_upload_failed" });
  }
  const completeForm = new FormData();
  completeForm.set("token", initData.token);
  completeForm.set("size_bytes", String(bytes.length));
  completeForm.set("sha256", sha256);
  const completeResp = await fetch(`${origin}/api/v1/agent/uploads/complete`, { method: "POST", body: completeForm });
  const completeData = await completeResp.json().catch(() => ({}));
  if (!completeResp.ok || !completeData.ok) {
    throw rpcError(RPC_APP_ERROR, `Artifact finalize failed (${completeResp.status}).`, { code: "artifact_complete_failed" });
  }
  return {
    ok: true,
    token: completeData.token,
    artifact_id: completeData.token,
    filename: completeData.filename || filename,
    size_bytes: completeData.size_bytes || bytes.length,
    sha256: completeData.sha256 || sha256,
    download_url: completeData.download_url,
    expires_at: completeData.expires_at || "",
    artifact: {
      artifact_id: completeData.token,
      token: completeData.token,
      download_url: completeData.download_url,
      filename: completeData.filename || filename,
      size_bytes: completeData.size_bytes || bytes.length,
      sha256: completeData.sha256 || sha256,
      expires_at: completeData.expires_at || "",
    },
  };
}

async function downloadFile(ctx, args, forceDropzone = false) {
  const path = remotePathOf(args);
  const { baseUrl, token } = await runtimeConnection(ctx, args);
  const encoding = String(args.encoding || "text").toLowerCase();
  const saveToDropzone = forceDropzone || Boolean(args.save_to_dropzone);
  const expiresIn = String(args.expires_in || "7d");
  const resp = await fetch(`${baseUrl}/files/${path}`, {
    headers: { "X-Colab-Runtime-Proxy-Token": token },
    redirect: "manual",
  });
  if (!resp.ok) {
    const bodyPreview = (await resp.text().catch(() => "")).slice(0, 300);
    throw rpcError(RPC_APP_ERROR, `Colab download failed with HTTP ${resp.status}.`, {
      code: "colab_download_failed",
      body_preview: bodyPreview,
    });
  }
  const buffer = new Uint8Array(await resp.arrayBuffer());
  if (saveToDropzone || buffer.length > MAX_INLINE_FILE_BYTES) {
    const filename = path.split("/").pop() || "colab-download.bin";
    const saved = await saveDropzoneArtifact(ctx, filename, buffer, expiresIn);
    saved.path = `/${path}`;
    saved.preview = new TextDecoder().decode(buffer.slice(0, 2048));
    saved.preview_truncated = buffer.length > 2048;
    return saved;
  }
  const sha256 = await sha256HexBytes(buffer);
  const content = encoding === "base64"
    ? bytesToBase64(buffer)
    : new TextDecoder().decode(buffer);
  return {
    ok: true,
    path: `/${path}`,
    encoding,
    status_code: 200,
    bytes: buffer.length,
    sha256,
    content,
  };
}

async function installPackages(ctx, args) {
  const packagesRaw = args.packages ?? args.package ?? [];
  const packages = typeof packagesRaw === "string"
    ? packagesRaw.split(/\s+/).filter(Boolean)
    : (Array.isArray(packagesRaw) ? packagesRaw.map(String) : []);
  if (!packages.length) throw rpcError(-32602, "Packages to install are required.", { code: "colab_packages_required" });
  const callArgs = pickTargetArgs(args);
  callArgs.code = [
    "import subprocess, sys",
    `packages = ${pyLit(packages)}`,
    'subprocess.check_call([sys.executable, "-m", "pip", "install", *packages])',
    "print('INSTALLED', ', '.join(packages))",
  ].join("\n");
  return await callUpstream(ctx, "execute_code", callArgs, { timeoutMs: FILE_TIMEOUT_MS });
}

async function executeScript(ctx, args) {
  let code = String(args.code || args.script || "");
  if (!code && args.url) {
    const resp = await fetch(String(args.url), { redirect: "follow" });
    if (!resp.ok) throw rpcError(RPC_APP_ERROR, `Could not download script (${resp.status}).`, { code: "colab_script_fetch_failed" });
    code = await resp.text();
  }
  if (!code && args.file_token) {
    const origin = String(ctx.publicOrigin || "").replace(/\/+$/, "");
    if (!origin) throw rpcError(RPC_APP_ERROR, "file_token requires a public AgentMesh origin.", { code: "colab_file_token_unavailable" });
    const resp = await fetch(`${origin}/api/v1/agent/download/${encodeURIComponent(String(args.file_token))}`);
    if (!resp.ok) throw rpcError(RPC_APP_ERROR, `Could not download AgentMesh file (${resp.status}).`, { code: "colab_file_fetch_failed" });
    code = await resp.text();
  }
  if (!code && args.path) {
    const normalized = normalizeColabPath(args.path);
    code = `import runpy\nrunpy.run_path(${pyLit(normalized)}, run_name='__main__')\n`;
  }
  if (!code) throw rpcError(-32602, "Provide code, script, file_token, url or path.", { code: "colab_script_required" });
  const callArgs = pickTargetArgs(args);
  callArgs.code = code;
  return await callUpstream(ctx, "execute_code", callArgs, { timeoutMs: FILE_TIMEOUT_MS });
}

async function uploadFileFromUrl(ctx, args) {
  const url = String(args.url || "").trim();
  if (!url) throw rpcError(-32602, "url is required.", { code: "colab_url_required" });
  const path = remotePathOf({ path: args.path || "" });
  const resp = await fetch(url, { redirect: "follow" });
  if (!resp.ok) throw rpcError(RPC_APP_ERROR, `Could not download URL (${resp.status}).`, { code: "colab_url_fetch_failed" });
  const bytes = new Uint8Array(await resp.arrayBuffer());
  if (bytes.length > MAX_INLINE_FILE_BYTES) {
    throw rpcError(RPC_APP_ERROR, "File is too large for inline runtime upload.", { code: "colab_upload_too_large", max_inline_bytes: MAX_INLINE_FILE_BYTES });
  }
  const status = await putRuntimeFile(ctx, args, path, bytes);
  return { ok: true, path: `/${path}`, url, bytes_written: bytes.length, status_code: status };
}

async function uploadFileFromAgentFile(ctx, args) {
  const fileToken = String(args.file_token || "").trim();
  if (!fileToken) throw rpcError(-32602, "file_token is required.", { code: "colab_file_token_required" });
  const origin = String(ctx.publicOrigin || "").replace(/\/+$/, "");
  if (!origin) throw rpcError(RPC_APP_ERROR, "file_token requires a public AgentMesh origin.", { code: "colab_file_token_unavailable" });
  const path = remotePathOf(args);
  const maxBytes = parseInt(String(args.max_bytes || MAX_INLINE_FILE_BYTES), 10) || MAX_INLINE_FILE_BYTES;
  const resp = await fetch(`${origin}/api/v1/agent/download/${encodeURIComponent(fileToken)}`, { redirect: "follow" });
  if (!resp.ok) throw rpcError(RPC_APP_ERROR, `Could not download AgentMesh file (${resp.status}).`, { code: "colab_file_fetch_failed" });
  const bytes = new Uint8Array(await resp.arrayBuffer());
  if (bytes.length > maxBytes) {
    throw rpcError(RPC_APP_ERROR, `File is larger than max_bytes (${maxBytes}).`, { code: "colab_file_too_large", bytes: bytes.length });
  }
  const status = await putRuntimeFile(ctx, args, path, bytes);
  return { ok: true, path: `/${path}`, file_token: fileToken, bytes_written: bytes.length, status_code: status };
}

const FS_HEADER = [
  "import base64, hashlib, json, os, re, shutil, zipfile",
  "def _p(p):",
  "    p = str(p or '')",
  "    if p.startswith('~/'):",
  "        p = p[2:]",
  "    if p == 'content':",
  "        p = ''",
  "    elif p.startswith('content/'):",
  "        p = p[len('content/'):]",
  "    base = '/content'",
  "    full = os.path.normpath(os.path.join(base, p.lstrip('/')))",
  "    if full != base and not full.startswith(base + '/'):",
  "        raise ValueError('path escapes /content')",
  "    return full",
].join("\n");

function extractJsonObject(text, start) {
  const begin = text.indexOf("{", start);
  if (begin === -1) return null;
  const found = jsonScanner()(text, begin);
  if (!found || !found.value || typeof found.value !== "object") return null;
  return found.value;
}

function parseResultMarker(stdout) {
  const marker = "AGENTMESH_RESULT=";
  let index = stdout.lastIndexOf(marker);
  while (index !== -1) {
    const parsed = extractJsonObject(stdout, index + marker.length);
    if (parsed) return parsed;
    index = stdout.lastIndexOf(marker, index - 1);
    if (index < 0) break;
  }
  return null;
}

function stdoutOf(result) {
  const payload = toolPayload(result);
  if (typeof payload.stdout === "string" && payload.stdout) return payload.stdout;
  const raw = payload.raw;
  if (typeof raw === "string" && raw.trim()) {
    const parts = [];
    const scan = jsonScanner();
    let index = 0;
    while (index < raw.length) {
      while (index < raw.length && raw[index] !== "{" && raw[index] !== "[") index += 1;
      if (index >= raw.length) break;
      const found = scan(raw, index);
      if (!found) { index += 1; continue; }
      const obj = found.value;
      if (obj && typeof obj === "object") {
        const inner = toolPayload(obj);
        if (inner && typeof inner === "object" && typeof inner.stdout === "string" && inner.stdout) {
          parts.push(inner.stdout);
          index = found.end;
          continue;
        }
        const message = obj.params && typeof obj.params === "object" ? obj.params.message : null;
        if (typeof message === "string" && message) parts.push(message);
      }
      index = found.end;
    }
    return parts.join("");
  }
  if (typeof payload.text === "string") return payload.text;
  return "";
}

async function execSnippet(ctx, args, body, timeoutMs = FILE_TIMEOUT_MS) {
  const code = `${FS_HEADER}\n${body}\nprint('AGENTMESH_RESULT=' + json.dumps(_out))\n`;
  const callArgs = pickTargetArgs(args);
  callArgs.code = code;
  const result = await callUpstream(ctx, "execute_code", callArgs, { timeoutMs, retries: 1 });
  const stdout = stdoutOf(result);
  const parsed = parseResultMarker(stdout);
  if (!parsed) {
    throw rpcError(RPC_APP_ERROR, "Colab execution did not return a result marker.", {
      code: "colab_exec_marker_missing",
      stdout_preview: stdout.slice(0, 500),
    });
  }
  if (parsed.error) throw rpcError(RPC_APP_ERROR, String(parsed.error).slice(0, 500), { code: "colab_tool_error" });
  return parsed;
}

async function runFile(ctx, args) {
  const rawPath = String(args.path || "").trim();
  if (!rawPath) throw rpcError(-32602, "path is required.", { code: "colab_run_file_path_required" });
  const normalized = normalizeColabPath(rawPath);
  const argvArgs = Array.isArray(args.args) ? args.args.slice(0, 100).map(String) : [];
  const argv = ["agentmesh", ...argvArgs];
  const code = [
    "import sys",
    `sys.argv = ${pyLit(argv)}`,
    `exec(compile(open(${pyLit(normalized)}).read(), ${pyLit(normalized)}, 'exec'), {'__name__': '__main__', '__file__': ${pyLit(normalized)}})`,
  ].join("\n");
  const callArgs = pickTargetArgs(args);
  callArgs.code = code;
  const result = await callUpstream(ctx, "execute_code", callArgs, { timeoutMs: FILE_TIMEOUT_MS, retries: 1 });
  return { ok: true, path: normalized, execution: toolPayload(result) };
}

async function runParallel(ctx, args) {
  const tasks = Array.isArray(args.tasks) ? args.tasks : [];
  if (!tasks.length) throw rpcError(-32602, "tasks must be a non-empty list.", { code: "colab_tasks_required" });
  const maxConcurrency = Math.max(1, Math.min(parseInt(String(args.max_concurrency || 4), 10) || 4, 16));
  const results = new Array(tasks.length);
  let cursor = 0;
  async function worker() {
    while (cursor < tasks.length) {
      const idx = cursor;
      cursor += 1;
      const task = tasks[idx] && typeof tasks[idx] === "object" ? tasks[idx] : {};
      try {
        const taskArgs = { ...task };
        if (args.runtime && !taskArgs.runtime && !taskArgs.session) taskArgs.runtime = args.runtime;
        const timeoutSeconds = taskArgs.timeout ?? args.timeout;
        let code = String(taskArgs.code || taskArgs.script || "");
        if (!code && taskArgs.file_token) {
          const origin = String(ctx.publicOrigin || "").replace(/\/+$/, "");
          const resp = await fetch(`${origin}/api/v1/agent/download/${encodeURIComponent(String(taskArgs.file_token))}`);
          if (resp.ok) code = await resp.text();
        }
        if (!code) throw rpcError(-32602, "Task code is required.", { code: "colab_task_code_required" });
        const callArgs = pickTargetArgs(taskArgs);
        callArgs.code = code;
        if (typeof timeoutSeconds === "number" && timeoutSeconds > 0) callArgs.timeout_seconds = timeoutSeconds;
        const result = await callUpstream(ctx, "execute_code", callArgs, { timeoutMs: FILE_TIMEOUT_MS, retries: 1 });
        results[idx] = { name: String(taskArgs.name || `task-${idx + 1}`), ok: true, result: toolPayload(result) };
      } catch (err) {
        const e = asError(err);
        results[idx] = { name: String(task.name || `task-${idx + 1}`), ok: false, error: e.message, code: e.rpcData?.code || null };
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(maxConcurrency, tasks.length) }, () => worker()));
  return { ok: results.every((item) => item.ok), count: results.length, results };
}

async function dropzoneFromColab(ctx, args, mode) {
  const origin = String(ctx.publicOrigin || "").replace(/\/+$/, "");
  if (!origin) throw rpcError(RPC_APP_ERROR, "Dropzone upload requires a public AgentMesh origin.", { code: "colab_dropzone_unavailable" });
  const expiresIn = String(args.expires_in || "7d");
  let filename;
  let path = "";
  let url = "";
  if (mode === "upload") {
    path = remotePathOf(args);
    filename = String(args.filename || path.split("/").pop() || "artifact.bin");
  } else {
    url = String(args.url || "").trim();
    if (!url) throw rpcError(-32602, "url is required.", { code: "colab_url_required" });
    if (args.path) path = remotePathOf({ path: args.path });
    let base = "";
    try { base = new URL(url).pathname.split("/").filter(Boolean).pop() || ""; } catch (_) {}
    filename = String(args.filename || base || "download.bin");
  }
  const initForm = new FormData();
  initForm.set("filename", filename);
  initForm.set("content_type", "application/octet-stream");
  initForm.set("size_bytes", "0");
  initForm.set("project_id", ctx.projectId);
  initForm.set("expires_in", expiresIn);
  const initResp = await fetch(`${origin}/api/v1/agent/uploads/init`, { method: "POST", body: initForm });
  const initData = await initResp.json().catch(() => ({}));
  if (!initResp.ok || !initData.upload?.url) {
    throw rpcError(RPC_APP_ERROR, `Could not create artifact upload (${initResp.status}).`, { code: "artifact_init_failed" });
  }
  const uploadUrl = initData.upload.url;
  const codeParts = [
    "import base64, hashlib, json, os, urllib.request",
    `_upload_url = ${pyLit(uploadUrl)}`,
  ];
  if (mode === "upload") {
    codeParts.push(`_path = ${pyLit("/" + path)}`);
    codeParts.push("with open(_path, 'rb') as _f:");
    codeParts.push("    _data = _f.read()");
  } else {
    codeParts.push(`_url = ${pyLit(url)}`);
    codeParts.push("with urllib.request.urlopen(_url, timeout=120) as _r:");
    codeParts.push("    _data = _r.read()");
    if (path) {
      codeParts.push(`_dest = ${pyLit("/" + path)}`);
      codeParts.push("os.makedirs(os.path.dirname(_dest) or '/content', exist_ok=True)");
      codeParts.push("with open(_dest, 'wb') as _f:");
      codeParts.push("    _f.write(_data)");
    }
  }
  codeParts.push("_req = urllib.request.Request(_upload_url, data=_data, method='PUT')");
  codeParts.push("with urllib.request.urlopen(_req, timeout=300) as _resp:");
  codeParts.push("    _status = _resp.status");
  codeParts.push("_out = {'size': len(_data), 'sha256': hashlib.sha256(_data).hexdigest(), 'status_code': _status}");
  const code = [
    ...codeParts.slice(0, 2),
    "try:",
    ...codeParts.slice(2).map((line) => "    " + line),
    "except Exception as _e:",
    "    _out = {'error': str(_e)}",
    "print('AGENTMESH_RESULT=' + json.dumps(_out))",
  ].join("\n");
  const callArgs = pickTargetArgs(args);
  callArgs.code = code;
  const result = await callUpstream(ctx, "execute_code", callArgs, { timeoutMs: 300000 });
  const stdout = stdoutOf(result);
  const parsed = parseResultMarker(stdout);
  if (!parsed) {
    throw rpcError(RPC_APP_ERROR, "Colab did not return an upload result marker.", { code: "colab_exec_marker_missing", stdout_preview: stdout.slice(0, 500) });
  }
  if (parsed.error) throw rpcError(RPC_APP_ERROR, String(parsed.error).slice(0, 500), { code: "colab_tool_error" });
  const completeForm = new FormData();
  completeForm.set("token", initData.token);
  completeForm.set("size_bytes", String(parsed.size || 0));
  completeForm.set("sha256", String(parsed.sha256 || "").slice(0, 64));
  const completeResp = await fetch(`${origin}/api/v1/agent/uploads/complete`, { method: "POST", body: completeForm });
  const completeData = await completeResp.json().catch(() => ({}));
  if (!completeResp.ok || !completeData.ok) {
    throw rpcError(RPC_APP_ERROR, `Artifact finalize failed (${completeResp.status}).`, { code: "artifact_complete_failed" });
  }
  return {
    ok: true,
    token: completeData.token,
    artifact_id: completeData.token,
    filename: completeData.filename || filename,
    size_bytes: completeData.size_bytes || parsed.size || 0,
    sha256: completeData.sha256 || parsed.sha256 || "",
    download_url: completeData.download_url,
    expires_at: completeData.expires_at || "",
    path: path ? `/${path}` : undefined,
    provider: "colab-direct",
  };
}

async function dispatchColabTool(ctx, toolName, canonical, rawArgs, options = {}) {
  const args = { ...(rawArgs || {}) };
  if (toolName === "colab_download_file_to_dropzone") args.save_to_dropzone = true;
  if (canonical === "__install_packages__") return mcpContent(await installPackages(ctx, args));
  if (canonical === "__execute_script__") return await executeScript(ctx, args);
  if (canonical === "__upload_file__") return mcpContent(await uploadFile(ctx, args));
  if (canonical === "__upload_file_from_agent_file__") return mcpContent(await uploadFileFromAgentFile(ctx, args));
  if (canonical === "__upload_file_from_url__") return mcpContent(await uploadFileFromUrl(ctx, args));
  if (canonical === "__download_file__") {
    const result = await downloadFile(ctx, args, toolName === "colab_download_file_to_dropzone");
    return mcpContent(result);
  }
  if (canonical === "__run_parallel__") return mcpContent(await runParallel(ctx, args));
  if (canonical === "__run_file__") return mcpContent(await runFile(ctx, args));
  if (canonical === "__list_files__") {
    const path = String(args.path || "content");
    const body = [
      `_path = _p(${pyLit(path)})`,
      "if os.path.isfile(_path):",
      "    _out = {'path': _path, 'entries': [{'name': os.path.basename(_path), 'size': os.path.getsize(_path), 'type': 'file'}], 'total': 1, 'truncated': False}",
      "elif os.path.isdir(_path):",
      "    _ents = []",
      "    for _e in sorted(os.scandir(_path), key=lambda e: e.name):",
      "        _ents.append({'name': _e.name, 'size': (_e.stat().st_size if not _e.is_dir() else None), 'type': 'dir' if _e.is_dir() else 'file'})",
      "    _out = {'path': _path, 'entries': _ents[:200], 'total': len(_ents), 'truncated': len(_ents) > 200}",
      "else:",
      "    _out = {'path': _path, 'entries': [], 'total': 0, 'truncated': False, 'exists': False}",
    ].join("\n");
    return mcpContent(await execSnippet(ctx, args, body));
  }
  if (canonical === "__file_info__") {
    const path = String(args.path || "");
    if (!path.trim()) throw rpcError(-32602, "path is required.", { code: "colab_file_path_required" });
    const body = [
      `_path = _p(${pyLit(path)})`,
      "if not os.path.exists(_path):",
      "    _out = {'path': _path, 'exists': False}",
      "elif os.path.isdir(_path):",
      "    _out = {'path': _path, 'exists': True, 'is_dir': True, 'size': None}",
      "else:",
      "    _h = hashlib.sha256(); _size = 0",
      "    with open(_path, 'rb') as _f:",
      "        for _chunk in iter(lambda: _f.read(1024 * 1024), b''):",
      "            _h.update(_chunk); _size += len(_chunk)",
      "    _out = {'path': _path, 'exists': True, 'is_dir': False, 'size': _size, 'sha256': _h.hexdigest()}",
    ].join("\n");
    return mcpContent(await execSnippet(ctx, args, body));
  }
  if (canonical === "__read_range__") {
    const path = String(args.path || "");
    if (!path.trim()) throw rpcError(-32602, "path is required.", { code: "colab_file_path_required" });
    const offset = parseInt(String(args.offset ?? 0), 10);
    const maxBytes = parseInt(String(args.max_bytes ?? 262144), 10);
    const encoding = String(args.encoding || "text").toLowerCase();
    if (!Number.isFinite(offset) || offset < 0) throw rpcError(-32602, "offset must be >= 0.", { code: "colab_range_invalid" });
    if (!Number.isFinite(maxBytes) || maxBytes < 1 || maxBytes > MAX_RANGE_BYTES) {
      throw rpcError(-32602, `max_bytes must be between 1 and ${MAX_RANGE_BYTES}.`, { code: "colab_range_too_large" });
    }
    if (encoding !== "text" && encoding !== "base64") throw rpcError(-32602, "encoding must be 'text' or 'base64'.", { code: "colab_range_encoding" });
    const body = [
      `_path = _p(${pyLit(path)})`,
      `_offset = ${offset}`,
      `_max = ${maxBytes}`,
      `_enc = ${pyLit(encoding)}`,
      "_size = os.path.getsize(_path)",
      "with open(_path, 'rb') as _f:",
      "    _f.seek(_offset)",
      "    _data = _f.read(_max)",
      "_content = _data.decode('utf-8', 'replace') if _enc == 'text' else base64.b64encode(_data).decode('ascii')",
      "_out = {'path': _path, 'size': _size, 'offset': _offset, 'next_offset': _offset + len(_data), 'truncated': _offset + len(_data) < _size, 'encoding': _enc, 'content': _content, 'range_sha256': hashlib.sha256(_data).hexdigest()}",
    ].join("\n");
    return mcpContent(await execSnippet(ctx, args, body));
  }
  if (canonical === "__write_chunk__") {
    const path = String(args.path || "");
    if (!path.trim()) throw rpcError(-32602, "path is required.", { code: "colab_file_path_required" });
    const mode = String(args.mode || "append").toLowerCase();
    if (!["append", "overwrite", "offset"].includes(mode)) {
      throw rpcError(-32602, "mode must be 'append', 'overwrite' or 'offset'.", { code: "colab_chunk_mode_invalid" });
    }
    const hasText = args.content !== undefined && args.content !== null;
    const hasB64 = args.content_base64 !== undefined && args.content_base64 !== null;
    if (!hasText && !hasB64) throw rpcError(-32602, "Provide 'content' or 'content_base64'.", { code: "colab_chunk_required" });
    if (hasText && hasB64) throw rpcError(-32602, "Provide only one of 'content' and 'content_base64'.", { code: "colab_chunk_ambiguous" });
    let payloadExpr;
    if (hasB64) {
      const approx = Math.floor(String(args.content_base64).length * 3 / 4);
      if (approx > MAX_CHUNK_BYTES) throw rpcError(RPC_APP_ERROR, "Chunk too large for one MCP call.", { code: "colab_chunk_too_large" });
      payloadExpr = `base64.b64decode(${pyLit(String(args.content_base64))})`;
    } else {
      if (new TextEncoder().encode(String(args.content)).length > MAX_CHUNK_BYTES) {
        throw rpcError(RPC_APP_ERROR, "Chunk too large for one MCP call.", { code: "colab_chunk_too_large" });
      }
      payloadExpr = `${pyLit(String(args.content))}.encode()`;
    }
    const offset = parseInt(String(args.offset ?? 0), 10);
    if (!Number.isFinite(offset) || offset < 0) throw rpcError(-32602, "offset must be >= 0.", { code: "colab_chunk_invalid" });
    const body = [
      `_path = _p(${pyLit(path)})`,
      `_data = ${payloadExpr}`,
      `_mode = ${pyLit(mode)}`,
      `_offset = ${offset}`,
      "os.makedirs(os.path.dirname(_path) or '/content', exist_ok=True)",
      "if _mode == 'append':",
      "    with open(_path, 'ab') as _f: _f.write(_data)",
      "elif _mode == 'overwrite':",
      "    with open(_path, 'wb') as _f: _f.write(_data)",
      "else:",
      "    if not os.path.exists(_path): open(_path, 'wb').close()",
      "    with open(_path, 'r+b') as _f:",
      "        _f.seek(_offset); _f.write(_data)",
      "_out = {'path': _path, 'size': os.path.getsize(_path), 'written': len(_data), 'mode': _mode, 'chunk_sha256': hashlib.sha256(_data).hexdigest()}",
    ].join("\n");
    return mcpContent(await execSnippet(ctx, args, body));
  }
  if (canonical === "__manage_file__") {
    const action = String(args.action || "").toLowerCase();
    if (!["copy", "move", "delete", "mkdir"].includes(action)) {
      throw rpcError(-32602, "action must be 'copy', 'move', 'delete' or 'mkdir'.", { code: "colab_manage_action_invalid" });
    }
    const source = String(args.source || args.path || "");
    if (!source.trim()) throw rpcError(-32602, "source is required.", { code: "colab_manage_source_required" });
    const dest = String(args.dest || args.destination || "");
    if ((action === "copy" || action === "move") && !dest.trim()) {
      throw rpcError(-32602, "dest is required for copy/move.", { code: "colab_manage_dest_required" });
    }
    const body = [
      `_action = ${pyLit(action)}`,
      `_src = _p(${pyLit(source)})`,
      `_dst = _p(${pyLit(dest)}) if ${pyLit(dest)} else None`,
      "if _action == 'mkdir':",
      "    os.makedirs(_src, exist_ok=True)",
      "    _out = {'action': _action, 'path': _src, 'exists': os.path.exists(_src)}",
      "elif _action == 'delete':",
      "    if os.path.isdir(_src):",
      "        shutil.rmtree(_src)",
      "    elif os.path.exists(_src):",
      "        os.remove(_src)",
      "    _out = {'action': _action, 'path': _src, 'exists_after': os.path.exists(_src)}",
      "elif _action == 'copy':",
      "    os.makedirs(os.path.dirname(_dst) or '/content', exist_ok=True)",
      "    if os.path.isdir(_src): shutil.copytree(_src, _dst, dirs_exist_ok=True)",
      "    else: shutil.copy2(_src, _dst)",
      "    _out = {'action': _action, 'source': _src, 'dest': _dst, 'size': (os.path.getsize(_dst) if os.path.isfile(_dst) else None)}",
      "else:",
      "    os.makedirs(os.path.dirname(_dst) or '/content', exist_ok=True)",
      "    shutil.move(_src, _dst)",
      "    _out = {'action': _action, 'source': _src, 'dest': _dst, 'exists_after': os.path.exists(_dst)}",
    ].join("\n");
    return mcpContent(await execSnippet(ctx, args, body));
  }
  if (canonical === "__grep_files__") {
    const pattern = String(args.pattern || "");
    if (!pattern) throw rpcError(-32602, "pattern is required.", { code: "colab_grep_pattern_required" });
    let rawPaths = Array.isArray(args.paths) && args.paths.length ? args.paths : [args.path || "content"];
    const paths = rawPaths.map(String).filter((p) => p.trim()).slice(0, 20);
    const caseSensitive = args.case_sensitive !== undefined ? Boolean(args.case_sensitive) : true;
    const maxMatches = Math.max(1, Math.min(parseInt(String(args.max_matches || 50), 10) || 50, 100));
    const body = [
      `_pattern = ${pyLit(pattern)}`,
      `_case = ${pyLit(caseSensitive)}`,
      `_max = ${maxMatches}`,
      `_raw_paths = ${pyLit(paths)}`,
      "try:",
      "    _rx = re.compile(_pattern, 0 if _case else re.IGNORECASE)",
      "except re.error as _e:",
      "    _out = {'error': f'invalid regex: {_e}'}",
      "else:",
      "    _matches = []; _scanned = 0; _skipped = 0",
      "    for _raw in _raw_paths:",
      "        _root = _p(_raw)",
      "        if os.path.isfile(_root):",
      "            _files = [_root]",
      "        elif os.path.isdir(_root):",
      "            _files = []",
      "            for _dp, _dn, _fn in os.walk(_root):",
      "                _dn.sort()",
      "                for _fn1 in sorted(_fn):",
      "                    _files.append(os.path.join(_dp, _fn1))",
      "        else:",
      "            continue",
      "        for _fp in _files:",
      "            if len(_matches) >= _max: break",
      "            try:",
      "                if os.path.getsize(_fp) > 2 * 1024 * 1024:",
      "                    _skipped += 1; continue",
      "                _scanned += 1",
      "                with open(_fp, 'r', encoding='utf-8', errors='ignore') as _fh:",
      "                    for _ln, _line in enumerate(_fh, 1):",
      "                        if _rx.search(_line):",
      "                            _matches.append({'file': _fp, 'line': _ln, 'text': _line.strip()[:300]})",
      "                            if len(_matches) >= _max: break",
      "            except OSError:",
      "                _skipped += 1",
      "    _out = {'matches': _matches, 'truncated': len(_matches) >= _max, 'files_scanned': _scanned, 'skipped': _skipped}",
    ].join("\n");
    return mcpContent(await execSnippet(ctx, args, body));
  }
  if (canonical === "__zip_files__") {
    const sources = Array.isArray(args.sources) ? args.sources.map(String) : [];
    if (!sources.length) throw rpcError(-32602, "sources must be a non-empty list.", { code: "colab_zip_sources_required" });
    const dest = String(args.dest || "content/archive.zip");
    const body = [
      `_sources = ${pyLit(sources)}`,
      `_dest = _p(${pyLit(dest)})`,
      "os.makedirs(os.path.dirname(_dest) or '/content', exist_ok=True)",
      "_used = set(); _entries = []",
      "with zipfile.ZipFile(_dest, 'w', zipfile.ZIP_DEFLATED) as _z:",
      "    for _raw in _sources:",
      "        _src = _p(_raw)",
      "        if os.path.isfile(_src):",
      "            _arc = os.path.relpath(_src, '/content')",
      "            _n = 2",
      "            while _arc in _used:",
      "                _arc = f\"{os.path.relpath(_src, '/content')} ({_n})\"; _n += 1",
      "            _used.add(_arc); _z.write(_src, _arc); _entries.append(_arc)",
      "        elif os.path.isdir(_src):",
      "            for _dp, _dn, _fn in os.walk(_src):",
      "                _dn.sort()",
      "                for _fn1 in sorted(_fn):",
      "                    _full = os.path.join(_dp, _fn1)",
      "                    _arc = os.path.relpath(_full, '/content')",
      "                    _used.add(_arc); _z.write(_full, _arc); _entries.append(_arc)",
      "_h = hashlib.sha256()",
      "with open(_dest, 'rb') as _f:",
      "    for _c in iter(lambda: _f.read(1024 * 1024), b''): _h.update(_c)",
      "_out = {'dest': _dest, 'size': os.path.getsize(_dest), 'sha256': _h.hexdigest(), 'entries': _entries[:200], 'total': len(_entries)}",
    ].join("\n");
    return mcpContent(await execSnippet(ctx, args, body));
  }
  if (canonical === "__unzip_file__") {
    const archive = String(args.archive || args.path || "");
    if (!archive.trim()) throw rpcError(-32602, "archive is required.", { code: "colab_unzip_archive_required" });
    const destDir = String(args.dest_dir || args.dest || "content/extracted");
    const body = [
      `_arc = _p(${pyLit(archive)})`,
      `_dest = _p(${pyLit(destDir)})`,
      "os.makedirs(_dest, exist_ok=True)",
      "with zipfile.ZipFile(_arc) as _z:",
      "    _names = _z.namelist()",
      "    _z.extractall(_dest)",
      "_out = {'dest_dir': _dest, 'entries': _names[:200], 'total': len(_names), 'truncated': len(_names) > 200}",
    ].join("\n");
    return mcpContent(await execSnippet(ctx, args, body));
  }
  if (canonical === "__system_info__") {
    const body = [
      "import importlib.metadata, platform, shutil, sys",
      "try:",
      "    _usage = shutil.disk_usage('/content')",
      "    _disk = {'total': _usage.total, 'used': _usage.used, 'free': _usage.free}",
      "except Exception:",
      "    _disk = {}",
      "_mem = {}",
      "try:",
      "    with open('/proc/meminfo') as _f:",
      "        for _line in _f:",
      "            _k, _, _v = _line.partition(':')",
      "            if _k in {'MemTotal', 'MemAvailable'}:",
      "                _mem[_k] = int(_v.split()[0])",
      "except Exception:",
      "    pass",
      "try:",
      "    _pkgs = sorted((d.metadata.get('Name') or '') for d in importlib.metadata.distributions())",
      "    _pkgs = [p for p in _pkgs if p]",
      "except Exception:",
      "    _pkgs = []",
      "_out = {'python': platform.python_version(), 'executable': sys.executable, 'cpu_count': os.cpu_count(), 'disk': _disk, 'memory_kb': _mem, 'packages': _pkgs[:500], 'package_count': len(_pkgs)}",
    ].join("\n");
    return mcpContent(await execSnippet(ctx, args, body));
  }
  if (canonical === "__upload_to_dropzone__") {
    return mcpContent(await dropzoneFromColab(ctx, args, "upload"));
  }
  if (canonical === "__fetch_url_to_dropzone__") {
    return mcpContent(await dropzoneFromColab(ctx, args, "fetch"));
  }
  // Canonical Colab MCP tools (create_runtime, list_runtimes, execute_code, ...).
  // execute_code can run for a long time, so it gets a longer default timeout.
  const retries = canonical === "execute_code" ? 2 : 0;
  const timeoutMs = canonical === "execute_code" ? LONG_TIMEOUT_MS : DEFAULT_TIMEOUT_MS;
  return await callUpstream(ctx, canonical, args, { retries, timeoutMs, onProgress: options.onProgress || null });
}

function stripAsyncArg(args) {
  const out = { ...(args || {}) };
  delete out.async;
  return out;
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

async function findColabJob(env, projectId, jobId) {
  const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "colab_jobs", {
    select: "*",
    filters: { id: `eq.${jobId}`, project_id: `eq.${projectId}` },
    limit: 1,
  }).catch(() => []);
  return Array.isArray(rows) && rows[0] ? rows[0] : null;
}

/** Plain HTTP polling endpoint: GET /internal/colab/jobs/{id}?project_id=... */
export async function handleColabJobStatusHttp(request, env, jobId) {
  const url = new URL(request.url);
  const projectId = String(url.searchParams.get("project_id") || "default").trim() || "default";
  try {
    const job = await findColabJob(env, projectId, jobId);
    if (!job) {
      return jsonResponse({ ok: false, error: { code: "job_not_found", message: `Job not found: ${jobId}` } }, 404);
    }
    return jsonResponse({ ok: true, ...jobPublicView(job) });
  } catch (err) {
    const e = asError(err);
    return jsonResponse({ ok: false, error: { code: e.rpcData?.code || "job_error", message: e.message } }, 500);
  }
}

async function handleJobControl(env, projectId, toolName, args) {
  if (toolName === "colab_job_list") {
    const limit = Math.max(1, Math.min(parseInt(String(args.limit || 20), 10) || 20, 50));
    const filters = { project_id: `eq.${projectId}` };
    if (args.status) filters.status = `eq.${String(args.status).trim()}`;
    const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "colab_jobs", {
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
  const job = await findColabJob(env, projectId, jobId);
  if (!job) throw rpcError(-32000, `Job not found: ${jobId}`);

  if (toolName === "colab_job_status") {
    return mcpContent(jobPublicView(job));
  }

  // colab_job_cancel: pending jobs stop immediately. A running job is marked
  // cancelled; its result is discarded, but code already executing inside
  // Colab may keep running in the runtime until it finishes.
  if (job.status === "pending" || job.status === "running") {
    const now = new Date().toISOString();
    const running = job.status === "running";
    const updated = await sbUpdateWhere(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "colab_jobs", {
      id: `eq.${jobId}`,
      status: `in.(${job.status})`,
    }, {
      status: "cancelled",
      error: running
        ? "Cancel requested. Code already running inside Colab may keep running in the runtime."
        : "Cancelled by client.",
      error_code: running ? "job_cancel_requested" : "job_cancelled",
      finished_at: now,
      updated_at: now,
    });
    const changed = Array.isArray(updated) && updated.length > 0;
    if (!changed) {
      // The job changed state between read and update (for example it finished).
      const fresh = await findColabJob(env, projectId, jobId);
      if (fresh && fresh.status === "cancelled") return mcpContent({ ok: true, job_id: jobId, status: "cancelled" });
      throw rpcError(-32000, `Job can no longer be cancelled (job is ${fresh?.status || "unknown"}).`);
    }
    return mcpContent({
      ok: true,
      job_id: jobId,
      status: "cancelled",
      note: running ? "The running Colab execution may continue in the runtime." : undefined,
    });
  }
  if (job.status === "cancelled") return mcpContent({ ok: true, job_id: jobId, status: "cancelled" });
  throw rpcError(-32000, `Only pending or running jobs can be cancelled (job is ${job.status}).`);
}

async function claimColabJob(env, excludeSessions = []) {
  const supabaseUrl = String(env.SUPABASE_URL || "").replace(/\/+$/, "");
  if (!supabaseUrl) return null;
  const headers = {
    apikey: env.SUPABASE_SERVICE_ROLE_KEY,
    Authorization: `Bearer ${env.SUPABASE_SERVICE_ROLE_KEY}`,
    "content-type": "application/json",
    accept: "application/json",
  };
  try {
    const resp = await fetch(`${supabaseUrl}/rest/v1/rpc/agentmesh_claim_colab_job`, {
      method: "POST",
      headers,
      body: JSON.stringify({ p_status: "pending", p_exclude_sessions: excludeSessions }),
    });
    if (resp.ok) {
      const data = await resp.json();
      const row = Array.isArray(data) ? data[0] : data;
      if (row && typeof row === "object" && row.id) return row;
      if (Array.isArray(data)) return null;
    }
  } catch (_) {}
  // Fallback claim with an atomic conditional PATCH when the RPC is missing.
  const pending = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "colab_jobs", {
    select: "*",
    filters: { status: "eq.pending" },
    order: "created_at.asc",
    limit: 10,
  }).catch(() => []);
  for (const row of (Array.isArray(pending) ? pending : [])) {
    const session = typeof row.arguments?.session === "string" ? row.arguments.session : "";
    if (session && excludeSessions.includes(session)) continue;
    const now = new Date().toISOString();
    try {
      const updated = await sbUpdateWhere(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "colab_jobs", {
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

async function processColabJob(env, job) {
  const nowIso = () => new Date().toISOString();
  const updateRunning = async (patch) => {
    try {
      await sbUpdateWhere(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "colab_jobs", {
        id: `eq.${job.id}`,
        status: "eq.running",
      }, patch);
    } catch (_) {}
  };
  const canonical = TOOL_ALIASES[job.tool_name];
  const args = job.arguments && typeof job.arguments === "object" ? stripAsyncArg(job.arguments) : {};
  try {
    await updateRunning({
      progress: 10,
      progress_message: "Running on Colab",
      updated_at: nowIso(),
    });
    if (!canonical) throw rpcError(-32601, `Unknown Colab tool: ${job.tool_name}`);
    const accessToken = await resolveAccessToken(env, job.project_id || "default");
    const ctx = {
      accessToken,
      projectId: job.project_id || "default",
      publicOrigin: String(env.PUBLIC_BASE_URL || "https://agentmesh-aoq.pages.dev").replace(/\/+$/, ""),
    };
    // Resumable execution: pin one executionId for session-target executions
    // and store it with the job so a repeated call reattaches safely.
    if (RESUMABLE_TOOLS.has(canonical)) {
      let changed = false;
      if (!args.session && args.runtime) {
        // A runtime-target call gets a new session anyway. Create that
        // session once so retries can reattach to the same kernel.
        try {
          const created = await dispatchColabTool(ctx, "colab_create_session", "create_session", { parent: args.runtime }, {});
          const sessionName = created && typeof created === "object"
            ? (created.name || created.session?.name || created.structuredContent?.name || null)
            : null;
          if (typeof sessionName === "string" && sessionName.includes("/sessions/")) {
            args.session = sessionName;
            delete args.runtime;
            changed = true;
          }
        } catch (_) {}
      }
      if (args.session && !args.executionId) {
        args.executionId = crypto.randomUUID();
        changed = true;
      }
      if (changed) await updateRunning({ arguments: args, updated_at: nowIso() });
    }
    let lastProgress = "";
    const onProgress = async (message) => {
      const textMsg = String(message || "").trim().slice(0, 300);
      if (!textMsg || textMsg === lastProgress) return;
      lastProgress = textMsg;
      await updateRunning({
        progress: 50,
        progress_message: textMsg,
        updated_at: nowIso(),
      });
    };
    const stillRunning = async () => {
      try {
        const rows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "colab_jobs", {
          select: "status",
          filters: { id: `eq.${job.id}` },
          limit: 1,
        });
        const row = Array.isArray(rows) ? rows[0] : null;
        return Boolean(row && row.status === "running");
      } catch (_) {
        return true;
      }
    };
    const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
    const loopStarted = Date.now();
    // A long execution can lose its HTTP response (upstream 524/timeout)
    // while the code keeps running in the Colab session. Repeating the
    // identical call (same session + executionId) reattaches to it.
    for (let callIndex = 1; ; callIndex += 1) {
      try {
        const result = await dispatchColabTool(ctx, job.tool_name, canonical, args, { onProgress });
        // Conditional on status=running so a client cancellation is never
        // overwritten when the Colab call returns later.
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
        return;
      } catch (err) {
        const e = asError(err);
        const upstreamStatus = Number(e.rpcData?.upstream_status || 0);
        const canReattach = RESUMABLE_TOOLS.has(canonical)
          && Boolean(args.session)
          && Boolean(args.executionId);
        const attemptNumber = Number(job.attempts || 0) + callIndex - 1;
        const retryable = canReattach
          && attemptNumber < MAX_JOB_ATTEMPTS
          && (
            ["upstream_timeout", "upstream_unreachable", "upstream_read_failed"].includes(e.rpcData?.code)
            || [408, 429, 500, 502, 503, 504, 524].includes(upstreamStatus)
            || /DEADLINE_EXCEEDED|UNAVAILABLE|deadline exceeded/i.test(String(e.message || ""))
          );
        if (!retryable) {
          await updateRunning({
            status: "failed",
            error: e.message,
            error_code: e.rpcData?.code || null,
            finished_at: nowIso(),
            updated_at: nowIso(),
          });
          return;
        }
        // Stop if the client cancelled the job while the call was in flight.
        if (!(await stillRunning())) return;
        if (Date.now() - loopStarted < 720000) {
          // Retry in this invocation: saves the cron wait between reattaches.
          await updateRunning({
            attempts: attemptNumber + 1,
            progress: 10,
            progress_message: "Reattaching to running execution",
            updated_at: nowIso(),
          });
          await sleep(3000);
          continue;
        }
        // Leave the rest for the next cron run, keeping the same session +
        // executionId so it reattaches instead of running the code twice.
        await updateRunning({
          status: "pending",
          claimed_at: null,
          progress: 10,
          progress_message: "Reattaching to running execution",
          error: null,
          error_code: null,
          updated_at: nowIso(),
        });
        return;
      }
    }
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

/** Cron entry point: fail stale jobs, then run up to maxJobs pending jobs. */
export async function runPendingColabJobs(env, maxJobs = 4) {
  if (!env?.SUPABASE_URL || !env?.SUPABASE_SERVICE_ROLE_KEY) return { processed: 0 };
  // Retention: finished jobs are deleted after 14 days (best effort).
  try {
    const cutoff = new Date(Date.now() - 14 * 24 * 60 * 60 * 1000).toISOString();
    await sbDeleteWhere(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "colab_jobs", {
      status: "in.(completed,failed,cancelled)",
      finished_at: `lt.${cutoff}`,
    });
  } catch (_) {}
  const supabaseUrl = String(env.SUPABASE_URL).replace(/\/+$/, "");
  try {
    const resp = await fetch(`${supabaseUrl}/rest/v1/rpc/agentmesh_reap_stale_colab_jobs`, {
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
      await sbUpdateWhere(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "colab_jobs", {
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
  // Claim jobs one by one, skipping sessions already claimed in this run.
  // Colab runs calls to one session serially, so parallel same-session calls
  // would only queue upstream and time out.
  const claimed = [];
  const claimedSessions = new Set();
  for (let i = 0; i < slots; i += 1) {
    const job = await claimColabJob(env, [...claimedSessions]);
    if (!job) break;
    const session = typeof job.arguments?.session === "string" ? job.arguments.session : "";
    if (session) claimedSessions.add(session);
    claimed.push(job);
  }
  await Promise.all(claimed.map((job) => processColabJob(env, job)));
  return { processed: claimed.length };
}

export async function handleColabMcpCall(request, env) {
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
  const publicOrigin = String(body?.public_origin || "").trim();

  // Background job control tools (colab_job_status / cancel / list).
  if (JOB_CONTROL_TOOLS.has(toolName)) {
    try {
      const result = await handleJobControl(env, projectId, toolName, args);
      return jsonResponse({ ok: true, result });
    } catch (err) {
      const e = asError(err);
      return jsonResponse({ ok: false, error: { code: e.rpcCode, message: e.message, ...(e.rpcData ? { data: e.rpcData } : {}) } });
    }
  }

  const canonical = TOOL_ALIASES[toolName];
  if (!toolName || !canonical) {
    return jsonResponse({ ok: false, error: { code: -32601, message: `Unknown Colab tool: ${toolName}` } });
  }

  let integration = null;
  try {
    // Integration gate: the project's Colab integration must be enabled.
    const intRows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "integrations", {
      select: "id,key,enabled,status,last_error",
      filters: { project_id: `eq.${projectId}`, key: "in.(colab_gpu,colab_mcp,colab)" },
      limit: 1,
    }).catch(() => []);
    integration = Array.isArray(intRows) && intRows[0] ? intRows[0] : null;
    if (integration && !Number(integration.enabled)) {
      throw rpcError(
        RPC_INTEGRATION_DISABLED,
        "This MCP integration is disabled. Enable it in MCP Connections.",
        { integration: "colab_gpu" },
      );
    }

    // Per-tool permission gate.
    const permName = permissionNameFor(toolName);
    const permRows = await sbSelect(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "tool_permissions", {
      select: "tool_name,enabled",
      filters: { project_id: `eq.${projectId}`, integration_key: "in.(colab_gpu,colab_mcp,colab)" },
      limit: 200,
    }).catch(() => []);
    const permList = Array.isArray(permRows) ? permRows : [];
    const match = permList.find((row) => row.tool_name === permName)
      || permList.find((row) => row.tool_name === toolName);
    if (match && match.enabled === false) {
      throw rpcError(
        RPC_TOOL_NOT_PERMITTED,
        `Tool '${permName}' is disabled in MCP Connections.`,
        { integration: "colab_gpu", tool: permName },
      );
    }

    // Async job mode for long-running calls: explicit async=true, or a
    // timeout hint of 90 seconds or more (unless async=false is set).
    const rawTimeout = args.timeout_seconds ?? args.timeout;
    const timeoutSeconds = Number(rawTimeout);
    const wantsAsync = args.async === true
      || (args.async !== false && Number.isFinite(timeoutSeconds) && timeoutSeconds >= ASYNC_AUTO_TIMEOUT_SECONDS);
    if (wantsAsync) {
      const now = new Date().toISOString();
      const queuedArgs = stripAsyncArg(args);
      // Pin one executionId for resumable session-target jobs so a timeout
      // can reattach to the running execution instead of running code twice.
      if (RESUMABLE_TOOLS.has(canonical) && queuedArgs.session && !queuedArgs.executionId) {
        queuedArgs.executionId = crypto.randomUUID();
      }
      const job = await sbInsert(env.SUPABASE_URL, env.SUPABASE_SERVICE_ROLE_KEY, "colab_jobs", {
        project_id: projectId,
        tool_name: toolName,
        arguments: queuedArgs,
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
          poll: "Call colab_job_status with { job_id } until status is completed or failed.",
          poll_interval_seconds: 5,
        }),
      });
    }

    const accessToken = await resolveAccessToken(env, projectId);
    const ctx = { accessToken, projectId, publicOrigin };
    // Never forward the bridge-only `async` flag to Google Colab.
    const result = await dispatchColabTool(ctx, toolName, canonical, stripAsyncArg(args));
    const now = new Date().toISOString();
    if (integration && integration.last_error) {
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
    return jsonResponse({ ok: false, error: { code: e.rpcCode, message: e.message, ...(e.rpcData ? { data: e.rpcData } : {}) } });
  }
}
