/**
 * AgentMesh AI Gateway Worker — native edge gateway for all AI traffic.
 *
 * Serves OpenAI Chat, OpenAI Responses, Anthropic Messages and Gemini Native
 * protocols directly on Cloudflare so inference bandwidth never touches the
 * Render backend (which now only serves the dashboard/website):
 *
 *   - Auth: static token, generated API keys and profile bearer tokens are
 *     verified against the shared Supabase database (SHA-256 key hashes).
 *   - Catalog: models/profiles/provider configs come from Supabase tables.
 *   - Credentials: provider API keys are Fernet-encrypted at rest with the
 *     same SECRET_KEY-derived key the Python backend uses; they are decrypted
 *     in-isolate and never logged. Rotation is least-recently-used (or
 *     health-ranked), with per-(credential, model) RPM/RPD quota tracking,
 *     failure classification, cooldowns and the same-key verification call
 *     for hinted models — mirroring app/ai/routing.py + quota.py + limits.py.
 *   - Protocols: requests are translated to the upstream provider's native
 *     adapter (openai_compatible / gemini / anthropic) and responses back to
 *     the client's protocol, mirroring app/ai/adapters.py, protocols.py and
 *     anthropic_compat.py. When the client protocol matches the upstream
 *     adapter natively (e.g. Anthropic client → Anthropic provider, Gemini
 *     native → Gemini provider) the request/response pass through verbatim.
 *
 * If the Supabase/Fernet secrets are absent the worker falls back to a
 * transparent proxy to the Render backend so traffic keeps flowing.
 */

import { AsyncLocalStorage } from "node:async_hooks";
import {
  CircuitBreaker,
  QuotaMonitor,
  KVSupervisor,
  DurableObjectSupervisor,
  FallbackController,
  SupervisorRouter,
  RequestRecoveryManager,
  RequestSupervisorDO,
  SUPERVISOR_BACKENDS,
  PROVIDER_STATUS,
  PERSISTENCE_STATUS,
  DELIVERY_STATUS,
  EXECUTION_MODE,
} from "./supervisor.js";

export { RequestSupervisorDO };

// ── Resilient Supervisor singleton (per isolate) ─────────────────────────────
// Shared circuit breaker & quota monitor track backend health and free-tier
// headroom across requests in this isolate. Request state lives durably in
// SQLite-backed Durable Objects (with KV fallback only when DO is unavailable).
const supervisorCircuitBreaker = new CircuitBreaker({ failureThreshold: 3, cooldownMs: 30000 });
const supervisorQuotaMonitor = new QuotaMonitor();
const supervisorFallbackController = new FallbackController({
  preferredBackend: SUPERVISOR_BACKENDS.DURABLE_OBJECT,
  circuitBreaker: supervisorCircuitBreaker,
  quotaMonitor: supervisorQuotaMonitor,
  onTransition: (ev) => logEvent("supervisor_backend_transition", ev),
});

function createSupervisorForEnv(env) {
  const doSup = new DurableObjectSupervisor(env?.SUPERVISOR_DO || null, { quotaMonitor: supervisorQuotaMonitor });
  const kvSup = new KVSupervisor(env?.SIGVAULT || null, { quotaMonitor: supervisorQuotaMonitor, prefix: "sup:" });
  const router = new SupervisorRouter({
    doSupervisor: doSup,
    kvSupervisor: kvSup,
    fallbackController: supervisorFallbackController,
    logger: (event, fields) => logEvent(event, fields),
  });
  const persistToSupabase = async (record) => {
    if (!env?.SUPABASE_URL || !env?.SUPABASE_SERVICE_ROLE_KEY) return;
    if (overSubrequestBudget(44)) throw new Error("subrequest_budget_exhausted");
    bumpSubrequests();
    const row = {
      request_id: record.request_id,
      project_id: record.project_id || "default",
      idempotency_key: record.idempotency_key || null,
      supervisor_backend: record.supervisor_backend || SUPERVISOR_BACKENDS.DURABLE_OBJECT,
      execution_mode: record.execution_mode || EXECUTION_MODE.LIVE_STREAM,
      protocol: record.protocol || "openai_chat",
      requested_model: record.requested_model || "",
      served_model: record.served_model || null,
      provider_key: record.provider_key || "",
      credential_ref: record.credential_ref || null,
      provider_status: record.provider_status || PROVIDER_STATUS.UNKNOWN,
      persistence_status: record.persistence_status || PERSISTENCE_STATUS.PERSISTED_SUPABASE,
      delivery_status: record.delivery_status || DELIVERY_STATUS.PENDING,
      owner_worker_id: record.owner_worker_id || null,
      fencing_token: Number(record.fencing_token) || 1,
      lease_expires_at: record.lease_expires_at || null,
      result_text: record.result_text || null,
      result_json: record.result_json ? (typeof record.result_json === "string" ? record.result_json : JSON.stringify(record.result_json)) : null,
      result_ref: record.result_ref || null,
      finish_reason: record.finish_reason || null,
      last_seq: Number(record.last_seq) || 0,
      prompt_tokens: Number(record.prompt_tokens) || 0,
      completion_tokens: Number(record.completion_tokens) || 0,
      total_tokens: Number(record.total_tokens) || 0,
      ttft_ms: record.ttft_ms ?? null,
      total_ms: record.total_ms ?? null,
      disconnect_reason: record.disconnect_reason || null,
      error_code: record.error_code || null,
      error_message: record.error_message ? String(record.error_message).slice(0, 1000) : null,
      recovery_attempts: Number(record.recovery_attempts) || 0,
      duplicate_prevented: Boolean(record.duplicate_prevented),
      provider_completed_at: record.provider_completed_at || null,
      persisted_at: record.persisted_at || new Date().toISOString(),
      delivered_at: record.delivered_at || null,
      updated_at: new Date().toISOString(),
    };
    const resp = await fetch(`${sbBase(env)}/rest/v1/ai_supervisor_requests?on_conflict=request_id`, {
      method: "POST",
      headers: sbHeaders(env, {
        "content-type": "application/json",
        prefer: "resolution=merge-duplicates,return=minimal",
      }),
      body: JSON.stringify(row),
      signal: AbortSignal.timeout(5000),
    });
    if (!resp.ok) {
      throw new Error(`Supabase ai_supervisor_requests upsert failed: HTTP ${resp.status}`);
    }
  };
  const recovery = new RequestRecoveryManager({
    router,
    persistToSupabase,
    logger: (event, fields) => logEvent(event, fields),
  });
  return { router, recovery, doSup, kvSup };
}

function extractIdempotencyKey(request) {
  const raw = request.headers.get("idempotency-key") || request.headers.get("x-idempotency-key") || "";
  const trimmed = raw.trim();
  return trimmed ? trimmed.slice(0, 255) : null;
}

function extractExecutionMode(request) {
  const raw = (request.headers.get("x-execution-mode") || "").trim().toLowerCase();
  if (raw === EXECUTION_MODE.RECOVERABLE_JOB || raw === "recoverable") return EXECUTION_MODE.RECOVERABLE_JOB;
  return EXECUTION_MODE.LIVE_STREAM;
}

function extractRequestId(request) {
  const raw = (request.headers.get("x-request-id") || "").trim();
  if (raw && /^[A-Za-z0-9._:-]{6,128}$/.test(raw)) return raw;
  return `req_${crypto.randomUUID().replace(/-/g, "")}`;
}

function supervisorHeaders(ctx) {
  if (!ctx) return {};
  return {
    "x-request-id": ctx.requestId,
    "x-supervisor-backend": ctx.backend || SUPERVISOR_BACKENDS.DEGRADED_LOCAL,
    ...(ctx.executionMode ? { "x-execution-mode": ctx.executionMode } : {}),
  };
}

function buildReplayResponse(existingRec, backend) {
  const baseHeaders = {
    "x-request-id": existingRec.request_id,
    "x-supervisor-backend": backend || existingRec.supervisor_backend || "",
    "x-idempotent-replay": "true",
    "x-provider-status": existingRec.provider_status || PROVIDER_STATUS.UNKNOWN,
    "x-persistence-status": existingRec.persistence_status || PERSISTENCE_STATUS.NONE,
    "x-delivery-status": existingRec.delivery_status || DELIVERY_STATUS.PENDING,
  };
  if (
    existingRec.provider_status === PROVIDER_STATUS.COMPLETED &&
    existingRec.persistence_status !== PERSISTENCE_STATUS.NONE &&
    existingRec.persistence_status !== PERSISTENCE_STATUS.FAILED
  ) {
    if (existingRec.result_json) {
      const parsed = typeof existingRec.result_json === "string"
        ? JSON.parse(existingRec.result_json)
        : existingRec.result_json;
      return jsonResponse(parsed, 200, baseHeaders);
    }
    return jsonResponse({
      id: existingRec.request_id,
      object: "chat.completion",
      model: existingRec.served_model || existingRec.requested_model,
      choices: [{
        index: 0,
        message: { role: "assistant", content: existingRec.result_text || "" },
        finish_reason: existingRec.finish_reason || "stop",
      }],
      usage: {
        prompt_tokens: existingRec.prompt_tokens || 0,
        completion_tokens: existingRec.completion_tokens || 0,
        total_tokens: existingRec.total_tokens || 0,
      },
      supervisor: {
        request_id: existingRec.request_id,
        provider_status: existingRec.provider_status,
        persistence_status: existingRec.persistence_status,
        delivery_status: existingRec.delivery_status,
        result_ref: existingRec.result_ref || null,
      },
    }, 200, baseHeaders);
  }
  const statusCode = existingRec.provider_status === PROVIDER_STATUS.RUNNING ? 409 : 409;
  return jsonResponse({
    error: {
      message: existingRec.provider_status === PROVIDER_STATUS.RUNNING
        ? "A request with this idempotency key is currently running. Poll /v1/requests/{id} instead of retrying."
        : `Previous request outcome is ${existingRec.provider_status}. Automatic replay is blocked to prevent duplicate provider execution.`,
      type: "conflict_error",
      code: existingRec.provider_status === PROVIDER_STATUS.RUNNING ? "request_in_progress" : "duplicate_outcome_unknown",
      request_id: existingRec.request_id,
      provider_status: existingRec.provider_status,
      persistence_status: existingRec.persistence_status,
      delivery_status: existingRec.delivery_status,
    },
  }, statusCode, baseHeaders);
}

async function handleGetSupervisorRequest(env, requestId) {
  const { router } = createSupervisorForEnv(env);
  let rec = null;
  try {
    rec = await router.getRequest(requestId);
  } catch (err) {
    logEvent("supervisor_get_failed", { request_id: requestId, error: String(err?.message || err) });
  }
  // Fallback read from Supabase long-term ledger if DO/KV don't have it (e.g. evicted/expired).
  if (!rec && env?.SUPABASE_URL && env?.SUPABASE_SERVICE_ROLE_KEY) {
    try {
      const rows = await sbSelect(env, "ai_supervisor_requests", {
        filters: { request_id: `eq.${requestId}` },
        limit: 1,
      });
      if (rows[0]) rec = rows[0];
    } catch { /* noop */ }
  }
  if (!rec) {
    return jsonResponse({ error: { message: `Request ${requestId} not found.`, type: "not_found_error", code: "request_not_found" } }, 404);
  }
  return jsonResponse({
    request_id: rec.request_id,
    idempotency_key: rec.idempotency_key || null,
    supervisor_backend: rec.supervisor_backend || null,
    execution_mode: rec.execution_mode || EXECUTION_MODE.LIVE_STREAM,
    protocol: rec.protocol || null,
    requested_model: rec.requested_model || null,
    served_model: rec.served_model || null,
    provider_key: rec.provider_key || null,
    provider_status: rec.provider_status,
    persistence_status: rec.persistence_status,
    delivery_status: rec.delivery_status,
    fencing_token: rec.fencing_token,
    lease_expires_at: rec.lease_expires_at || null,
    last_seq: rec.last_seq || 0,
    finish_reason: rec.finish_reason || null,
    result_text: rec.result_text ?? null,
    result_ref: rec.result_ref || null,
    usage: {
      prompt_tokens: rec.prompt_tokens || 0,
      completion_tokens: rec.completion_tokens || 0,
      total_tokens: rec.total_tokens || 0,
    },
    ttft_ms: rec.ttft_ms ?? null,
    total_ms: rec.total_ms ?? null,
    disconnect_reason: rec.disconnect_reason || null,
    error_code: rec.error_code || null,
    error_message: rec.error_message || null,
    recovery_attempts: rec.recovery_attempts || 0,
    provider_completed_at: rec.provider_completed_at || null,
    persisted_at: rec.persisted_at || null,
    delivered_at: rec.delivered_at || null,
    updated_at: rec.updated_at || null,
  }, 200, { "x-request-id": rec.request_id, "x-supervisor-backend": rec.supervisor_backend || "" });
}

async function handleRecoverSupervisorRequest(env, requestId) {
  const { recovery } = createSupervisorForEnv(env);
  const res = await recovery.recoverRequest(requestId);
  if (!res?.ok) {
    return jsonResponse({
      ok: false,
      reason: res?.reason || "recovery_failed",
      safe_to_replay_provider: false,
      record: res?.record || null,
    }, res?.reason === "not_found" ? 404 : 409);
  }
  return jsonResponse({
    ok: true,
    backend: res.backend,
    fencing_token: res.fencingToken,
    safe_to_replay_provider: res.safeToReplayProvider,
    has_persisted_result: res.hasPersistedResult,
    provider_status: res.record?.provider_status,
    persistence_status: res.record?.persistence_status,
    delivery_status: res.record?.delivery_status,
    result_text: res.hasPersistedResult ? res.record?.result_text ?? null : null,
  });
}

// Per-request context (execution ctx + start time) so fire-and-forget
// bookkeeping writes can be registered with waitUntil and latency can be
// split into preflight vs upstream phases in logs.
const requestContext = new AsyncLocalStorage();

function track(promise) {
  const p = Promise.resolve(promise).catch(() => {});
  const ctx = requestContext.getStore()?.ctx;
  if (ctx?.waitUntil) {
    try { ctx.waitUntil(p); } catch { /* noop */ }
  }
  return p;
}

function requestStartedAt() {
  return requestContext.getStore()?.startedAt ?? null;
}

// Cloudflare caps subrequests per invocation (50 on the free plan). Count
// every external fetch so rotation can shed non-critical writes and stop
// launching attempts before the platform hard-fails the request with a 500.
function bumpSubrequests() {
  const store = requestContext.getStore();
  if (store) store.subrequests = (store.subrequests || 0) + 1;
}

function subrequestsUsed() {
  return requestContext.getStore()?.subrequests || 0;
}

function overSubrequestBudget(limit = 36) {
  return subrequestsUsed() > limit;
}

function subrequestBudgetOk() {
  return subrequestsUsed() <= 30;
}

function logTiming(fields) {
  try {
    console.log(JSON.stringify({ event: "gateway_timing", ...fields }));
  } catch { /* noop */ }
}

function logEvent(event, fields = {}) {
  try {
    console.log(JSON.stringify({ event, ...fields }));
  } catch { /* noop */ }
}

function credentialRef(id) {
  return String(id || "").slice(0, 8);
}

// ── Registry (mirrors app/ai/registry.py) ────────────────────────────────────
const PROVIDERS = {
  openrouter: { key: "openrouter", adapter: "openai_compatible", base_url: "https://openrouter.ai/api/v1", auth_header: "Authorization", auth_scheme: "Bearer", extra_headers: {} },
  openai: { key: "openai", adapter: "openai_compatible", base_url: "https://api.openai.com/v1", auth_header: "Authorization", auth_scheme: "Bearer", extra_headers: {} , max_tokens_field: "max_completion_tokens" },
  gemini: { key: "gemini", adapter: "gemini", base_url: "https://generativelanguage.googleapis.com/v1beta", auth_header: "x-goog-api-key", auth_scheme: "", extra_headers: {} },
  groq: { key: "groq", adapter: "openai_compatible", base_url: "https://api.groq.com/openai/v1", auth_header: "Authorization", auth_scheme: "Bearer", extra_headers: {} , max_tokens_field: "max_completion_tokens" },
  anthropic: { key: "anthropic", adapter: "anthropic", base_url: "https://api.anthropic.com/v1", auth_header: "Authorization", auth_scheme: "Bearer", extra_headers: { "anthropic-version": "2023-06-01" } },
  deepseek: { key: "deepseek", adapter: "openai_compatible", base_url: "https://api.deepseek.com", auth_header: "Authorization", auth_scheme: "Bearer", extra_headers: {} , max_tokens_field: "max_tokens" },
  xai: { key: "xai", adapter: "openai_compatible", base_url: "https://api.x.ai/v1", auth_header: "Authorization", auth_scheme: "Bearer", extra_headers: {} , max_tokens_field: "max_tokens" },
  mistral: { key: "mistral", adapter: "openai_compatible", base_url: "https://api.mistral.ai/v1", auth_header: "Authorization", auth_scheme: "Bearer", extra_headers: {} , max_tokens_field: "max_tokens" },
  together: { key: "together", adapter: "openai_compatible", base_url: "https://api.together.xyz/v1", auth_header: "Authorization", auth_scheme: "Bearer", extra_headers: {} , max_tokens_field: "max_tokens" },
  fireworks: { key: "fireworks", adapter: "openai_compatible", base_url: "https://api.fireworks.ai/inference/v1", auth_header: "Authorization", auth_scheme: "Bearer", extra_headers: {} , max_tokens_field: "max_tokens" },
};

const DEFAULT_TIMEOUT_MS = 90000;
const MAX_KEYS_PER_MODEL = 20;
// Delay before launching the single hedged duplicate attempt (see
// runHedged in executeWithRotation). Sized near the observed p90
// time-to-first-result for thinking models; one duplicate max. Suppressed
// for a minute after any TPM/RPM 429 (see lastQuota429At): a duplicate
// resends the full input and doubles token burn exactly when the
// per-minute token quota is the scarce resource.
const HEDGE_DELAY_MS = 120000;
let lastQuota429At = 0;
const DEFAULT_PROJECT = "default";
const ALL_SCOPES = "*";
const KNOWN_SCOPES = new Set(["sandbox", "files", "orchestrate", "integrations", "colab", "universal_api", "github_mcp", "google_drive", "packages", "ai_gateway", "admin"]);
const CREDENTIAL_ROTATIONS = new Set(["round_robin", "health_based"]);
// Maximum time a single request may wait for a key's local RPM/TPM/concurrency
// window to reopen before returning a retryable 429. The key is never rotated
// merely because a temporary RPM/TPM budget is exhausted.
const QUOTA_WAIT_BUDGET_MS = 65000;

// ── Small helpers ────────────────────────────────────────────────────────────
const enc = new TextEncoder();
const dec = new TextDecoder();

function jsonResponse(data, status = 200, headers = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "access-control-allow-origin": "*", ...headers },
  });
}

class HttpError extends Error {
  constructor(status, message, type = "invalid_request_error", code = "", details = null) {
    super(message);
    this.status = status;
    this.type = type;
    this.code = code || type;
    this.details = details && typeof details === "object" ? details : null;
    const retryAfterMs = this.details?.retry_after_ms ?? this.details?.retryAfterMs ?? null;
    this.retryAfterMs = retryAfterMs != null && Number.isFinite(Number(retryAfterMs)) ? Math.max(0, Number(retryAfterMs)) : null;
    this.retryAfterSeconds = this.retryAfterMs != null ? Math.max(1, Math.ceil(this.retryAfterMs / 1000)) : null;
    this.headers = this.retryAfterSeconds != null ? { "retry-after": String(this.retryAfterSeconds) } : {};
  }
}

function httpErrorHeaders(err) {
  return err instanceof HttpError && err.headers ? err.headers : {};
}

class ProviderError extends Error {
  constructor(message, { code = "upstream_error", statusCode = null, retryable = false, retryAfter = null } = {}) {
    super(message);
    this.code = code;
    this.statusCode = statusCode;
    this.retryable = retryable;
    this.retryAfter = retryAfter;
  }
}

function cleanModelId(value) {
  const text = String(value || "").trim();
  return text.startsWith("models/") ? text.slice("models/".length) : text;
}

function normalizePath(path) {
  let normalized = path;
  while (normalized.includes("/v1/v1/")) normalized = normalized.replace(/\/v1\/v1\//g, "/v1/");
  if (normalized.length > 1 && normalized.endsWith("/")) normalized = normalized.slice(0, -1);
  return normalized;
}

async function sha256Hex(text) {
  const digest = await crypto.subtle.digest("SHA-256", enc.encode(text));
  return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
}

function timingSafeEqual(a, b) {
  const ba = enc.encode(a || "");
  const bb = enc.encode(b || "");
  if (ba.length !== bb.length) return false;
  let diff = 0;
  for (let i = 0; i < ba.length; i += 1) diff |= ba[i] ^ bb[i];
  return diff === 0;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function parseScopes(scopes) {
  if (scopes == null) return [ALL_SCOPES];
  let items;
  if (typeof scopes === "string") items = scopes.replace(/;/g, ",").split(",").map((s) => s.trim());
  else if (Array.isArray(scopes)) items = scopes.map((s) => String(s).trim());
  else items = [];
  items = items.filter(Boolean);
  if (!items.length || items.includes(ALL_SCOPES) || items.includes("all")) return [ALL_SCOPES];
  const out = [];
  for (const item of items) if (KNOWN_SCOPES.has(item) && !out.includes(item)) out.push(item);
  return out;
}

function hasScope(principal, scope) {
  const scopes = principal?.scopes;
  return Array.isArray(scopes) && (scopes.includes(ALL_SCOPES) || scopes.includes("admin") || scopes.includes(scope));
}

// ── Fernet decryption (matches app/security.py _fernet/encrypt_secret) ──────
function base64UrlToBytes(text) {
  const b64 = String(text).replace(/-/g, "+").replace(/_/g, "/");
  const padded = b64.padEnd(Math.ceil(b64.length / 4) * 4, "=");
  const binary = atob(padded);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) out[i] = binary.charCodeAt(i);
  return out;
}

const fernetKeyCache = new Map();
async function fernetKeys(secretKey) {
  if (fernetKeyCache.has(secretKey)) return fernetKeyCache.get(secretKey);
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(secretKey)));
  const signing = { key: digest.slice(0, 16), cryptoKey: null };
  const encryption = { key: digest.slice(16, 32), cryptoKey: null };
  signing.cryptoKey = await crypto.subtle.importKey("raw", signing.key, { name: "HMAC", hash: "SHA-256" }, false, ["verify"]);
  encryption.cryptoKey = await crypto.subtle.importKey("raw", encryption.key, "AES-CBC", false, ["decrypt"]);
  const pair = { signing, encryption };
  fernetKeyCache.set(secretKey, pair);
  return pair;
}

async function fernetDecrypt(token, secretKey) {
  const raw = base64UrlToBytes(token);
  if (raw.length < 1 + 8 + 16 + 32) throw new Error("Fernet token too short");
  const { signing, encryption } = await fernetKeys(secretKey);
  const body = raw.slice(0, raw.length - 32);
  const signature = raw.slice(raw.length - 32);
  const valid = await crypto.subtle.verify("HMAC", signing.cryptoKey, signature, body);
  if (!valid) throw new Error("Fernet signature verification failed");
  const iv = raw.slice(1 + 8, 1 + 8 + 16);
  const ciphertext = raw.slice(1 + 8 + 16, raw.length - 32);
  const plain = await crypto.subtle.decrypt({ name: "AES-CBC", iv }, encryption.cryptoKey, ciphertext);
  return dec.decode(plain);
}

const credentialSecretCache = new Map();
async function decryptCredential(env, credential) {
  const cacheKey = credential.id;
  const cached = credentialSecretCache.get(cacheKey);
  if (cached && cached.encrypted === credential.secret_encrypted) return cached.plaintext;
  const plaintext = await fernetDecrypt(credential.secret_encrypted, env.SECRET_KEY);
  credentialSecretCache.set(cacheKey, { encrypted: credential.secret_encrypted, plaintext });
  return plaintext;
}

// ── Supabase REST client ─────────────────────────────────────────────────────
function sbBase(env) {
  return String(env.SUPABASE_URL || "").replace(/\/+$/, "");
}

function sbHeaders(env, extra = {}) {
  return {
    apikey: env.SUPABASE_SERVICE_ROLE_KEY,
    authorization: `Bearer ${env.SUPABASE_SERVICE_ROLE_KEY}`,
    accept: "application/json",
    ...extra,
  };
}

async function sbSelect(env, table, { select = "*", filters = {}, limit = null, order = null } = {}) {
  bumpSubrequests();
  const params = new URLSearchParams();
  params.set("select", select);
  for (const [column, expr] of Object.entries(filters)) params.set(column, expr);
  if (limit != null) params.set("limit", String(limit));
  if (order) params.set("order", order);
  const resp = await fetch(`${sbBase(env)}/rest/v1/${table}?${params.toString()}`, {
    headers: sbHeaders(env),
    signal: AbortSignal.timeout(15000),
  });
  if (!resp.ok) throw new Error(`Supabase ${table} select failed: HTTP ${resp.status} ${(await resp.text()).slice(0, 200)}`);
  const data = await resp.json();
  return Array.isArray(data) ? data : [];
}

async function sbPatch(env, table, id, fields) {
  bumpSubrequests();
  const resp = await fetch(`${sbBase(env)}/rest/v1/${table}?id=eq.${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: sbHeaders(env, { "content-type": "application/json", prefer: "return=minimal" }),
    body: JSON.stringify(fields),
    signal: AbortSignal.timeout(10000),
  });
  if (!resp.ok) throw new Error(`Supabase ${table} patch failed: HTTP ${resp.status}`);
}

async function sbInsert(env, table, row) {
  bumpSubrequests();
  const resp = await fetch(`${sbBase(env)}/rest/v1/${table}`, {
    method: "POST",
    headers: sbHeaders(env, { "content-type": "application/json", prefer: "return=minimal" }),
    body: JSON.stringify(row),
    signal: AbortSignal.timeout(10000),
  });
  if (!resp.ok) throw new Error(`Supabase ${table} insert failed: HTTP ${resp.status}`);
}

async function sbPatchQuiet(env, table, id, fields) {
  try { await sbPatch(env, table, id, fields); } catch (err) { console.error(`sbPatch ${table} failed`, err?.message || err); }
}

// ── Authentication ───────────────────────────────────────────────────────────
function extractBearer(authorization) {
  if (!authorization) return null;
  const idx = authorization.indexOf(" ");
  if (idx === -1) return null;
  if (authorization.slice(0, idx).toLowerCase() !== "bearer") return null;
  const token = authorization.slice(idx + 1).trim();
  return token || null;
}

async function authenticate(request, env) {
  const expected = env.CONTROL_API_TOKEN || "";
  const supplied = extractBearer(request.headers.get("authorization")) || request.headers.get("x-api-key");

  if (expected && supplied && timingSafeEqual(supplied, expected)) {
    checkRateLimit({ kind: "static", key_id: null }, request);
    return { kind: "static", scopes: [ALL_SCOPES], key_id: null };
  }

  let dbError = false;
  if (supplied) {
    const hash = await sha256Hex(supplied);

    // Both lookups are independent: run them concurrently instead of paying
    // two sequential Supabase round trips on the preflight critical path.
    // Track lookup failures separately: a database/network outage must
    // surface as 503, not masquerade as an invalid-token 401.
    const guard = (p) => p.catch(() => { dbError = true; return []; });
    const [apiKeys, tokens] = await Promise.all([
      guard(sbSelect(env, "api_keys", {
        select: "id,name,scopes,revoked_at,expires_at,last_used_at",
        filters: { key_hash: `eq.${hash}`, project_id: `eq.${DEFAULT_PROJECT}` },
        limit: 1,
      })),
      guard(sbSelect(env, "ai_profile_tokens", {
        select: "id,name,profile_id,last_used_at",
        filters: { key_hash: `eq.${hash}` },
        limit: 1,
      })),
    ]);
    const record = apiKeys[0];
    if (record && !record.revoked_at && (!record.expires_at || new Date(record.expires_at).getTime() > Date.now())) {
      if (!record.last_used_at || Date.now() - new Date(record.last_used_at).getTime() > 300000) {
        track(sbPatchQuiet(env, "api_keys", record.id, { last_used_at: new Date().toISOString() }));
      }
      checkRateLimit({ kind: "api_key", key_id: record.id }, request);
      return { kind: "api_key", scopes: parseScopes(record.scopes), key_id: record.id, key_name: record.name, project_id: record.project_id || DEFAULT_PROJECT };
    }

    const token = tokens[0];
    if (token) {
      if (!token.last_used_at || Date.now() - new Date(token.last_used_at).getTime() > 300000) {
        track(sbPatchQuiet(env, "ai_profile_tokens", token.id, { last_used_at: new Date().toISOString() }));
      }
      checkRateLimit({ kind: "profile_token", key_id: token.id }, request);
      return { kind: "profile_token", scopes: ["ai_gateway"], key_id: token.id, key_name: token.name, profile_id: token.profile_id };
    }
  }

  if (!expected) {
    checkRateLimit({ kind: "anonymous", key_id: null }, request);
    return { kind: "anonymous", scopes: [ALL_SCOPES], key_id: null };
  }
  if (dbError && supplied) {
    throw new HttpError(503, "Authentication backend unavailable. Please retry shortly.", "server_error", "auth_backend_unavailable");
  }
  throw new HttpError(401, "Invalid or missing API token.", "invalid_request_error", "invalid_request_error");
}

function requireAiGatewayScope(principal) {
  if (!hasScope(principal, "ai_gateway")) {
    throw new HttpError(403, "This capability does not permit 'ai_gateway' access.", "invalid_request_error", "insufficient_scope");
  }
}

// ── Worker-level rate limiting (token bucket per principal) ─────────────────
// Protects against brute-force and runaway clients before they hit Supabase.
// Each principal (API key or anonymous IP) gets 60 requests/minute burst,
// 10 requests/minute sustained. Per-isolate in-memory; shared nothing across
// isolates (acceptable for free-tier Workers).
const RATE_LIMIT_WINDOW_MS = 60000;
const RATE_LIMIT_MAX = 60;
const RATE_LIMIT_SUSTAINED = 10;
const RATE_LIMIT_MAX_BUCKETS = 10000;
const rateLimitBuckets = new Map();
let lastRateLimitSweep = 0;

function rateLimitKey(principal, request) {
  const kind = principal.kind || "anonymous";
  if (kind === "anonymous") {
    const ip = request.headers.get("cf-connecting-ip") || "unknown";
    return `rl:anon:${ip}`;
  }
  // Static tokens have no key_id: key them by principal kind so they never
  // share a bucket with anonymous callers.
  return principal.key_id ? `rl:${kind}:${principal.key_id}` : `rl:${kind}`;
}

function sweepRateLimitBuckets(now) {
  if (now - lastRateLimitSweep < 10000 && rateLimitBuckets.size < RATE_LIMIT_MAX_BUCKETS) return;
  lastRateLimitSweep = now;
  const staleBefore = now - RATE_LIMIT_WINDOW_MS * 2;
  for (const [k, b] of rateLimitBuckets.entries()) {
    if (b.lastRefill < staleBefore) rateLimitBuckets.delete(k);
  }
  if (rateLimitBuckets.size <= RATE_LIMIT_MAX_BUCKETS) return;
  // Pathological distinct-IP flood: evict the oldest buckets until bounded.
  const entries = [...rateLimitBuckets.entries()].sort((a, b) => a[1].lastRefill - b[1].lastRefill);
  for (const [k] of entries) {
    if (rateLimitBuckets.size <= RATE_LIMIT_MAX_BUCKETS / 2) break;
    rateLimitBuckets.delete(k);
  }
}

function checkRateLimit(principal, request) {
  const key = rateLimitKey(principal, request);
  const now = Date.now();
  sweepRateLimitBuckets(now);
  let bucket = rateLimitBuckets.get(key);
  if (!bucket) {
    bucket = { tokens: RATE_LIMIT_MAX, lastRefill: now };
    rateLimitBuckets.set(key, bucket);
  }
  // Refill tokens at sustained rate.
  const elapsed = now - bucket.lastRefill;
  bucket.lastRefill = now;
  bucket.tokens = Math.min(RATE_LIMIT_MAX, bucket.tokens + (elapsed / RATE_LIMIT_WINDOW_MS) * RATE_LIMIT_SUSTAINED);
  if (bucket.tokens < 1) {
    const retryAfterMs = Math.max(1000, Math.ceil((1 - bucket.tokens) * (RATE_LIMIT_WINDOW_MS / RATE_LIMIT_SUSTAINED)));
    throw new HttpError(429, "Rate limit exceeded. Slow down.", "rate_limit_error", "rate_limited", { retryAfterMs });
  }
  bucket.tokens -= 1;
}

// ── Catalog / provider resolution ────────────────────────────────────────────
const modelsCache = { expires: 0, rows: null };
const MODEL_SELECT_BASE = "id,project_id,provider_key,provider_model_id,display_name,enabled,rpm_limit,rpd_limit,discovered_at,family,context_window,max_output_tokens,capabilities_json";
// tpm_limit column lands via the Python backend's startup ALTERs; fall back
// to the base select until it exists so this deploy is order-independent.
async function sbSelectModels(env, filters, limit) {
  try {
    return await sbSelect(env, "ai_models", { select: `${MODEL_SELECT_BASE},tpm_limit`, filters, limit });
  } catch {
    return sbSelect(env, "ai_models", { select: MODEL_SELECT_BASE, filters, limit });
  }
}

async function listAllModels(env) {
  if (modelsCache.rows && modelsCache.expires > Date.now()) return modelsCache.rows;
  const rows = await sbSelectModels(
    env,
    { project_id: `eq.${DEFAULT_PROJECT}` },
    1000,
  );
  modelsCache.rows = rows;
  modelsCache.expires = Date.now() + 300000; // 5 min TTL (was 1 min)
  return rows;
}

async function getModelById(env, modelId) {
  if (modelsCache.rows && modelsCache.expires > Date.now()) {
    const cached = modelsCache.rows.find((m) => m.id === modelId);
    if (cached) return cached;
  }
  const rows = await sbSelectModels(
    env,
    { id: `eq.${encodeURIComponent(modelId)}` },
    1,
  );
  return rows[0] || null;
}

async function resolveModels(env, modelId) {
  const wanted = String(modelId || "").trim();
  if (!wanted) throw new HttpError(400, "The 'model' field is required.", "invalid_request_error", "missing_model");
  const all = await listAllModels(env);
  const exact = all.filter((m) => m.provider_model_id === wanted);
  let matches = exact;
  if (!matches.length) {
    matches = all.filter((m) => (m.display_name || "").trim() === wanted
      || m.provider_model_id === `models/${wanted}`
      || cleanModelId(m.provider_model_id) === wanted);
  }
  if (!matches.length) throw new HttpError(404, `The model '${wanted}' does not exist.`, "invalid_request_error", "model_not_found");
  const enabled = matches.filter((m) => m.enabled);
  if (!enabled.length) throw new HttpError(400, `The model '${wanted}' is disabled.`, "invalid_request_error", "model_disabled");
  return enabled;
}

const profileCache = new Map();
async function cachedProfile(key, producer) {
  const hit = profileCache.get(key);
  if (hit && hit.expires > Date.now()) return hit.row;
  const row = await producer();
  profileCache.set(key, { expires: Date.now() + 120000, row }); // 2 min TTL (was 30s)
  return row;
}

async function getProfileById(env, profileId) {
  return cachedProfile(`id:${profileId}`, async () => {
    const rows = await sbSelect(env, "ai_model_profiles", {
      select: "id,project_id,slug,name,provider_key,model_id,credential_id,credential_rotation,base_url_override,enabled,config_json",
      filters: { id: `eq.${encodeURIComponent(profileId)}` },
      limit: 1,
    });
    return rows[0] || null;
  });
}

async function getProfileBySlug(env, projectId, slug) {
  return cachedProfile(`slug:${projectId}:${slug}`, async () => {
    const rows = await sbSelect(env, "ai_model_profiles", {
      select: "id,project_id,slug,name,provider_key,model_id,credential_id,credential_rotation,base_url_override,enabled,config_json",
      filters: { project_id: `eq.${encodeURIComponent(projectId)}`, slug: `eq.${encodeURIComponent(slug)}` },
      limit: 1,
    });
    return rows[0] || null;
  });
}

function normalizeProviderKey(key) {
  return String(key || "").trim().toLowerCase();
}

async function resolveProvider(env, providerKey) {
  const key = normalizeProviderKey(providerKey);
  if (PROVIDERS[key]) return PROVIDERS[key];
  const rows = await sbSelect(env, "ai_custom_providers", {
    select: "provider_key,name,adapter,base_url,auth_header,auth_scheme,extra_headers_json,enabled",
    filters: { project_id: `eq.${DEFAULT_PROJECT}`, provider_key: `eq.${encodeURIComponent(key)}` },
    limit: 1,
  }).catch(() => []);
  const custom = rows[0];
  if (!custom || !custom.enabled) return null;
  let extra = {};
  try { extra = JSON.parse(custom.extra_headers_json || "{}"); } catch { extra = {}; }
  return {
    key: custom.provider_key,
    name: custom.name || custom.provider_key,
    adapter: custom.adapter || "openai_compatible",
    base_url: custom.base_url || "",
    auth_header: custom.auth_header || "Authorization",
    auth_scheme: custom.auth_scheme ?? "Bearer",
    extra_headers: extra,
  };
}

// Credentials cache: avoids re-fetching all credentials on every rotation round.
// TTL 30s. Rows are mutated in place by rotation bookkeeping (last_used_at,
// failure/success state), so cached entries stay coherent within the isolate.
// Provider-project scoping is applied locally from the same fetched pool, which
// keeps a single row object per credential and matches the Python selector.
const credentialsCache = new Map();
async function listCredentialsCached(env, providerKey, providerProjectId = null) {
  const cacheKey = normalizeProviderKey(providerKey);
  const hit = credentialsCache.get(cacheKey);
  let rows;
  if (hit && hit.expires > Date.now()) {
    rows = hit.rows;
  } else {
    rows = await sbSelect(env, "ai_provider_credentials", {
      select: "id,provider_key,secret_encrypted,enabled,status,cooldown_until,unavailable_reason,quota_reset_at,consecutive_failures,success_count,failure_count,request_count,last_used_at,last_error,created_at,provider_project_id",
      filters: {
        project_id: `eq.${DEFAULT_PROJECT}`,
        provider_key: `eq.${encodeURIComponent(cacheKey)}`,
      },
      order: "created_at.asc",
      limit: 500,
    });
    credentialsCache.set(cacheKey, { expires: Date.now() + 30000, rows });
  }
  if (!providerProjectId) return rows;
  return rows.filter((row) => row.provider_project_id === providerProjectId);
}

// Quota rows cache: avoids re-fetching quota rows for a model on every rotation.
// TTL 15s. Rows/maps are mutated in place by reserve/settle, so repeated
// requests in the same isolate see local increments without invalidating and
// re-fetching the table on every call; other isolates converge within the TTL.
const quotaRowsCache = new Map();
async function quotaRowsForModelCached(env, modelId) {
  const hit = quotaRowsCache.get(modelId);
  if (hit && hit.expires > Date.now()) return hit.rows;
  let rows;
  try {
    rows = await sbSelect(env, "ai_credential_model_quotas", {
      select: "id,credential_id,rpm_limit,rpd_limit,rpm_usage,rpd_usage,rpm_window_start,rpd_window_start,enabled,advisory,tpm_limit,tpm_usage,tpm_reserved,tpm_window_start,quota_mode,header_limits_json,concurrency_limit,active_concurrency",
      filters: { model_id: `eq.${encodeURIComponent(modelId)}` },
      limit: 500,
    });
  } catch {
    rows = await sbSelect(env, "ai_credential_model_quotas", {
      select: "id,credential_id,rpm_limit,rpd_limit,rpm_usage,rpd_usage,rpm_window_start,rpd_window_start,enabled,advisory",
      filters: { model_id: `eq.${encodeURIComponent(modelId)}` },
      limit: 500,
    }).catch(() => []);
  }
  const map = new Map();
  for (const row of rows) map.set(row.credential_id, row);
  quotaRowsCache.set(modelId, { expires: Date.now() + 15000, rows: map });
  return map;
}

const providerConfigCache = new Map();

async function effectiveBaseUrl(env, spec, profile) {
  if (profile?.base_url_override) return String(profile.base_url_override).replace(/\/+$/, "");
  const key = normalizeProviderKey(spec.key);
  if (!PROVIDERS[key]) return String(spec.base_url || "").replace(/\/+$/, "");
  const hit = providerConfigCache.get(key);
  if (hit && hit.expires > Date.now()) return hit.base_url;
  const rows = await sbSelect(env, "ai_provider_configs", {
    select: "base_url",
    filters: { project_id: `eq.${DEFAULT_PROJECT}`, provider_key: `eq.${encodeURIComponent(key)}` },
    limit: 1,
  }).catch(() => []);
  const configured = String(rows[0]?.base_url || "").trim();
  const baseUrl = (configured || spec.base_url || "").replace(/\/+$/, "");
  providerConfigCache.set(key, { expires: Date.now() + 300000, base_url: baseUrl }); // 5 min TTL (was 1 min)
  return baseUrl;
}

function authHeaders(spec, apiKey) {
  const headers = { ...(spec.extra_headers || {}) };
  const scheme = spec.auth_scheme ?? "Bearer";
  headers[spec.auth_header || "Authorization"] = scheme ? `${scheme} ${apiKey}` : apiKey;
  return headers;
}

// ── Gateway context resolution (mirrors _resolve_gateway_context) ───────────
async function profileTokenModel(env, principal) {
  if (!principal.profile_id) return null;
  const profile = await getProfileById(env, principal.profile_id);
  if (!profile || !profile.enabled || !profile.model_id || !profile.provider_key) {
    throw new HttpError(403, "This bearer token is no longer valid for its model profile.", "invalid_request_error", "profile_unavailable");
  }
  const model = await getModelById(env, profile.model_id);
  if (!model || !model.enabled || model.provider_key !== profile.provider_key) {
    throw new HttpError(403, "The model for this profile is unavailable.", "invalid_request_error", "model_unavailable");
  }
  return { model, profile };
}

async function resolveGatewayContext(env, principal, requestedModel, profileRoute) {
  let profile = null;
  let scoped = await profileTokenModel(env, principal);
  if (principal.profile_id && scoped) profile = scoped.profile;
  let scopedModel = scoped?.model || null;

  const wanted = String(requestedModel || "").trim();

  if (profileRoute) {
    const [projectId, slug] = profileRoute;
    if (projectId !== DEFAULT_PROJECT) {
      throw new HttpError(404, "Profile not found.", "invalid_request_error", "profile_not_found");
    }
    profile = await getProfileBySlug(env, projectId, slug);
    if (!profile || !profile.enabled || !profile.model_id) {
      throw new HttpError(404, "Profile not found.", "invalid_request_error", "profile_not_found");
    }
    if (principal.profile_id && String(principal.profile_id) !== String(profile.id)) {
      throw new HttpError(403, "This token is scoped to a different profile.", "invalid_request_error", "profile_not_allowed");
    }
    scopedModel = await getModelById(env, profile.model_id);
    if (!scopedModel || !scopedModel.enabled) {
      throw new HttpError(404, "Profile model is unavailable.", "invalid_request_error", "model_unavailable");
    }
  }

  // Resolve the profile's active provider project from config_json.
  // When set, credential selection is restricted to keys belonging to that
  // provider project (prevents cross-project quota circumvention).
  let providerProjectId = null;
  if (profile && profile.config_json) {
    try {
      const cfg = JSON.parse(profile.config_json);
      if (cfg && cfg.active_provider_project_id) {
        providerProjectId = String(cfg.active_provider_project_id);
      }
    } catch { /* config_json may not be JSON */ }
  }

  if (scopedModel) {
    const providerModelId = String(scopedModel.provider_model_id || "").trim();
    const aliases = new Set([providerModelId, cleanModelId(providerModelId), String(scopedModel.display_name || "").trim()].filter(Boolean));
    if (wanted && !aliases.has(wanted) && !profileRoute) {
      throw new HttpError(403, "This bearer token is scoped to one model profile and cannot use other models.", "invalid_request_error", "model_not_allowed");
    }
    const responseModel = profileRoute && wanted && !aliases.has(wanted)
      ? scopedModel.provider_model_id
      : (wanted || scopedModel.provider_model_id);
    return { candidates: [scopedModel], responseModel, profile, scopedModel, providerProjectId };
  }

  const candidates = await resolveModels(env, wanted);
  return { candidates, responseModel: wanted, profile, scopedModel: null, providerProjectId };
}

// ── Credential selection + quota (mirrors routing.py / limits.py) ────────────
function credentialAvailable(cred, now = Date.now()) {
  if (!cred.enabled || cred.status === "invalid" || cred.status === "restricted") return false;
  if (cred.cooldown_until && new Date(cred.cooldown_until).getTime() > now) return false;
  return true;
}

function windowUsage(row, now) {
  const rpmStart = row.rpm_window_start ? new Date(row.rpm_window_start).getTime() : null;
  const rpdStart = row.rpd_window_start ? new Date(row.rpd_window_start).getTime() : null;
  const tpmStart = row.tpm_window_start ? new Date(row.tpm_window_start).getTime() : null;
  const rpmExpired = rpmStart == null || now - rpmStart >= 60000;
  const rpdExpired = rpdStart == null || now - rpdStart >= 86400000;
  const tpmExpired = tpmStart == null || now - tpmStart >= 60000;
  return {
    rpmReset: rpmExpired,
    rpdReset: rpdExpired,
    tpmReset: tpmExpired,
    rpmUsage: rpmExpired ? 0 : (row.rpm_usage || 0),
    rpdUsage: rpdExpired ? 0 : (row.rpd_usage || 0),
    tpmUsage: tpmExpired ? 0 : (row.tpm_usage || 0),
    tpmReserved: tpmExpired ? 0 : (row.tpm_reserved || 0),
  };
}

async function quotaRowsForModel(env, modelId) {
  const filters = { model_id: `eq.${encodeURIComponent(modelId)}` };
  let rows;
  try {
    rows = await sbSelect(env, "ai_credential_model_quotas", {
      select: "id,credential_id,rpm_limit,rpd_limit,rpm_usage,rpd_usage,rpm_window_start,rpd_window_start,enabled,advisory,tpm_limit,tpm_usage,tpm_reserved,tpm_window_start,quota_mode,header_limits_json,concurrency_limit,active_concurrency",
      filters,
      limit: 500,
    });
  } catch {
    rows = await sbSelect(env, "ai_credential_model_quotas", {
      select: "id,credential_id,rpm_limit,rpd_limit,rpm_usage,rpd_usage,rpm_window_start,rpd_window_start,enabled,advisory",
      filters,
      limit: 500,
    }).catch(() => []);
  }
  const map = new Map();
  for (const row of rows) map.set(row.credential_id, row);
  return map;
}

// Fast, conservative pre-dispatch input-token estimate (~3.5 chars/token),
// mirroring limits.estimate_tokens in the Python engine. No provider
// token-counting calls (they would burn quota/latency themselves);
// actuals reconcile reservations afterwards.
function estimateTokens(payload) {
  if (!payload || typeof payload !== "object") return 0;
  let chars = 0;
  if (typeof payload.prompt === "string") chars += payload.prompt.length;
  if (typeof payload.system === "string") chars += payload.system.length;
  const messages = Array.isArray(payload.messages) ? payload.messages : [];
  let images = 0;
  const countImagePart = (part) => {
    if (!part || typeof part !== "object") return;
    const kind = String(part.type || "");
    if (["image", "image_url", "input_image"].includes(kind) || "inline_data" in part || "inlineData" in part) images += 1;
    if (Array.isArray(part.content)) part.content.forEach(countImagePart);
  };
  for (const msg of messages) {
    if (!msg || typeof msg !== "object") continue;
    const content = msg.content;
    if (typeof content === "string") chars += content.length;
    else if (Array.isArray(content)) {
      for (const part of content) {
        if (typeof part?.text === "string") chars += part.text.length;
        else if (typeof part === "string") chars += part.length;
        countImagePart(part);
      }
    }
    for (const tc of msg.tool_calls || []) {
      const fn = tc?.function || tc;
      chars += String(fn?.name || "").length + String(fn?.arguments || "").length;
    }
  }
  if (payload.tools) {
    try { chars += JSON.stringify(payload.tools).length; } catch { /* noop */ }
  }
  // Images bill per tile at providers (Gemini 258 tokens/768px tile;
  // screenshots capped ~2000px ≈ up to ~2300): flat mid-range allowance
  // so image-heavy requests are not estimated as free.
  return Math.max(0, Math.ceil(chars / 3.5) + messages.length * 4 + images * 1200);
}

function partIsImage(part) {
  if (!part || typeof part !== "object") return false;
  const kind = String(part.type || "");
  if (["image", "image_url", "input_image"].includes(kind) || "inline_data" in part || "inlineData" in part) return true;
  return Array.isArray(part.content) && part.content.some(partIsImage);
}

function countImages(messages) {
  let total = 0;
  for (const msg of messages || []) {
    if (Array.isArray(msg?.content)) total += msg.content.filter(partIsImage).length;
  }
  return total;
}

// ── Context lifecycle: deterministic extractive compaction ──────────────────
// Mirrors app/ai/context_lifecycle.py. Compaction transforms a COPY of the
// request history (client-visible history stays intact), never splits a
// tool-call/tool-result pair, always keeps system + first user + latest
// turn, and replaces the dropped middle with an extractive digest (no
// extra model call, no invented progress).
function msgTextOf(msg) {
  const content = msg?.content;
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content.map((p) => (typeof p?.text === "string" ? p.text : typeof p === "string" ? p : "")).join("");
  }
  return "";
}

function msgTokensOf(msg) {
  return estimateTokens({ messages: [msg] });
}

function compactUnits(messages) {
  const units = [];
  let i = 0;
  while (i < messages.length) {
    const msg = messages[i];
    if (msg && (msg.tool_calls || msg.role === "assistant")) {
      const group = [i];
      let j = i + 1;
      while (j < messages.length && messages[j]?.role === "tool") {
        group.push(j);
        j += 1;
      }
      units.push(group);
      i = j;
    } else {
      units.push([i]);
      i += 1;
    }
  }
  return units;
}

function excerptOf(text, limit) {
  // Slice before normalizing: callers pass multi-KB tool outputs and the
  // Worker CPU budget is tight — never process unbounded text.
  const flat = String(text || "").slice(0, limit * 2).split(/\s+/).join(" ").trim();
  return flat.length > limit ? `${flat.slice(0, limit)}…` : flat;
}

function buildDigest(dropped, droppedTokens, charBudget) {
  const lines = [
    `[Context compacted by AgentMesh gateway: ${dropped.length} earlier messages (~${droppedTokens} tokens) condensed to fit provider limits. Your original session history is unchanged; this is a condensed continuation view. Current task state:]`,
  ];
  const completed = [];
  const errors = [];
  const userReqs = [];
  const files = [];
  const resultsByCall = new Map();
  for (const msg of dropped) {
    if (msg.role === "tool" && msg.tool_call_id) {
      resultsByCall.set(String(msg.tool_call_id), excerptOf(msgTextOf(msg), 180));
    }
  }
  const fileRe = /[\w.~/-]+\.(?:py|dart|js|ts|tsx|jsx|json|yaml|yml|md|txt|html|css|toml)\b/g;
  for (const msg of dropped) {
    for (const m of msgTextOf(msg).slice(0, 2000).matchAll(fileRe)) {
      if (!files.includes(m[0]) && files.length < 15) files.push(m[0]);
    }
    if (msg.role === "user") {
      const t = excerptOf(msgTextOf(msg), 200);
      if (t && userReqs[userReqs.length - 1] !== t) userReqs.push(t);
    }
    for (const call of msg.tool_calls || []) {
      const fn = call?.function && typeof call.function === "object" ? call.function : call;
      const name = String(fn?.name || "tool");
      const args = excerptOf(String(fn?.arguments || ""), 140);
      const result = resultsByCall.get(String(call?.id || "")) || "";
      completed.push(`- ${name}(${args})${result ? ` -> ${result}` : ""}`);
    }
    if (msg.role === "tool") {
      for (const line of msgTextOf(msg).slice(0, 4000).split("\n")) {
        if (/\b(error|failed|exception|traceback)\b/i.test(line)) {
          const ex = excerptOf(line, 160);
          if (ex && !errors.includes(ex) && errors.length < 5) errors.push(ex);
        }
      }
    }
  }
  if (userReqs.length) {
    lines.push("User requests (condensed):");
    for (const r of userReqs.slice(0, 5)) lines.push(`- ${r}`);
  }
  if (completed.length) {
    lines.push("Completed tool calls:");
    lines.push(...completed.slice(0, 20));
    if (completed.length > 20) lines.push(`- …and ${completed.length - 20} more`);
  }
  if (files.length) lines.push(`Files touched: ${files.join(", ")}`);
  const droppedImages = countImages(dropped);
  if (droppedImages) lines.push(`- [${droppedImages} image attachment(s) omitted by compaction; the originals remain in the client session history]`);
  if (errors.length) {
    lines.push("Errors seen:");
    for (const e of errors) lines.push(`- ${e}`);
  }
  let digest = lines.join("\n");
  if (digest.length > charBudget) digest = `${digest.slice(0, charBudget)}…`;
  return digest;
}

function compactMessages(messages, tools, targetTokens) {
  const msgs = (messages || []).filter((m) => m && typeof m === "object");
  const estBefore = estimateTokens({ messages: msgs, tools });
  if (estBefore <= targetTokens || !msgs.length) return null;
  const headIdx = new Set();
  msgs.forEach((m, i) => { if (m.role === "system") headIdx.add(i); });
  const firstUser = msgs.findIndex((m) => m.role === "user");
  if (firstUser >= 0) headIdx.add(firstUser);
  const head = [...headIdx].sort((a, b) => a - b).map((i) => msgs[i]);
  const headTokens = estimateTokens({ messages: head, tools });
  const units = compactUnits(msgs).filter((u) => !u.every((i) => headIdx.has(i)));

  // If there are no non-head units (single-message conversation), try
  // truncating head message content as last resort before giving up.
  if (units.length === 0) {
    for (const msg of [...head].sort((a, b) => -((a?.content || "").length - (b?.content || "").length))) {
      if (typeof msg.content === "string" && msg.content.length > 1200) {
        msg.content = `${msg.content.slice(0, 800)}\n…[truncated by gateway context lifecycle to fit provider limits]…\n${msg.content.slice(-400)}`;
        const _estAfter = estimateTokens({ messages: msgs, tools });
        if (_estAfter <= targetTokens) return { messages: msgs, after: _estAfter, before: estBefore, dropped: 0, digest: "" };
      }
    }
    return null;
  }

  const tailBudget = Math.max(0, Math.floor(targetTokens * 0.8) - headTokens);
  const tailUnits = [];
  let tailTokens = 0;
  for (let k = units.length - 1; k >= 0; k -= 1) {
    const unitToks = units[k].reduce((s, i) => s + msgTokensOf(msgs[i]), 0);
    if (tailUnits.length && tailTokens + unitToks > tailBudget) break;
    tailUnits.push(units[k]);
    tailTokens += unitToks;
  }
  tailUnits.reverse();
  // Pin the two most recent image-bearing units (screenshots the model may
  // still analyze); older images are dropped but marked in the digest.
  const forced = [];
  for (let k = units.length - 1; k >= 0 && forced.length < 2; k -= 1) {
    if (units[k].some((i) => countImages([msgs[i]]) > 0)) forced.push(units[k]);
  }
  if (forced.length) {
    const seen = new Set();
    const merged = [];
    for (const u of [...tailUnits, ...forced].sort((a, b) => a[0] - b[0])) {
      const key = u.join(",");
      if (!seen.has(key)) { seen.add(key); merged.push(u); }
    }
    tailUnits.length = 0;
    tailUnits.push(...merged);
  }
  const tailIdx = tailUnits.flat();
  const tailSet = new Set(tailIdx);
  const dropped = msgs.filter((_, i) => !headIdx.has(i) && !tailSet.has(i));
  if (!dropped.length) {
    // All messages are in the head (system + first user). Truncate head
    // message content as last resort to try to fit the target.
    for (const msg of [...head].sort((a, b) => -((a?.content || "").length - (b?.content || "").length))) {
      if (typeof msg.content === "string" && msg.content.length > 1200) {
        msg.content = `${msg.content.slice(0, 800)}\n…[truncated by gateway context lifecycle to fit provider limits]…\n${msg.content.slice(-400)}`;
        const _estAfter = estimateTokens({ messages: msgs, tools });
        if (_estAfter <= targetTokens) return { messages: msgs, after: _estAfter, before: estBefore, dropped: 0, digest: "" };
      }
    }
    return null;
  }
  const droppedTokens = dropped.reduce((s, m) => s + msgTokensOf(m), 0);
  const digestBudget = Math.min(4800, Math.max(700, Math.floor(targetTokens * 0.35 * 3.5)));
  const digest = buildDigest(dropped, droppedTokens, digestBudget);
  const digestMsg = { role: "user", content: digest };
  let newMessages = [...head, digestMsg, ...tailIdx.map((i) => msgs[i])];
  let estAfter = estimateTokens({ messages: newMessages, tools });
  if (estAfter > targetTokens) {
    for (const msg of newMessages) {
      if (head.includes(msg)) continue;
      if (typeof msg.content === "string" && msg.content.length > 1200) {
        msg.content = `${msg.content.slice(0, 800)}\n…[truncated by gateway context lifecycle to fit provider limits]…\n${msg.content.slice(-400)}`;
        estAfter = estimateTokens({ messages: newMessages, tools });
        if (estAfter <= targetTokens) break;
      }
    }
  }
  if (estAfter >= estBefore) return null;
  return { messages: newMessages, after: estAfter, before: estBefore, dropped: dropped.length, digest: digest.slice(0, 400) };
}

async function conversationKey(messages) {
  const parts = [];
  for (const m of messages || []) if (m?.role === "system") parts.push(msgTextOf(m));
  const firstUser = (messages || []).find((m) => m?.role === "user");
  if (firstUser) parts.push(msgTextOf(firstUser));
  const hash = await sha256Hex(parts.join("\n"));
  return hash.slice(0, 32);
}

async function persistCheckpoint(env, convKey, model, before, after, digest) {
  if (!env?.SUPABASE_URL || !subrequestBudgetOk()) return;
  const nowIso = new Date().toISOString();
  try {
    const existing = await sbSelect(env, "ai_context_checkpoints", {
      select: "id,tokens_before,tokens_after,summary_digest",
      filters: { conv_key: `eq.${convKey}`, model_id: `eq.${encodeURIComponent(model.id)}` },
      limit: 1,
    }).catch(() => []);
    if (existing.length
      && existing[0].tokens_before === before
      && existing[0].tokens_after === after
      && existing[0].summary_digest === String(digest || "").slice(0, 4000)) {
      return; // identical history (e.g. client retry): checkpoint already current
    }
    if (existing.length) {
      track(sbPatchQuiet(env, "ai_context_checkpoints", existing[0].id, {
        tokens_before: before, tokens_after: after, summary_digest: String(digest || "").slice(0, 4000), updated_at: nowIso,
      }));
    } else {
      track(sbInsert(env, "ai_context_checkpoints", {
        id: crypto.randomUUID(), conv_key: convKey, model_id: model.id,
        provider_key: model.provider_key || "", tokens_before: before, tokens_after: after,
        summary_digest: String(digest || "").slice(0, 4000), created_at: nowIso, updated_at: nowIso,
      }).catch(() => {}));
    }
  } catch { /* checkpointing is advisory */ }
}

async function maybeCompactPayload(env, payload, model) {
  const est = estimateTokens(payload);
  // Safety-net compaction only: skip entirely when the request fits the
  // tightest hard budget (fresh-project TPM, or context window minus max
  // output headroom). Native client compaction is preferred; measured
  // compaction CPU is ~100ms at 850K history, so admission — not CPU —
  // is the reason to compact. Target 80% of current estimate.
  const ctxRaw = positiveInt(model?.context_window);
  const maxOut = positiveInt(model?.max_output_tokens) || 0;
  const ctxHeadroom = ctxRaw && ctxRaw > maxOut ? ctxRaw - maxOut : ctxRaw;
  const budgetVals = [modelTpmHint(model), ctxHeadroom].filter((v) => v != null);
  if (!budgetVals.length) return { payload, estTokens: est, compacted: false };
  const budget = Math.min(...budgetVals);
  if (est <= budget) return { payload, estTokens: est, compacted: false };
  const res = compactMessages(payload.messages || [], payload.tools, budget);
  if (!res) return { payload, estTokens: est, compacted: false };
  const newPayload = { ...payload, messages: res.messages };
  try {
    console.log(JSON.stringify({ event: "context_compaction", model: model.provider_model_id, before: est, after: res.after, dropped: res.dropped }));
  } catch { /* noop */ }
  const convKey = await conversationKey(payload.messages || []).catch(() => "");
  if (convKey) track(persistCheckpoint(env, convKey, model, est, res.after, res.digest).catch(() => {}));
  return { payload: newPayload, estTokens: res.after, compacted: true };
}

// In-isolate in-flight token reservations: admission adds estimated tokens
// for the request duration so concurrent turns in the same isolate don't
// all pile onto one key's minute budget. Entries expire after 5 minutes.
const inFlightTokens = new Map();
function inFlightKey(credId, modelId) { return `${credId}:${modelId}`; }
function addInFlight(credId, modelId, tokens) {
  if (!(tokens > 0)) return;
  const k = inFlightKey(credId, modelId);
  const cur = inFlightTokens.get(k);
  inFlightTokens.set(k, { tokens: (cur?.tokens || 0) + tokens, expiresAt: Date.now() + 300000 });
}
function releaseInFlight(credId, modelId, tokens) {
  if (!(tokens > 0)) return;
  const k = inFlightKey(credId, modelId);
  const cur = inFlightTokens.get(k);
  if (!cur) return;
  const left = cur.tokens - tokens;
  if (left <= 0) inFlightTokens.delete(k);
  else inFlightTokens.set(k, { tokens: left, expiresAt: cur.expiresAt });
}
function inFlightFor(credId, modelId) {
  const k = inFlightKey(credId, modelId);
  const cur = inFlightTokens.get(k);
  if (!cur) return 0;
  if (cur.expiresAt < Date.now()) { inFlightTokens.delete(k); return 0; }
  return cur.tokens;
}

// In-isolate in-flight REQUEST counts for concurrency_limit enforcement
// (parity with Python's DB active_concurrency, configured rows only).
// Effective active = max(DB snapshot, this isolate's count) — the DB
// snapshot already includes this isolate's patched increments once they
// land, so max() avoids double-counting while still seeing other
// instances' increments. Patches are best-effort like other counters.
const inFlightRequests = new Map();
function addInFlightRequest(credId, modelId) {
  const k = inFlightKey(credId, modelId);
  const cur = inFlightRequests.get(k);
  inFlightRequests.set(k, { count: (cur?.count || 0) + 1, expiresAt: Date.now() + 300000 });
}
function releaseInFlightRequest(credId, modelId) {
  const k = inFlightKey(credId, modelId);
  const cur = inFlightRequests.get(k);
  if (!cur) return;
  const left = cur.count - 1;
  if (left <= 0) inFlightRequests.delete(k);
  else inFlightRequests.set(k, { count: left, expiresAt: cur.expiresAt });
}
function inFlightRequestsFor(credId, modelId) {
  const k = inFlightKey(credId, modelId);
  const cur = inFlightRequests.get(k);
  if (!cur) return 0;
  if (cur.expiresAt < Date.now()) { inFlightRequests.delete(k); return 0; }
  return cur.count;
}

function positiveInt(v) {
  const n = parseInt(String(v ?? ""), 10);
  return Number.isFinite(n) && n > 0 ? n : null;
}

// Observed free-tier TPM for Hydrogen from Google's own 429 quotaId
// (generate_content_free_tier_input_token_count = 250000/min/project),
// used only when the catalog row carries no explicit tpm_limit.
function modelTpmHint(model) {
  const configured = model ? positiveInt(model.tpm_limit) : null;
  if (configured != null) return configured;
  const id = cleanModelId(model?.provider_model_id || "").toLowerCase();
  return id.includes("hydrogen") ? 250000 : null;
}

// Reserve one request against the (credential, model) pair. Returns
// { ok, reason, waitMs }. RPM/RPD increments are provisional (atomic admission)
// and are rolled back by settleReservation() when the provider attempt fails,
// so only successful requests are counted. RPM/TPM/concurrency exhaustion is
// waited out on the SAME key; only RPD exhaustion (or a disabled pair) returns
// a reason that causes key rotation.
async function reserveQuota(env, credential, model, quotaMap = null, estimatedTokens = 0) {
  const est = Math.max(0, Math.floor(estimatedTokens || 0));
  const fail = (reason, waitMs = 0) => ({
    ok: false,
    reason,
    waitMs: Math.max(0, Math.floor(Number(waitMs) || 0)),
  });
  try {
    // quotaMap (credential_id -> row for this model, fetched once per
    // executeWithRotation call) avoids a REST round trip per rotation round;
    // the row is mutated locally and persisted fire-and-forget.
    let row = quotaMap ? quotaMap.get(credential.id) : undefined;
    if (!quotaMap) {
      const rows = await sbSelect(env, "ai_credential_model_quotas", {
        select: "id,rpm_limit,rpd_limit,rpm_usage,rpd_usage,rpm_window_start,rpd_window_start,enabled,advisory",
        filters: { credential_id: `eq.${encodeURIComponent(credential.id)}`, model_id: `eq.${encodeURIComponent(model.id)}` },
        limit: 1,
      }).catch(() => []);
      row = rows[0];
    }
    const now = Date.now();
    const nowIso = new Date(now).toISOString();

    if (row && !row.advisory) {
      if (!row.enabled) return fail("disabled");
      const u = windowUsage(row, now);
      if (row.rpm_limit != null && u.rpmUsage >= row.rpm_limit) {
        const resetAt = row.rpm_window_start ? new Date(row.rpm_window_start).getTime() + 60000 : now;
        return fail("rpm", Math.max(0, resetAt - now));
      }
      if (row.rpd_limit != null && u.rpdUsage >= row.rpd_limit) {
        const resetAt = row.rpd_window_start ? new Date(row.rpd_window_start).getTime() + 86400000 : now;
        return fail("rpd", Math.max(0, resetAt - now));
      }
      const effTpm = positiveInt(row.tpm_limit);
      if (effTpm != null && u.tpmUsage + u.tpmReserved + est > effTpm) {
        const resetAt = row.tpm_window_start ? new Date(row.tpm_window_start).getTime() + 60000 : now;
        return fail("tpm", Math.max(0, resetAt - now));
      }
      const concLimit = positiveInt(row.concurrency_limit);
      const effectiveActive = Math.max(row.active_concurrency || 0, inFlightRequestsFor(credential.id, model.id));
      if (concLimit != null && effectiveActive >= concLimit) return fail("concurrency", 250);
      const patch = { updated_at: nowIso };
      if (concLimit != null || row.active_concurrency != null) {
        row.active_concurrency = (row.active_concurrency || 0) + 1;
        patch.active_concurrency = row.active_concurrency;
      }
      if (row.rpm_limit != null) {
        row.rpm_usage = u.rpmReset ? 1 : u.rpmUsage + 1;
        if (u.rpmReset) row.rpm_window_start = nowIso;
        patch.rpm_usage = row.rpm_usage;
        if (u.rpmReset) patch.rpm_window_start = nowIso;
      }
      if (row.rpd_limit != null) {
        row.rpd_usage = u.rpdReset ? 1 : u.rpdUsage + 1;
        if (u.rpdReset) row.rpd_window_start = nowIso;
        patch.rpd_usage = row.rpd_usage;
        if (u.rpdReset) patch.rpd_window_start = nowIso;
      }
      if (est > 0) {
        if (u.tpmReset) {
          row.tpm_window_start = nowIso;
          row.tpm_usage = 0;
          row.tpm_reserved = est;
        } else {
          row.tpm_reserved = (row.tpm_reserved || 0) + est;
        }
        patch.tpm_reserved = row.tpm_reserved;
        patch.tpm_usage = row.tpm_usage || 0;
        if (u.tpmReset) patch.tpm_window_start = nowIso;
      }
      row.updated_at = nowIso;
      if (subrequestBudgetOk()) track(sbPatchQuiet(env, "ai_credential_model_quotas", row.id, patch));
      addInFlight(credential.id, model.id, est);
      if (patch.active_concurrency != null) addInFlightRequest(credential.id, model.id);
      return { ok: true, reason: "", waitMs: 0 };
    }

    // Advisory hint tracking: never reject (token budget only scores
    // preference in pickCredentialFromRows for advisory rows).
    const rpmHint = positiveInt(model.rpm_limit);
    const rpdHint = positiveInt(model.rpd_limit);
    const tpmHint = modelTpmHint(model);
    if (rpmHint == null && rpdHint == null && tpmHint == null && est <= 0) {
      return { ok: true, reason: "", waitMs: 0 };
    }
    if (!row) {
      const newId = crypto.randomUUID();
      if (quotaMap) {
        quotaMap.set(credential.id, {
          id: newId,
          credential_id: credential.id,
          rpm_limit: rpmHint,
          rpd_limit: rpdHint,
          tpm_limit: tpmHint,
          rpm_usage: rpmHint != null ? 1 : 0,
          rpd_usage: rpdHint != null ? 1 : 0,
          tpm_usage: 0,
          tpm_reserved: est,
          rpm_window_start: rpmHint != null ? nowIso : null,
          rpd_window_start: rpdHint != null ? nowIso : null,
          tpm_window_start: est > 0 ? nowIso : null,
          enabled: true,
          advisory: true,
        });
      }
      addInFlight(credential.id, model.id, est);
      if (subrequestBudgetOk()) track(sbInsert(env, "ai_credential_model_quotas", {
        id: newId,
        project_id: DEFAULT_PROJECT,
        provider_key: credential.provider_key,
        credential_id: credential.id,
        model_id: model.id,
        rpm_limit: rpmHint,
        rpd_limit: rpdHint,
        tpm_limit: tpmHint,
        tpm_reserved: est,
        tpm_window_start: est > 0 ? nowIso : null,
        rpm_usage: rpmHint != null ? 1 : 0,
        rpd_usage: rpdHint != null ? 1 : 0,
        rpm_window_start: rpmHint != null ? nowIso : null,
        rpd_window_start: rpdHint != null ? nowIso : null,
        enabled: true,
        advisory: true,
        created_at: nowIso,
        updated_at: nowIso,
      }).catch((e) => console.error("quota insert failed", e?.message || e)));
      return { ok: true, reason: "", waitMs: 0 };
    }
    const u = windowUsage(row, now);
    row.advisory = true;
    row.enabled = true;
    row.rpm_limit = rpmHint;
    row.rpd_limit = rpdHint;
    if (row.tpm_limit == null && tpmHint != null) row.tpm_limit = tpmHint;
    const patch = { updated_at: nowIso, advisory: true, enabled: true, rpm_limit: rpmHint, rpd_limit: rpdHint };
    if (tpmHint != null) patch.tpm_limit = tpmHint;
    if (rpmHint != null) {
      row.rpm_usage = u.rpmUsage + 1;
      if (u.rpmReset) row.rpm_window_start = nowIso;
      patch.rpm_usage = row.rpm_usage;
      if (u.rpmReset) patch.rpm_window_start = nowIso;
    }
    if (rpdHint != null) {
      row.rpd_usage = u.rpdUsage + 1;
      if (u.rpdReset) row.rpd_window_start = nowIso;
      patch.rpd_usage = row.rpd_usage;
      if (u.rpdReset) patch.rpd_window_start = nowIso;
    }
    if (est > 0) {
      if (u.tpmReset) {
        row.tpm_window_start = nowIso;
        row.tpm_usage = 0;
        row.tpm_reserved = est;
      } else {
        row.tpm_reserved = (row.tpm_reserved || 0) + est;
      }
      patch.tpm_reserved = row.tpm_reserved;
      patch.tpm_usage = row.tpm_usage || 0;
      if (u.tpmReset) patch.tpm_window_start = nowIso;
    }
    row.updated_at = nowIso;
    if (subrequestBudgetOk()) track(sbPatchQuiet(env, "ai_credential_model_quotas", row.id, patch));
    addInFlight(credential.id, model.id, est);
    return { ok: true, reason: "", waitMs: 0 };
  } catch (err) {
    console.error("reserveQuota failed (allowing request)", err?.message || err);
    return { ok: true, reason: "", waitMs: 0 };
  }
}

// Settle a token/request reservation exactly once per attempted credential.
// Success converts reserved -> actual TPM usage and keeps the RPM/RPD
// increments; failure releases the TPM reservation, decrements concurrency and
// rolls back the provisional RPM/RPD increments so only successful requests
// count toward successful RPM/RPD budgets.
function settleReservation(env, credential, model, quotaMap, est, actualTokens, headersObj = null, succeeded = true) {
  releaseInFlight(credential.id, model.id, est);
  releaseInFlightRequest(credential.id, model.id);
  if (!quotaMap) return;
  const row = quotaMap.get(credential.id);
  if (!row) return;
  const now = Date.now();
  const nowIso = new Date(now).toISOString();
  const patch = { updated_at: nowIso };
  if (row.active_concurrency != null) {
    row.active_concurrency = Math.max(0, row.active_concurrency - 1);
    patch.active_concurrency = row.active_concurrency;
  }
  const u = windowUsage(row, now);
  if (!succeeded) {
    if (row.rpm_limit != null && !u.rpmReset && (row.rpm_usage || 0) > 0) {
      row.rpm_usage = Math.max(0, (row.rpm_usage || 0) - 1);
      patch.rpm_usage = row.rpm_usage;
    }
    if (row.rpd_limit != null && !u.rpdReset && (row.rpd_usage || 0) > 0) {
      row.rpd_usage = Math.max(0, (row.rpd_usage || 0) - 1);
      patch.rpd_usage = row.rpd_usage;
    }
  }
  if (est > 0) {
    if (u.tpmReset) {
      row.tpm_window_start = nowIso;
      row.tpm_usage = 0;
      row.tpm_reserved = 0;
    }
    row.tpm_reserved = Math.max(0, (row.tpm_reserved || 0) - est);
    if (succeeded && actualTokens != null) {
      row.tpm_usage = (row.tpm_usage || 0) + Math.max(0, Math.floor(actualTokens));
    }
    patch.tpm_reserved = row.tpm_reserved;
    patch.tpm_usage = row.tpm_usage || 0;
    patch.tpm_window_start = row.tpm_window_start;
  }
  // Provider-advertised limits from response headers (mirrors Python
  // reconcile_quota): stored for visibility, and in automatic mode they
  // fill still-unknown limits only — operator-configured values win.
  const parsedHeaders = parseRateLimitHeaders(headersObj, model?.provider_key);
  if (Object.keys(parsedHeaders).length) {
    row.header_limits_json = JSON.stringify(parsedHeaders);
    patch.header_limits_json = row.header_limits_json;
    if (row.quota_mode === "automatic") {
      for (const field of ["rpm_limit", "rpd_limit", "tpm_limit"]) {
        if (parsedHeaders[field] != null && row[field] == null) {
          row[field] = parsedHeaders[field];
          patch[field] = parsedHeaders[field];
        }
      }
    }
  }
  row.updated_at = nowIso;
  if (row.id && subrequestBudgetOk()) {
    track(sbPatchQuiet(env, "ai_credential_model_quotas", row.id, patch));
  }
}

// ── Project-level quota (Google AI Studio project) ────────────────────────
// All credentials from the same Google project share one budget. This reserves
// project-level RPM/RPD/TPM atomically via Supabase so no Worker instance can
// dispatch through an exhausted project.

async function reserveProjectQuota(env, providerProjectId, modelId, estimatedTokens = 0) {
  const est = Math.max(0, Math.floor(estimatedTokens || 0));
  const okResult = () => ({ ok: true, reason: "", retryAtMs: null });
  try {
    // Fetch the project-level quota row. Supabase REST doesn't support FOR
    // UPDATE, so we rely on the single-row uniqueness and the fact that
    // reservation increments are small and idempotent-ish.
    const rows = await sbSelect(env, "ai_project_model_quota", {
      select: "id,project_id,provider_project_id,provider_key,model_id,project_rpm_limit,project_rpd_limit,project_tpm_limit,project_rpm_usage,project_rpd_usage,project_tpm_usage,project_tpm_reserved,project_rpm_window_start,project_rpd_window_start,project_tpm_window_start,project_quota_exhausted_at,project_quota_reset_at,enabled,advisory",
      filters: {
        provider_project_id: `eq.${encodeURIComponent(providerProjectId)}`,
        model_id: `eq.${encodeURIComponent(modelId)}`,
      },
      limit: 1,
    }).catch(() => []);
    const row = rows[0];
    if (!row || !row.enabled || row.advisory) return okResult();

    const now = Date.now();
    const nowIso = new Date(now).toISOString();

    // Parse windows.
    const rpmStart = row.project_rpm_window_start ? new Date(row.project_rpm_window_start).getTime() : null;
    const rpdStart = row.project_rpd_window_start ? new Date(row.project_rpd_window_start).getTime() : null;
    const tpmStart = row.project_tpm_window_start ? new Date(row.project_tpm_window_start).getTime() : null;
    const rpmExpired = rpmStart == null || now - rpmStart >= 60000;
    const rpdExpired = rpdStart == null || now - rpdStart >= 86400000;
    const tpmExpired = tpmStart == null || now - tpmStart >= 60000;
    const rpmUsage = rpmExpired ? 0 : (row.project_rpm_usage || 0);
    const rpdUsage = rpdExpired ? 0 : (row.project_rpd_usage || 0);
    const tpmUsage = tpmExpired ? 0 : (row.project_tpm_usage || 0);
    const tpmReserved = tpmExpired ? 0 : (row.project_tpm_reserved || 0);

    const fail = (reason, retryAtMs) => {
      const safeRetryAt = Math.max(now + 1000, Number(retryAtMs) || now + 60000);
      const patch = {
        updated_at: nowIso,
        project_quota_exhausted_at: nowIso,
        project_quota_reset_at: new Date(safeRetryAt).toISOString(),
      };
      if (subrequestBudgetOk()) track(sbPatchQuiet(env, "ai_project_model_quota", row.id, patch));
      return { ok: false, reason, retryAtMs: safeRetryAt };
    };

    // If the project is currently marked exhausted, check whether the reset
    // window has passed. If not, reject immediately with the blocking reason.
    if (
      row.project_quota_exhausted_at &&
      row.project_quota_reset_at &&
      now < new Date(row.project_quota_reset_at).getTime()
    ) {
      let reason = "exhausted";
      if (row.project_rpd_limit != null && !rpdExpired && rpdUsage >= row.project_rpd_limit) {
        reason = "rpd";
      } else if (row.project_rpm_limit != null && !rpmExpired && rpmUsage >= row.project_rpm_limit) {
        reason = "rpm";
      } else if (row.project_tpm_limit != null && !tpmExpired && (tpmUsage + tpmReserved + est) > row.project_tpm_limit) {
        reason = "tpm";
      }
      return {
        ok: false,
        reason,
        retryAtMs: new Date(row.project_quota_reset_at).getTime(),
      };
    }

    // Check limits. Recovery points at the actual window end rather than a
    // fresh full window from now, so clients get an accurate Retry-After.
    if (row.project_rpm_limit != null && rpmUsage >= row.project_rpm_limit) {
      const retryAtMs = !rpmExpired && rpmStart != null ? rpmStart + 60000 : now + 60000;
      return fail("rpm", retryAtMs);
    }
    if (row.project_rpd_limit != null && rpdUsage >= row.project_rpd_limit) {
      const retryAtMs = !rpdExpired && rpdStart != null ? rpdStart + 86400000 : now + 86400000;
      return fail("rpd", retryAtMs);
    }
    if (row.project_tpm_limit != null && (tpmUsage + tpmReserved + est) > row.project_tpm_limit) {
      const retryAtMs = !tpmExpired && tpmStart != null ? tpmStart + 60000 : now + 60000;
      return fail("tpm", retryAtMs);
    }

    const patch = { updated_at: nowIso };

    // Reserve budget.
    if (row.project_rpm_limit != null) {
      if (rpmExpired) { row.project_rpm_window_start = nowIso; row.project_rpm_usage = 1; }
      else { row.project_rpm_usage = rpmUsage + 1; }
      patch.project_rpm_window_start = row.project_rpm_window_start;
      patch.project_rpm_usage = row.project_rpm_usage;
    }
    if (row.project_rpd_limit != null) {
      if (rpdExpired) { row.project_rpd_window_start = nowIso; row.project_rpd_usage = 1; }
      else { row.project_rpd_usage = rpdUsage + 1; }
      patch.project_rpd_window_start = row.project_rpd_window_start;
      patch.project_rpd_usage = row.project_rpd_usage;
    }
    if (row.project_tpm_limit != null) {
      if (tpmExpired) { row.project_tpm_window_start = nowIso; row.project_tpm_usage = 0; row.project_tpm_reserved = est; }
      else { row.project_tpm_usage = tpmUsage; row.project_tpm_reserved = tpmReserved + est; }
      patch.project_tpm_window_start = row.project_tpm_window_start;
      patch.project_tpm_usage = row.project_tpm_usage;
      patch.project_tpm_reserved = row.project_tpm_reserved;
    }
    // Clear exhaustion flag.
    patch.project_quota_exhausted_at = null;
    patch.project_quota_reset_at = null;

    if (subrequestBudgetOk()) {
      track(sbPatchQuiet(env, "ai_project_model_quota", row.id, patch));
    }
    return okResult();
  } catch (err) {
    console.error("reserveProjectQuota failed (allowing request)", err?.message || err);
    return okResult(); // fail open
  }
}

async function reconcileProjectQuota(
  env,
  providerProjectId,
  modelId,
  reservedTokens,
  actualTokens,
  succeeded = true,
  _rateLimited = false,
) {
  const est = Math.max(0, Math.floor(reservedTokens || 0));
  try {
    const rows = await sbSelect(env, "ai_project_model_quota", {
      select: "id,project_rpm_limit,project_rpd_limit,project_tpm_limit,project_rpm_usage,project_rpd_usage,project_tpm_usage,project_tpm_reserved,project_rpm_window_start,project_rpd_window_start,project_tpm_window_start",
      filters: {
        provider_project_id: `eq.${encodeURIComponent(providerProjectId)}`,
        model_id: `eq.${encodeURIComponent(modelId)}`,
      },
      limit: 1,
    }).catch(() => []);
    const row = rows[0];
    if (!row) return;
    const now = Date.now();
    const nowIso = new Date(now).toISOString();
    const rpmStart = row.project_rpm_window_start ? new Date(row.project_rpm_window_start).getTime() : null;
    const rpdStart = row.project_rpd_window_start ? new Date(row.project_rpd_window_start).getTime() : null;
    const tpmStart = row.project_tpm_window_start ? new Date(row.project_tpm_window_start).getTime() : null;
    const rpmExpired = rpmStart == null || now - rpmStart >= 60000;
    const rpdExpired = rpdStart == null || now - rpdStart >= 86400000;
    const tpmExpired = tpmStart == null || now - tpmStart >= 60000;
    const patch = { updated_at: nowIso };

    if (tpmExpired) {
      patch.project_tpm_window_start = nowIso;
      patch.project_tpm_usage = 0;
      patch.project_tpm_reserved = 0;
    } else {
      if (row.project_tpm_reserved != null) {
        patch.project_tpm_reserved = Math.max(0, (row.project_tpm_reserved || 0) - est);
      }
      if (actualTokens != null && actualTokens > 0) {
        if (!row.project_tpm_window_start) patch.project_tpm_window_start = nowIso;
        patch.project_tpm_usage = (row.project_tpm_usage || 0) + Math.max(0, Math.floor(actualTokens));
      }
    }
    if (tpmExpired && actualTokens != null && actualTokens > 0) {
      patch.project_tpm_usage = Math.max(0, Math.floor(actualTokens));
    }

    if (!succeeded) {
      if (row.project_rpm_limit != null && !rpmExpired) {
        patch.project_rpm_usage = Math.max(0, (row.project_rpm_usage || 0) - 1);
      }
      if (row.project_rpd_limit != null && !rpdExpired) {
        patch.project_rpd_usage = Math.max(0, (row.project_rpd_usage || 0) - 1);
      }
    }
    if (subrequestBudgetOk()) {
      track(sbPatchQuiet(env, "ai_project_model_quota", row.id, patch));
    }
  } catch (err) {
    console.error("reconcileProjectQuota failed", err?.message || err);
  }
}

function pickCredentialFromRows(rows, rotation, exclude, model, usageMap, estimatedTokens = 0) {
  const now = Date.now();
  const available = [];
  for (const row of rows || []) {
    if (exclude.has(row.id)) continue;
    if (!credentialAvailable(row, now)) continue;
    available.push(row);
  }
  if (!available.length) return null;

  const never = -Infinity;
  const timeOf = (v) => (v ? new Date(v).getTime() : never);
  const orderKey = (row) => {
    // Sticky selection: keep using the same key (most-recently-used first)
    // until its RPD successful budget is exhausted. Only a health-ranked
    // rotation mode prefers a healthy key over a degraded one.
    if (rotation === "health_based") {
      const rank = { healthy: 0, degraded: 1, rate_limited: 1, quota_exhausted: 1 };
      return [(rank[row.status] ?? 2), -timeOf(row.last_used_at), timeOf(row.created_at)];
    }
    return [-timeOf(row.last_used_at), timeOf(row.created_at)];
  };
  const cmpKey = (a, b) => {
    for (let i = 0; i < a.length; i += 1) {
      if (a[i] < b[i]) return -1;
      if (a[i] > b[i]) return 1;
    }
    return 0;
  };

  let hasBudget = null;
  const rpdHint = model ? positiveInt(model.rpd_limit) : null;
  if (model && usageMap && rpdHint != null) {
    hasBudget = (row) => {
      const entry = usageMap.get(row.id);
      const configured = entry && !entry.advisory;
      const rpdLimit = configured ? entry.rpd_limit : rpdHint;
      const u = entry ? windowUsage(entry, now) : { rpdUsage: 0 };
      const rpdUsage = entry ? u.rpdUsage : 0;
      return rpdLimit == null || rpdUsage < rpdLimit;
    };
  }

  available.sort((a, b) => {
    if (hasBudget) {
      const ba = hasBudget(a) ? 0 : 1;
      const bb = hasBudget(b) ? 0 : 1;
      if (ba !== bb) return ba - bb;
    }
    return cmpKey(orderKey(a), orderKey(b));
  });
  return available[0];
}

function noteCredentialUsed(env, credential) {
  credential.last_used_at = new Date().toISOString();
  credential.request_count = (credential.request_count || 0) + 1;
  if (subrequestBudgetOk()) {
    track(sbPatchQuiet(env, "ai_provider_credentials", credential.id, {
      last_used_at: credential.last_used_at,
      request_count: credential.request_count,
    }));
  }
}

async function selectCredential(env, providerKey, rotation, exclude, model, estimatedTokens = 0, providerProjectId = null) {
  const rpmHintEarly = model ? positiveInt(model.rpm_limit) : null;
  const rpdHintEarly = model ? positiveInt(model.rpd_limit) : null;
  const tpmHintEarly = modelTpmHint(model);
  const needUsage = model && (rpmHintEarly != null || rpdHintEarly != null || tpmHintEarly != null || estimatedTokens > 0);
  const rowsPromise = listCredentialsCached(env, providerKey, providerProjectId);
  const usagePromise = needUsage
    ? quotaRowsForModelCached(env, model.id)
    : Promise.resolve(null);
  const rows = await rowsPromise;
  const usageMap = needUsage ? (await usagePromise) : null;
  const chosen = pickCredentialFromRows(rows, rotation, exclude, model, usageMap, estimatedTokens);
  if (chosen) noteCredentialUsed(env, chosen);
  return chosen;
}

function markSuccess(env, credential) {
  const nowIso = new Date().toISOString();
  // Keep the in-memory/cached credential coherent immediately: a success
  // clears cooldown/rate-limit state for later selections in this isolate.
  const successCount = (credential.success_count || 0) + 1;
  Object.assign(credential, {
    status: "healthy",
    consecutive_failures: 0,
    failure_count: credential.failure_count || 0,
    last_error: null,
    cooldown_until: null,
    unavailable_reason: "",
    quota_reset_at: null,
    success_count: successCount,
    last_success_at: nowIso,
  });
  // Fire-and-forget (tracked via waitUntil): clients must not wait on a
  // bookkeeping write after generation/stream-open has already succeeded.
  if (overSubrequestBudget(36)) return;
  track(sbPatchQuiet(env, "ai_provider_credentials", credential.id, {
    status: "healthy",
    consecutive_failures: 0,
    last_error: null,
    cooldown_until: null,
    unavailable_reason: "",
    quota_reset_at: null,
    success_count: successCount,
    last_success_at: nowIso,
  }));
}

// ── Quota classification (mirrors app/ai/quota.py) ───────────────────────────
const RE_CREDIT = /credit|billing|bill\b|balance|insufficient|spend|payment|quota.*(exceeded|reached).*(billing|credit|spend)|exceeded.*spend|out of (credit|funds)|funds/i;
const RE_MONTHLY = /month|\bmonthly\b|per[- ]month|usage.*cycle|billing cycle/i;
const RE_DAILY = /\bdaily\b|per[- ]day|per[- ]24[- ]hours?|\b24[- ]hour\b|\bday\b.*(limit|quota|requests|tokens)|requests today/i;
const RE_ACCOUNT = /organization|\borg\b|\baccount\b|workspace|team|owner|company|project[- ]wide|all projects|across projects|shared project quota/i;
const RE_TPM = /\btoken|\btpm\b|tokens per minute|rate limit.*token/i;
const RE_OVERLOAD = /overload|overloaded|capacity|busy|try again later|high demand|traffic/i;

function nextUtcMidnightMs(now = Date.now()) {
  const d = new Date(now);
  return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() + 1);
}
function nextUtcMonthMs(now = Date.now()) {
  const d = new Date(now);
  return Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 1);
}

function classifyError(error) {
  const status = error.statusCode;
  const raw = String(error.message || "").replace(/([a-z0-9])([A-Z])/g, "$1 $2");
  const message = raw.replace(/[_./-]+/g, " ");
  const now = Date.now();

  if (status === 401 || status === 403 || error.code === "invalid_credential") {
    return { category: "invalid", scope: "key", retryable: false, rotate: true, status: "invalid", pauseMs: null, resetAt: null };
  }
  // Billing/payment required: the key cannot pay right now, but rotation is
  // reserved for successful RPD exhaustion (and invalid keys), so keep the
  // key healthy and surface the provider response.
  if (status === 402) {
    return { category: "credits", scope: "key", retryable: false, rotate: false, status: "healthy", pauseMs: null, resetAt: null };
  }
  if ([400, 404, 413, 422].includes(status) || ["invalid_request", "capability_unsupported"].includes(error.code)) {
    return { category: "permanent", scope: "key", retryable: false, rotate: false, status: "healthy", pauseMs: null, resetAt: null };
  }
  if (status === 429) {
    const waitMsFromRetryAfter = (floorSeconds, ceilingSeconds) => {
      let seconds = floorSeconds;
      if (error.retryAfter != null && error.retryAfter > 0) seconds = Math.max(seconds, error.retryAfter);
      return Math.min(Math.max(seconds, 0), ceilingSeconds) * 1000;
    };
    let category; let resetAt = null;
    if (RE_CREDIT.test(message)) {
      category = "credits";
    } else if (RE_MONTHLY.test(message)) {
      category = "monthly";
      resetAt = new Date(nextUtcMonthMs(now)).toISOString();
    } else if (RE_DAILY.test(message)) {
      category = "daily";
      const resetMs = error.retryAfter != null && error.retryAfter > 0 ? now + error.retryAfter * 1000 : now + 86400000;
      resetAt = new Date(resetMs).toISOString();
    } else if (RE_TPM.test(message)) {
      category = "tpm";
      resetAt = new Date(now + waitMsFromRetryAfter(1, 60)).toISOString();
    } else {
      category = "rpm";
      resetAt = new Date(now + waitMsFromRetryAfter(1, 60)).toISOString();
    }
    if (RE_ACCOUNT.test(message)) {
      return {
        category: "account", scope: "account", retryable: true, rotate: false,
        status: "healthy", pauseMs: null, resetAt: new Date(now + 60000).toISOString(),
      };
    }
    const isDaily = category === "daily";
    const pauseMs = isDaily && resetAt != null
      ? Math.max(1000, new Date(resetAt).getTime() - now)
      : null;
    // RPM/TPM/credits/monthly throttles wait on the same key and never park
    // it. Only provider-confirmed daily (RPD) exhaustion rotates.
    return {
      category, scope: "key", retryable: true,
      rotate: isDaily,
      status: isDaily ? "quota_exhausted" : "healthy",
      pauseMs, resetAt,
    };
  }
  if (status === 408 || error.code === "timeout") {
    return { category: "timeout", scope: "key", retryable: true, rotate: false, status: "healthy", pauseMs: null, resetAt: null };
  }
  if (status === 503 || status === 529 || (RE_OVERLOAD.test(message) && status != null && status >= 500)) {
    return { category: "overload", scope: "key", retryable: true, rotate: false, status: "healthy", pauseMs: null, resetAt: null };
  }
  if (status != null && status >= 500) {
    return { category: "server", scope: "key", retryable: true, rotate: false, status: "healthy", pauseMs: null, resetAt: null };
  }
  if (["provider_unavailable", "network_error"].includes(error.code) || status == null) {
    return { category: "network", scope: "key", retryable: true, rotate: false, status: "healthy", pauseMs: null, resetAt: null };
  }
  return { category: "unknown", scope: "key", retryable: !!error.retryable, rotate: false, status: "degraded", pauseMs: 30000, resetAt: null };
}

async function applyFailure(env, credential, decision, error, model, _parkHinted = false) {
  if (["rpm", "tpm", "daily", "monthly"].includes(decision.category)) {
    lastQuota429At = Date.now();
  }
  const failures = (credential.consecutive_failures || 0) + 1;
  const patch = {
    failure_count: (credential.failure_count || 0) + 1,
    consecutive_failures: failures,
    last_error: String(error.message || "").slice(0, 500),
    unavailable_reason: decision.category,
    quota_reset_at: decision.resetAt,
  };
  if (decision.category === "invalid") {
    // Invalid keys are never auto-healed: they stay out of rotation until an
    // administrator re-validates them.
    patch.status = "invalid";
    patch.cooldown_until = null;
  } else if (decision.rotate && decision.pauseMs != null) {
    // Only an explicit rotation trigger (daily/RPD exhaustion) parks the key.
    patch.status = decision.status;
    patch.cooldown_until = new Date(Date.now() + decision.pauseMs).toISOString();
  } else {
    // RPM/TPM throttles and temporary traffic/overload/server/network errors
    // keep the same key healthy and are retried/waited in place.
    patch.status = "healthy";
    patch.cooldown_until = null;
  }
  // Keep the in-memory copy current for subsequent rotation rounds, then
  // persist without blocking the next attempt (tracked via waitUntil).
  Object.assign(credential, {
    consecutive_failures: failures,
    failure_count: patch.failure_count,
    status: patch.status,
    cooldown_until: patch.cooldown_until,
    unavailable_reason: patch.unavailable_reason,
    quota_reset_at: patch.quota_reset_at,
    last_error: patch.last_error,
  });
  if (subrequestBudgetOk()) track(sbPatchQuiet(env, "ai_provider_credentials", credential.id, patch));
  if (subrequestBudgetOk()) track(sbInsert(env, "ai_error_logs", {
    id: crypto.randomUUID(),
    project_id: DEFAULT_PROJECT,
    instance_id: null,
    provider_key: credential.provider_key || "",
    credential_id: credential.id,
    model_id: model?.id || null,
    stage: "execution",
    code: error.code || "unknown",
    message: String(error.message || "").slice(0, 1000),
    status_code: error.statusCode ?? null,
    occurrences: 1,
    created_at: new Date().toISOString(),
    updated_at: new Date().toISOString(),
  }).catch(() => {}));
}

// ── Upstream HTTP helpers ────────────────────────────────────────────────────
function retryAfterSeconds(value) {
  if (!value) return null;
  const secs = parseInt(String(value).trim(), 10);
  if (Number.isFinite(secs)) return secs;
  const when = Date.parse(String(value));
  if (!Number.isNaN(when)) return Math.max(0, Math.round((when - Date.now()) / 1000));
  return null;
}

function retryAfterMsSeconds(value) {
  if (value == null || value === "") return null;
  const ms = parseFloat(String(value).trim());
  return Number.isFinite(ms) ? Math.max(0, ms / 1000) : null;
}

function headerRetryAfter(headers) {
  // OpenAI/Azure documented precedence: retry-after-ms, then Retry-After.
  return retryAfterMsSeconds(headers.get("retry-after-ms")) ?? retryAfterSeconds(headers.get("retry-after"));
}

function pickRateLimitHeaders(headers) {
  const out = {};
  try {
    headers?.forEach?.((v, k) => {
      const key = String(k).toLowerCase();
      if (key.includes("ratelimit") || key === "retry-after" || key === "retry-after-ms") out[key] = String(v);
    });
  } catch { /* noop */ }
  return out;
}

function parseRateLimitHeaders(headers, providerKey = "") {
  // Mirrors app/ai/limits.py parse_rate_limit_headers (incl. Groq's
  // requests-header meaning RPD, Mistral req-minute, Fireworks
  // prompt-TPM and Anthropic input-token fallbacks).
  if (!headers || typeof headers !== "object") return {};
  const lower = {};
  for (const [k, v] of Object.entries(headers)) lower[String(k).toLowerCase()] = String(v).trim();
  const positive = (key) => {
    const n = parseInt(lower[key] || "", 10);
    return Number.isFinite(n) && n > 0 ? n : null;
  };
  const out = {};
  const requestsTarget = String(providerKey || "").toLowerCase() === "groq" ? "rpd_limit" : "rpm_limit";
  for (const key of ["x-ratelimit-limit-requests", "anthropic-ratelimit-requests-limit", "x-ratelimit-limit-requests-per-minute", "x-ratelimit-limit-req-minute"]) {
    const val = positive(key);
    if (val != null) { out[requestsTarget] = val; break; }
  }
  for (const key of ["x-ratelimit-limit-tokens", "anthropic-ratelimit-tokens-limit", "x-ratelimit-limit-tokens-per-minute", "anthropic-ratelimit-input-tokens-limit", "x-ratelimit-limit-tokens-prompt"]) {
    const val = positive(key);
    if (val != null) { out.tpm_limit = val; break; }
  }
  if (out.rpd_limit == null) {
    for (const key of ["x-ratelimit-limit-requests-day", "x-ratelimit-limit-rpd"]) {
      const val = positive(key);
      if (val != null) { out.rpd_limit = val; break; }
    }
  }
  return out;
}

async function responseError(resp) {
  let detail = "";
  let retryHint = null;
  try {
    const payload = JSON.parse(await resp.clone().text());
    if (payload && typeof payload === "object") {
      const errObj = payload.error;
      if (errObj && typeof errObj === "object") {
        detail = String(errObj.message || "");
        const structured = {};
        for (const k of ["status", "code", "details"]) if (errObj[k] != null) structured[k] = errObj[k];
        if (Object.keys(structured).length) detail = `${detail} ${JSON.stringify(structured)}`.trim();
        // Gemini puts the authoritative wait in a RetryInfo detail
        // (retryDelay "42s") rather than a Retry-After header.
        for (const det of errObj.details || []) {
          if (det && String(det["@type"] || "").includes("RetryInfo") && det.retryDelay) {
            const m = String(det.retryDelay).match(/^(\d+(?:\.\d+)?)s$/);
            if (m) retryHint = parseFloat(m[1]);
            break;
          }
        }
      } else if (typeof errObj === "string") detail = errObj;
      detail = detail || String(payload.message || "");
    }
  } catch { /* body may not be JSON */ }
  const message = detail || `HTTP ${resp.status}`;
  const status = resp.status;
  if (status === 401 || status === 403) {
    return new ProviderError(`Invalid or unauthorized API key: ${message}`, { code: "invalid_credential", statusCode: status });
  }
  if (status === 429) {
    const headerRetry = headerRetryAfter(resp.headers);
    return new ProviderError(`Rate limited: ${message}`, { code: "rate_limited", statusCode: status, retryable: true, retryAfter: headerRetry != null ? headerRetry : retryHint });
  }
  if (status === 408 || status >= 500) {
    return new ProviderError(`Provider unavailable: ${message}`, { code: "provider_unavailable", statusCode: status, retryable: true, retryAfter: headerRetryAfter(resp.headers) });
  }
  return new ProviderError(`Provider rejected the request: ${message}`, { code: "invalid_request", statusCode: status });
}

async function fetchUpstream(spec, apiKey, url, bodyObj, { extraHeaders = {}, timeoutMs = DEFAULT_TIMEOUT_MS, stream = false, signal: externalSignal = null } = {}) {
  bumpSubrequests();
  const controller = new AbortController();
  const onExternalAbort = () => controller.abort();
  if (externalSignal) {
    if (externalSignal.aborted) controller.abort();
    else externalSignal.addEventListener("abort", onExternalAbort, { once: true });
  }
  // Streaming opens wait for upstream headers, which thinking models (Gemini)
  // delay until the first chunk is ready — legitimately minutes. A 90s total
  // abort there churns keys and fails requests that would have succeeded.
  const effectiveTimeoutMs = stream ? Math.max(timeoutMs, 600000) : timeoutMs;
  const timer = setTimeout(() => controller.abort(), effectiveTimeoutMs);
  let resp;
  try {
    resp = await fetch(url, {
      method: "POST",
      headers: {
        ...authHeaders(spec, apiKey),
        ...extraHeaders,
        "content-type": "application/json",
        accept: stream ? "text/event-stream" : "application/json",
        "user-agent": "AgentMesh-AI/1.0",
      },
      body: JSON.stringify(bodyObj),
      signal: controller.signal,
    });
  } catch (err) {
    clearTimeout(timer);
    if (externalSignal) externalSignal.removeEventListener("abort", onExternalAbort);
    if (externalSignal?.aborted) {
      throw new ProviderError(`${spec.name || "Provider"} request cancelled by client disconnect.`, { code: "client_disconnected", retryable: false });
    }
    if (err?.name === "TimeoutError" || err?.name === "AbortError") {
      throw new ProviderError(`${spec.name || "Provider"} request timed out.`, { code: "timeout", retryable: true });
    }
    throw new ProviderError(`${spec.name || "Provider"} request failed: ${err?.name || "network error"}`, { code: "provider_unavailable", retryable: true });
  }
  if (externalSignal) externalSignal.removeEventListener("abort", onExternalAbort);
  if (!stream) clearTimeout(timer);
  else clearTimeout(timer); // headers arrived; body streaming is bounded by the client/provider
  if (resp.status >= 400) {
    const err = await responseError(resp);
    throw err;
  }
  return resp;
}

function mapUsageOpenAI(usage) {
  if (!usage || typeof usage !== "object") return { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 };
  const prompt = usage.prompt_tokens ?? usage.input_tokens ?? usage.promptTokenCount ?? 0;
  const completion = usage.completion_tokens ?? usage.output_tokens ?? usage.candidatesTokenCount ?? 0;
  const total = usage.total_tokens ?? usage.totalTokenCount ?? (parseInt(prompt, 10) || 0) + (parseInt(completion, 10) || 0);
  const mapped = {
    prompt_tokens: parseInt(prompt, 10) || 0,
    completion_tokens: parseInt(completion, 10) || 0,
    total_tokens: parseInt(total, 10) || 0,
  };
  // Only present when the provider actually reported it (null = unknown,
  // 0 = reported zero) so cache telemetry can distinguish the two.
  const cached = usage.cachedContentTokenCount ?? usage.cached_tokens ?? usage.cache_read_input_tokens;
  if (cached != null) mapped.cached_tokens = parseInt(cached, 10) || 0;
  return mapped;
}

function textOf(value) {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) {
    return value
      .map((b) => (typeof b === "string" ? b : (b && typeof b.text === "string" ? b.text : "")))
      .filter(Boolean)
      .join("\n");
  }
  return "";
}

function textOfMessages(messages) {
  const parts = [];
  for (const m of messages || []) {
    const content = m?.content;
    if (typeof content === "string") parts.push(content);
    else if (Array.isArray(content)) {
      for (const p of content) if (p && typeof p.text === "string") parts.push(p.text);
    }
  }
  return parts.join("\n");
}

// ── Internal payload builders (openai-facing) ────────────────────────────────
function openaiMessages(messages, prompt, system) {
  let msgs = Array.isArray(messages) && messages.length ? messages : (prompt ? [{ role: "user", content: prompt }] : []);
  const result = [];
  for (const message of msgs) {
    if (!message || typeof message !== "object") continue;
    const role = String(message.role || "user");
    const content = message.content;
    if (typeof content === "string") {
      const entry = { role, content };
      for (const k of ["tool_calls", "tool_call_id", "name"]) if (message[k] !== undefined) entry[k] = message[k];
      result.push(entry);
      continue;
    }
    if (!Array.isArray(content)) {
      result.push({ role, content: String(content ?? "") });
      continue;
    }
    const converted = [];
    for (const part of content) {
      if (!part || typeof part !== "object") continue;
      const kind = String(part.type || "text");
      if (kind === "tool_result") {
        if (converted.length) { result.push({ role, content: converted.splice(0) }); }
        result.push({ role: "tool", tool_call_id: String(part.tool_use_id || ""), content: textOf(part.content) });
      } else if (kind === "text") {
        converted.push({ type: "text", text: String(part.text || "") });
      } else if (kind === "image") {
        const mime = String(part.mime || "image/png");
        converted.push({ type: "image_url", image_url: { url: `data:${mime};base64,${part.data || ""}` } });
      } else if (kind === "audio") {
        const mime = String(part.mime || "audio/wav");
        converted.push({ type: "input_audio", input_audio: { data: part.data || "", format: mime.split("/").pop().replace("mpeg", "mp3") } });
      }
    }
    const entry = { role, content: converted };
    for (const k of ["tool_calls", "tool_call_id", "name"]) if (message[k] !== undefined) entry[k] = message[k];
    if (entry.content.length || Object.keys(entry).length > 2 || !result.length) result.push(entry);
  }
  if (system && !result.some((m) => m.role === "system")) {
    result.unshift({ role: "system", content: String(system) });
  }
  return result;
}

function normalizeMaxTokens(body, spec) {
  const field = spec?.max_tokens_field || "";
  if (!field || !body || typeof body !== "object") return body;
  const other = field === "max_completion_tokens" ? "max_tokens" : "max_completion_tokens";
  // Rename only a lone wrong spelling; both present = forward verbatim.
  if (other in body && !(field in body)) {
    body[field] = body[other];
    delete body[other];
  }
  return body;
}

function openaiChatUpstreamBody(spec, modelRow, payload) {
  const body = { model: cleanModelId(modelRow.provider_model_id), messages: openaiMessages(payload.messages, payload.prompt || "", payload.system) };
  for (const [k, v] of Object.entries(payload.options || {})) if (v !== undefined && v !== null) body[k] = v;
  if (Array.isArray(payload.tools) && payload.tools.length) body.tools = payload.tools;
  body.stream = false;
  return normalizeMaxTokens(body, spec);
}

// ── Gemini translation (ports _gemini_* in adapters.py) ─────────────────────
const GEMINI_HANDLED_OPTION_KEYS = new Set([
  "generationConfig", "thinkingConfig", "thinking_level", "reasoning_effort", "thinking_summaries",
  "response_schema", "responseSchema", "response_format", "systemInstruction", "messages", "prompt",
  "stream", "tools", "model", "stop_sequences", "thinking", "_protocol", "stream_options", "tool_choice",
]);
const GEMINI_UNSUPPORTED_SCHEMA_KEYS = new Set([
  "$schema", "$id", "$ref", "$comment", "$defs", "definitions", "additionalProperties", "additionalItems",
  "unevaluatedProperties", "patternProperties", "dependencies", "dependentSchemas", "contains",
  "exclusiveMinimum", "exclusiveMaximum", "const", "if", "then", "else", "uniqueItems", "multipleOf",
  "readOnly", "writeOnly", "deprecated", "examples", "contentEncoding", "contentMediaType", "discriminator", "xml", "externalDocs",
]);

function geminiToolSchema(schema) {
  if (Array.isArray(schema)) return schema.map(geminiToolSchema);
  if (!schema || typeof schema !== "object") return schema;
  const cleaned = {};
  for (const [k, v] of Object.entries(schema)) {
    if (!GEMINI_UNSUPPORTED_SCHEMA_KEYS.has(k)) cleaned[k] = geminiToolSchema(v);
  }
  return cleaned;
}

function anthropicThinkingLevel(options) {
  const output = options?.output_config;
  const effort = output && typeof output === "object" ? output.effort : null;
  if (typeof effort === "string" && effort.trim()) return effort.trim().toUpperCase();
  const thinking = options?.thinking;
  if (thinking && typeof thinking === "object" && thinking.type === "enabled") {
    const budget = thinking.budget_tokens;
    if (typeof budget === "number" && budget > 0) return budget >= 8000 ? "HIGH" : budget >= 3000 ? "MEDIUM" : "LOW";
    return "MEDIUM";
  }
  return null;
}

function parseCapabilities(value) {
  // capabilities_json is normally a JSON array string, but tolerate every
  // shape it has been stored in (already-parsed arrays, {cap: state}
  // objects, plain comma lists) so capability-driven defaults never
  // silently miss because of serialization drift.
  if (Array.isArray(value)) return value.map(String);
  if (value && typeof value === "object") return Object.keys(value);
  if (typeof value === "string" && value.trim()) {
    try {
      const parsed = JSON.parse(value);
      if (Array.isArray(parsed)) return parsed.map(String);
      if (parsed && typeof parsed === "object") return Object.keys(parsed);
    } catch { /* fall through to comma list */ }
    return value.split(",").map((s) => s.trim()).filter(Boolean);
  }
  return [];
}

function supportsGeminiThinking(capabilities) {
  const keys = new Set(parseCapabilities(capabilities));
  return keys.has("text.reasoning") || keys.has("language.adaptive_thinking");
}

function geminiGenerationConfig(options, modelId = "", capabilities = []) {
  const opts = options || {};
  const simple = {
    temperature: "temperature", topP: "topP", top_p: "topP", topK: "topK", top_k: "topK",
    candidateCount: "candidateCount", maxOutputTokens: "maxOutputTokens", max_tokens: "maxOutputTokens",
    max_completion_tokens: "maxOutputTokens", includeThoughts: "thinkingConfig.includeThoughts",
  };
  const handled = new Set([...GEMINI_HANDLED_OPTION_KEYS, ...Object.keys(simple)]);
  const config = {};
  for (const [k, v] of Object.entries(opts)) if (!handled.has(k) && v != null) config[k] = v;
  for (const [key, target] of Object.entries(simple)) {
    if (opts[key] !== undefined && opts[key] !== null) {
      if (target.startsWith("thinkingConfig.")) {
        config.thinkingConfig = { ...(config.thinkingConfig || {}), [target.split(".")[1]]: opts[key] };
      } else {
        config[target] = opts[key];
      }
    }
  }
  const stop = opts.stop_sequences;
  if (Array.isArray(stop) && stop.length) config.stopSequences = stop.map(String);

  const thinking = { ...(config.thinkingConfig || {}) };
  const effort = opts.thinking_level || opts.reasoning_effort || anthropicThinkingLevel(opts);
  if (typeof effort === "string" && effort.trim()) thinking.thinkingLevel = effort.trim().toUpperCase();
  if (typeof opts.thinking_summaries === "string") thinking.includeThoughts = opts.thinking_summaries.trim().toLowerCase() === "auto";
  else if (opts.thinking && typeof opts.thinking === "object" && opts.thinking.type === "enabled") thinking.includeThoughts ??= true;
  if (opts.thinkingConfig && typeof opts.thinkingConfig === "object") Object.assign(thinking, opts.thinkingConfig);
  // Default thinking level MEDIUM for thinking-capable models when the client
  // did not specify one: Gemini defaults to HIGH, whose silent pre-output
  // reasoning (often minutes) trips coding-agent stream watchdogs into
  // reconnect loops. Google recommends MEDIUM for interactive coding;
  // explicit client effort always wins above. Capability-driven: applies only
  // when the model advertises text.reasoning / language.adaptive_thinking,
  // never inferred from the model name.
  if (!thinking.thinkingLevel && supportsGeminiThinking(capabilities)) {
    thinking.thinkingLevel = "MEDIUM";
  }
  // Default thought summaries ON for thinking-capable models: Gemini otherwise
  // spends minutes silently reasoning at the default HIGH thinking level while
  // the client shows a frozen spinner. Summaries stream as reasoning content /
  // reasoning events without changing the level itself. Explicit client
  // settings above still win.
  if (thinking.includeThoughts === undefined && supportsGeminiThinking(capabilities)) {
    thinking.includeThoughts = true;
  }
  if (Object.keys(thinking).length) config.thinkingConfig = thinking;

  let schema = opts.response_schema ?? opts.responseSchema ?? null;
  const fmt = opts.response_format;
  if (schema == null && fmt && typeof fmt === "object" && (fmt.type === "json_object" || fmt.type === "json_schema")) {
    config.responseMimeType = "application/json";
    const js = fmt.json_schema;
    if (js && typeof js === "object") schema = js.schema ?? js.json_schema ?? null;
  }
  if (schema != null) config.responseSchema = schema;
  if (opts.generationConfig && typeof opts.generationConfig === "object") Object.assign(config, opts.generationConfig);
  return config;
}

// Gemini function names must start with a letter/underscore and contain only
// alphanumerics, underscores, dots and dashes (Codex/MCP names often violate
// this with slashes, spaces or leading digits, which Gemini rejects with a
// 400). Sanitize deterministically for the upstream call and map the original
// names back into client-facing tool calls.
function fnv1aHex(str) {
  let h = 0x811c9dc5;
  const s = String(str);
  for (let i = 0; i < s.length; i += 1) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 0x01000193) >>> 0;
  }
  return h.toString(16).padStart(8, "0");
}

function sanitizeGeminiToolName(name) {
  let n = String(name ?? "").trim().replace(/[^A-Za-z0-9_.\-]/g, "_");
  if (!n) n = "tool";
  if (!/^[A-Za-z_]/.test(n)) n = `_${n}`;
  if (n.length > 64) n = `${n.slice(0, 55)}_${fnv1aHex(String(name ?? ""))}`;
  return n;
}

function geminiToolNameMaps(tools) {
  const forward = new Map();
  const reverse = new Map();
  const used = new Set();
  for (const tool of Array.isArray(tools) ? tools : []) {
    if (!tool || typeof tool !== "object") continue;
    const fn = tool.function && typeof tool.function === "object" ? tool.function : tool;
    const original = String(fn.name || "");
    if (!original || forward.has(original)) continue;
    const sanitized = sanitizeGeminiToolName(original);
    let candidate = sanitized;
    let i = 2;
    while (used.has(candidate)) {
      const suffix = `_${i}`;
      candidate = sanitized.slice(0, Math.max(0, 64 - suffix.length)) + suffix;
      i += 1;
    }
    used.add(candidate);
    forward.set(original, candidate);
    reverse.set(candidate, original);
  }
  return { forward, reverse };
}

function geminiSafeName(name, maps) {
  const key = String(name || "");
  if (maps?.forward?.has(key)) return maps.forward.get(key);
  return sanitizeGeminiToolName(key);
}

function restoreGeminiToolName(name, reverse) {
  const key = String(name || "");
  return reverse?.get ? (reverse.get(key) || key) : key;
}

function geminiTools(tools, maps) {
  const declarations = [];
  for (const tool of Array.isArray(tools) ? tools : []) {
    if (!tool || typeof tool !== "object") continue;
    const fn = tool.function && typeof tool.function === "object" ? tool.function : tool;
    declarations.push({
      name: geminiSafeName(fn.name || "", maps),
      description: String(fn.description || ""),
      parameters: geminiToolSchema(fn.parameters || fn.input_schema || {}),
    });
  }
  return declarations.length ? [{ function_declarations: declarations }] : [];
}

function extractInlineMedia(part) {
  if (!part || typeof part !== "object") return null;
  const kind = String(part.type || "");
  if (["image", "audio", "video"].includes(kind) && typeof part.data === "string" && part.data) {
    return { mime_type: String(part.mime || "application/octet-stream"), data: part.data };
  }
  if (kind === "image" && part.source && typeof part.source === "object" && part.source.type === "base64" && typeof part.source.data === "string") {
    return { mime_type: String(part.source.media_type || "image/png"), data: part.source.data };
  }
  if (kind === "image_url" || kind === "input_image") {
    const rawUrl = typeof part.image_url === "string" ? part.image_url : part.image_url?.url;
    if (typeof rawUrl === "string" && rawUrl.startsWith("data:")) {
      const match = rawUrl.match(/^data:([^;,]+)?(?:;base64)?,([\s\S]+)$/);
      if (match && match[2]) {
        return { mime_type: match[1] || "image/png", data: match[2] };
      }
    }
  }
  return null;
}

function geminiParts(payload) {
  const parts = [];
  for (const line of textOfMessages(payload.messages || []).split("\n")) {
    if (line.trim()) parts.push({ text: line });
  }
  for (const message of payload.messages || []) {
    const content = message?.content;
    if (!Array.isArray(content)) continue;
    for (const part of content) {
      const media = extractInlineMedia(part);
      if (media) parts.push({ inline_data: media });
    }
  }
  if (!parts.length && payload.prompt) parts.push({ text: String(payload.prompt) });
  return parts;
}

// Server-side thought-signature vault: some clients (Codex with fallback
// model metadata) drop reasoning items from replayed history, losing the
// signature Gemini requires on functionCall parts. Keyed by call ID,
// registered whenever a Gemini signature is first seen, consulted on replay.
const signatureVault = new Map();
function registerGeminiSignature(callId, signature) {
  if (!callId || !signature) return;
  if (signatureVault.size > 1000) signatureVault.clear();
  signatureVault.set(String(callId), String(signature));
  // Durable copy in KV so later turns landing on a different isolate still
  // find the signature (in-isolate memory alone is best-effort).
  const env = requestContext.getStore()?.env;
  if (env?.SIGVAULT) {
    track(env.SIGVAULT.put(String(callId), String(signature), { expirationTtl: 86400 }).catch(() => {}));
  }
  // Durable Postgres copy (strongly consistent): survives isolate/KV
  // propagation gaps that otherwise lose signatures on later turns.
  if (env?.SUPABASE_URL && subrequestBudgetOk()) {
    track(sbInsert(env, "ai_thought_signatures", {
      call_id: String(callId),
      signature: String(signature),
      provider_key: "gemini",
      created_at: new Date().toISOString(),
    }).catch(() => {}));
  }
}
function geminiSignatureFor(callId) {
  return callId ? signatureVault.get(String(callId)) : undefined;
}

async function primeSignatureVault(payload) {
  const env = requestContext.getStore()?.env;
  if (!env?.SIGVAULT) return;
  const ids = new Set();
  for (const m of payload?.messages || []) {
    for (const c of m?.tool_calls || []) if (c?.id) ids.add(String(c.id));
    if (Array.isArray(m?.content)) {
      for (const p of m.content) {
        if (p?.type === "tool_result" && p.tool_use_id) ids.add(String(p.tool_use_id));
      }
    }
    if (m?.role === "tool" && m?.tool_call_id) ids.add(String(m.tool_call_id));
  }
  const missing = [...ids].filter((id) => !signatureVault.has(id));
  await Promise.all(missing.map(async (id) => {
    try {
      const v = await env.SIGVAULT.get(id);
      if (v) signatureVault.set(id, v);
    } catch { /* noop */ }
  }));
  // Strongly-consistent fallback: durable Postgres vault.
  const stillMissing = [...ids].filter(
    (id) => !signatureVault.has(id) && /^[A-Za-z0-9_\-]+$/.test(id),
  );
  if (stillMissing.length && env?.SUPABASE_URL && subrequestBudgetOk()) {
    try {
      const rows = await sbSelect(env, "ai_thought_signatures", {
        select: "call_id,signature",
        filters: { call_id: `in.(${stillMissing.map((id) => `"${id}"`).join(",")})` },
        limit: 100,
      });
      for (const row of rows || []) signatureVault.set(row.call_id, row.signature);
    } catch { /* noop */ }
  }
}

function geminiContents(payload, maps) {
  const messages = payload.messages || [];
  const toolNames = {};
  const toolSignatures = {};
  for (const message of messages) {
    if (!message || typeof message !== "object") continue;
    for (const call of message.tool_calls || []) {
      if (!call || typeof call !== "object") continue;
      const fn = call.function && typeof call.function === "object" ? call.function : call;
      const callId = String(call.id || "");
      if (callId && fn.name) {
        toolNames[callId] = geminiSafeName(fn.name, maps);
        const sig = call.thought_signature || geminiSignatureFor(callId);
        if (sig) toolSignatures[callId] = String(sig);
      }
    }
  }
  const simple = messages.length <= 1 && !messages.some((m) => m && (m.tool_calls || m.role === "tool"));
  if (simple) return [{ role: "user", parts: geminiParts(payload) }];

  const contents = [];
  for (const message of messages) {
    if (!message || typeof message !== "object") continue;
    const role = message.role === "assistant" || message.role === "model" ? "model" : "user";
    const parts = [];
    const addText = (text) => { for (const line of String(text).split("\n")) if (line.trim()) parts.push({ text: line }); };
    const content = message.content;
    if (typeof content === "string") {
      if (message.role !== "tool") addText(content);
    } else if (Array.isArray(content)) {
      for (const part of content) {
        if (!part || typeof part !== "object") continue;
        const kind = String(part.type || "text");
        if (kind === "text" && typeof part.text === "string") addText(part.text);
        else if (extractInlineMedia(part)) {
          parts.push({ inline_data: extractInlineMedia(part) });
        } else if (kind === "tool_result") {
          const toolUseId = String(part.tool_use_id || "");
          const response = { result: textOf(part.content) || JSON.stringify(part.content ?? {}) };
          if (part.is_error) response.error = true;
          const resultPart = { functionResponse: { name: part.name ? geminiSafeName(part.name, maps) : (toolNames[toolUseId] || ""), response } };
          if (toolUseId && toolSignatures[toolUseId]) resultPart.thoughtSignature = toolSignatures[toolUseId];
          parts.push(resultPart);
          if (Array.isArray(part.content)) {
            for (const sub of part.content) {
              const subMedia = extractInlineMedia(sub);
              if (subMedia) parts.push({ inline_data: subMedia });
            }
          }
        }
      }
    }
    for (const call of message.tool_calls || []) {
      if (!call || typeof call !== "object") continue;
      const fn = call.function && typeof call.function === "object" ? call.function : call;
      let args = {};
      try { args = JSON.parse(String(fn.arguments || "{}")); } catch { args = {}; }
      const callPart = { functionCall: { name: geminiSafeName(fn.name || "", maps), args: args && typeof args === "object" ? args : {} } };
      const callSig = call.thought_signature || toolSignatures[String(call.id || "")] || geminiSignatureFor(call.id || "");
      if (callSig) callPart.thoughtSignature = String(callSig);
      parts.push(callPart);
    }
    if (message.role === "tool") {
      const toolCallId = String(message.tool_call_id || "");
      const resultPart = {
        functionResponse: {
          name: message.name ? geminiSafeName(message.name, maps) : (toolNames[toolCallId] || ""),
          response: { result: typeof content === "string" ? content : JSON.stringify(content ?? {}) },
        },
      };
      if (toolCallId && toolSignatures[toolCallId]) resultPart.thoughtSignature = toolSignatures[toolCallId];
      parts.push(resultPart);
    }
    if (parts.length) contents.push({ role, parts });
  }
  if (!contents.length && payload.prompt) contents.push({ role: "user", parts: [{ text: String(payload.prompt) }] });
  return contents;
}

function geminiToolConfig(options, maps) {
  const tc = (options || {}).tool_choice;
  if (tc == null) return null;
  let mode = null;
  let allowed = null;
  if (typeof tc === "string") {
    mode = { auto: "AUTO", none: "NONE", required: "ANY" }[tc] || null;
  } else if (typeof tc === "object") {
    if (tc.type === "function" && tc.name) { mode = "ANY"; allowed = [geminiSafeName(String(tc.name), maps)]; }
    else if (tc.type === "none") mode = "NONE";
    else if (tc.type === "required") mode = "ANY";
    else if (tc.type === "auto") mode = "AUTO";
  }
  if (!mode) return null;
  const cfg = { mode };
  if (allowed) cfg.allowedFunctionNames = allowed;
  return { functionCallingConfig: cfg };
}

// Coding agents read the operator's own repos; Google's default MEDIUM
// safety threshold false-positives on ordinary code. BLOCK_ONLY_HIGH keeps
// the severe blocks while letting normal development through. Explicit
// client safetySettings always win.
const GEMINI_SAFETY_DEFAULT = [
  "HARM_CATEGORY_HARASSMENT",
  "HARM_CATEGORY_HATE_SPEECH",
  "HARM_CATEGORY_SEXUALLY_EXPLICIT",
  "HARM_CATEGORY_DANGEROUS_CONTENT",
  "HARM_CATEGORY_CIVIC_INTEGRITY",
].map((category) => ({ category, threshold: "BLOCK_ONLY_HIGH" }));

function geminiChatBody(payload, modelId = "") {
  const maps = geminiToolNameMaps(payload.tools);
  // Internal only (never sent upstream): lets response parsing restore the
  // client's original tool names from Gemini's sanitized declarations.
  payload._geminiToolNameMap = maps.reverse;
  const body = { contents: geminiContents(payload, maps) };
  // Capability-driven thinking defaults: keyed off the serving model's
  // advertised capabilities, never the model name.
  const generationConfig = geminiGenerationConfig(payload.options || {}, modelId, payload._geminiCapabilities);
  if (Object.keys(generationConfig).length) body.generationConfig = generationConfig;
  const systemInstruction = (payload.options || {}).systemInstruction ?? payload.system;
  if (typeof systemInstruction === "string" && systemInstruction) body.systemInstruction = { parts: [{ text: systemInstruction }] };
  else if (systemInstruction && typeof systemInstruction === "object") body.systemInstruction = systemInstruction;
  const tools = geminiTools(payload.tools, maps);
  if (tools.length) body.tools = tools;
  const toolConfig = geminiToolConfig(payload.options || {}, maps);
  if (toolConfig) body.toolConfig = toolConfig;
  const clientSafety = (payload.options || {}).safetySettings;
  body.safetySettings = Array.isArray(clientSafety) && clientSafety.length
    ? clientSafety
    : GEMINI_SAFETY_DEFAULT;
  return body;
}

// ── Anthropic translation (ports _anthropic_* + anthropic_compat) ────────────
function anthropicContent(payload) {
  // Internal messages → Anthropic blocks, preserving tool use/results.
  const merged = [];
  const push = (role, block) => {
    const last = merged[merged.length - 1];
    if (last && last.role === role) last.content.push(block);
    else merged.push({ role, content: [block] });
  };
  const messages = payload.messages || [];
  for (const message of messages) {
    if (!message || typeof message !== "object") continue;
    const role = message.role === "assistant" ? "assistant" : "user";
    const content = message.content;
    if (typeof content === "string") {
      if (content) push(role, { type: "text", text: content });
    } else if (Array.isArray(content)) {
      for (const part of content) {
        if (!part || typeof part !== "object") continue;
        if (part.type === "text" && typeof part.text === "string") push(role, { type: "text", text: part.text });
        else if (part.type === "image") push(role, { type: "image", source: { type: "base64", media_type: String(part.mime || "image/png"), data: String(part.data || "") } });
        else if (part.type === "tool_result") push("user", { type: "tool_result", tool_use_id: String(part.tool_use_id || ""), content: textOf(part.content) });
      }
    }
    for (const call of message.tool_calls || []) {
      if (!call || typeof call !== "object") continue;
      const fn = call.function && typeof call.function === "object" ? call.function : call;
      let input = {};
      try { input = typeof fn.arguments === "string" ? JSON.parse(fn.arguments || "{}") : (fn.arguments || fn.args || {}); } catch { input = {}; }
      push("assistant", { type: "tool_use", id: String(call.id || ""), name: String(fn.name || ""), input: input && typeof input === "object" ? input : {} });
    }
    if (message.role === "tool") {
      push("user", { type: "tool_result", tool_use_id: String(message.tool_call_id || ""), content: typeof content === "string" ? content : textOf(content) });
    }
  }
  if (!merged.length && payload.prompt) merged.push({ role: "user", content: [{ type: "text", text: String(payload.prompt) }] });
  return merged;
}

function anthropicChatBody(payload, modelId) {
  const options = payload.options || {};
  const body = {
    model: cleanModelId(modelId),
    max_tokens: parseInt(String(options.max_tokens || 1024), 10) || 1024,
    messages: anthropicContent(payload),
  };
  if (payload.system) body.system = String(payload.system);
  const handled = new Set(["max_tokens", "temperature", "messages", "model", "tools", "tool_choice"]);
  for (const [k, v] of Object.entries(options)) if (!handled.has(k) && v != null) body[k] = v;
  if (options.temperature != null) body.temperature = parseFloat(String(options.temperature));
  const tc = options.tool_choice;
  if (typeof tc === "string") {
    body.tool_choice = tc === "required" ? { type: "any" } : tc === "none" ? { type: "none" } : { type: "auto" };
  } else if (tc && typeof tc === "object") {
    if (tc.type === "function" && tc.name) body.tool_choice = { type: "tool", name: String(tc.name) };
    else if (["auto", "any", "none"].includes(tc.type)) body.tool_choice = { type: tc.type };
  }
  if (Array.isArray(payload.tools) && payload.tools.length) {
    body.tools = payload.tools.filter((t) => t && typeof t === "object").map((tool) => {
      const fn = tool.function && typeof tool.function === "object" ? tool.function : tool;
      return {
        name: String(fn.name || ""),
        description: String(fn.description || ""),
        input_schema: fn.parameters || fn.input_schema || { type: "object", properties: {} },
      };
    });
  }
  return body;
}

const CLAUDE_ONLY_KEYS = new Set(["context_management", "output_config", "metadata", "safeguards"]);

function anthropicPayload(body) {
  const messages = [];
  const system = textOf(body.system);
  for (const item of body.messages || []) {
    if (!item || typeof item !== "object") continue;
    const role = ["assistant", "system", "user"].includes(item.role) ? item.role : "user";
    const content = item.content;
    if (typeof content === "string") { messages.push({ role, content }); continue; }
    const textParts = [];
    const parts = [];
    const toolCalls = [];
    const pendingSignatures = [];
    for (const block of Array.isArray(content) ? content : []) {
      if (!block || typeof block !== "object") continue;
      const kind = String(block.type || "text");
      if (kind === "text" && typeof block.text === "string") textParts.push(block.text);
      else if (kind === "thinking" || kind === "redacted_thinking") {
        if (typeof block.signature === "string" && block.signature) pendingSignatures.push(block.signature);
      } else if (kind === "image") {
        const source = block.source && typeof block.source === "object" ? block.source : {};
        if (source.type === "base64" && typeof source.data === "string") {
          parts.push({ type: "image", mime: String(source.media_type || "image/png"), data: source.data });
        }
      } else if (kind === "tool_use") {
        const call = {
          id: String(block.id || ""),
          type: "function",
          function: { name: String(block.name || ""), arguments: JSON.stringify(block.input || {}) },
        };
        if (pendingSignatures.length) call.thought_signature = pendingSignatures.pop();
        toolCalls.push(call);
      } else if (kind === "tool_result") {
        parts.push({ type: "tool_result", tool_use_id: String(block.tool_use_id || ""), content: block.content });
      }
    }
    if (textParts.length) parts.unshift({ type: "text", text: textParts.join("\n") });
    const entry = { role, content: parts.length ? parts : "" };
    if (toolCalls.length) entry.tool_calls = toolCalls;
    messages.push(entry);
  }
  const options = {};
  for (const [k, v] of Object.entries(body || {})) {
    if (["model", "messages", "system", "tools", "stream"].includes(k) || CLAUDE_ONLY_KEYS.has(k)) continue;
    if (v != null) options[k] = v;
  }
  const output = body.output_config;
  if (output && typeof output === "object" && typeof output.effort === "string" && output.effort.trim()) {
    options.thinking_level = output.effort.trim().toUpperCase();
  }
  return { messages, prompt: "", system, options, stream: !!body.stream, tools: body.tools || [] };
}

function anthropicStopReason(finish, hasToolUse) {
  if (hasToolUse) return "tool_use";
  return { stop: "end_turn", length: "max_tokens", content_filter: "refusal", tool_calls: "tool_use", function_call: "tool_use", stop_sequence: "stop_sequence" }[String(finish || "")] || "end_turn";
}

function anthropicResponseObject(requestedModel, response) {
  const content = [];
  if (response.text) content.push({ type: "text", text: response.text });
  for (const call of response.tool_calls || []) {
    if (!call || typeof call !== "object") continue;
    // One thinking block per signed call, immediately before its tool_use:
    // parallel calls each carry their own Gemini thought signature, and
    // anthropicPayload reattaches them in order on replay.
    if (call.thought_signature) {
      content.push({ type: "thinking", thinking: "", signature: String(call.thought_signature) });
    }
    const fn = call.function && typeof call.function === "object" ? call.function : call;
    let args = {};
    const rawArgs = fn.arguments ?? JSON.stringify(fn.args || {});
    try { args = JSON.parse(String(rawArgs || "{}")); } catch { args = {}; }
    content.push({
      type: "tool_use",
      id: String(call.id || `toolu_${crypto.randomUUID().replace(/-/g, "").slice(0, 16)}`),
      name: String(fn.name || ""),
      input: args && typeof args === "object" ? args : {},
    });
  }
  if (!content.length) content.push({ type: "text", text: "" });
  const usage = mapUsageOpenAI(response.usage);
  return {
    id: `msg_${crypto.randomUUID().replace(/-/g, "").slice(0, 24)}`,
    type: "message",
    role: "assistant",
    model: requestedModel,
    content,
    stop_reason: anthropicStopReason(null, (response.tool_calls || []).length > 0),
    stop_sequence: null,
    usage: { input_tokens: usage.prompt_tokens, output_tokens: usage.completion_tokens },
  };
}

function anthropicErrorBody(status, message, code) {
  const types = { invalid_request_error: "invalid_request_error", authentication_error: "authentication_error", permission_error: "permission_error", rate_limit_error: "rate_limit_error", quota_exhausted: "rate_limit_error", overloaded_error: "overloaded_error", server_error: "api_error", upstream_error: "api_error" };
  let kind = types[code] || types[inferTypeFromCode(code)] || "api_error";
  if ([400, 404, 422].includes(status)) kind = "invalid_request_error";
  else if (status === 401) kind = "authentication_error";
  else if (status === 403) kind = "permission_error";
  else if (status === 429) kind = "rate_limit_error";
  else if (status === 503 || status === 529) kind = "overloaded_error";
  return { type: "error", error: { type: kind, message } };
}
function inferTypeFromCode(code) { return code; }

// ── Responses / Gemini-native internal conversion (ports protocols.py) ──────
function responsesToInternal(body) {
  const messages = [];
  const instructions = body.instructions;
  if (typeof instructions === "string" && instructions.trim()) messages.push({ role: "system", content: instructions });
  const rawInput = body.input;
  // Thought signatures ride Responses reasoning items as encrypted_content.
  // Queue them FIFO and attach each to the next function_call, mirroring how
  // anthropicPayload reattaches thinking-block signatures — this is what
  // keeps multi-turn Gemini tool use valid instead of dropping signatures.
  const pendingSignatures = [];
  if (typeof rawInput === "string" && rawInput.trim()) {
    messages.push({ role: "user", content: rawInput });
  } else if (Array.isArray(rawInput)) {
    for (const item of rawInput) {
      if (!item || typeof item !== "object") continue;
      const itemType = String(item.type || "");
      if (itemType === "reasoning") {
        const sig = item.encrypted_content || item.signature;
        if (typeof sig === "string" && sig) pendingSignatures.push(sig);
        continue;
      }
      if (itemType === "function_call") {
        const call = {
          id: String(item.call_id || item.id || ""),
          type: "function",
          function: {
            name: String(item.name || ""),
            arguments: typeof item.arguments === "string" ? item.arguments : JSON.stringify(item.arguments || {}),
          },
        };
        const pendingSig = (typeof item.encrypted_content === "string" && item.encrypted_content)
          || (pendingSignatures.length ? pendingSignatures.shift() : undefined)
          || geminiSignatureFor(call.id);
        if (pendingSig) call.thought_signature = pendingSig;
        messages.push({ role: "assistant", content: "", tool_calls: [call] });
        continue;
      }
      if (itemType === "function_call_output") {
        const out = item.output;
        messages.push({
          role: "tool",
          tool_call_id: String(item.call_id || ""),
          content: typeof out === "string" ? out : JSON.stringify(out ?? ""),
        });
        continue;
      }
      let role = item.role || "user";
      if (!["user", "assistant", "system", "tool"].includes(role)) role = "user";
      let content = item.content ?? "";
      if (Array.isArray(content)) {
        content = content
          .filter((b) => b && typeof b.text === "string")
          .map((b) => b.text)
          .join("\n");
      }
      messages.push({ role, content: String(content ?? "") });
    }
  }
  const options = {};
  for (const key of ["temperature", "top_p", "max_output_tokens", "max_tokens", "stop", "seed", "presence_penalty", "frequency_penalty", "tool_choice"]) {
    if (body[key] != null) options[key] = body[key];
  }
  if (body.previous_response_id) options.previous_response_id = String(body.previous_response_id);
  const reasoningOpt = body.reasoning && typeof body.reasoning === "object" ? body.reasoning : null;
  if (reasoningOpt && typeof reasoningOpt.effort === "string" && reasoningOpt.effort) {
    options.thinking_level = reasoningOpt.effort;
  }
  // Structured output: Responses text.format -> internal response_format,
  // which each provider adapter translates natively where supported.
  const textFormat = body.text && typeof body.text === "object" ? body.text.format : null;
  if (textFormat && typeof textFormat === "object" && textFormat.type && textFormat.type !== "text") {
    options.response_format = { ...textFormat };
  }
  const tools = Array.isArray(body.tools) ? body.tools : [];
  if (tools.length) options.tools = tools;
  return { messages, prompt: "", options, stream: !!body.stream, tools, _protocol: "openai_responses" };
}

function responsesFromInternal(response, model, responseId = null) {
  const output = [];
  const calls = (response.tool_calls || []).filter((c) => c && typeof c === "object");
  // Reasoning items first, one per Gemini thought signature, carried as
  // encrypted_content so clients that replay output items (Codex) return the
  // signature with the next request's function_call history.
  for (const call of calls) {
    if (call.thought_signature) {
      output.push({
        id: `rs_${crypto.randomUUID().replace(/-/g, "").slice(0, 24)}`,
        type: "reasoning",
        encrypted_content: String(call.thought_signature),
        summary: [],
      });
    }
  }
  // (function_call items below also carry the signature in
  // encrypted_content — Codex preserves that field on replay, unlike
  // reasoning items it may strip from older turns.)
  if (response.text) {
    output.push({
      type: "message",
      id: `msg_${crypto.randomUUID().replace(/-/g, "").slice(0, 24)}`,
      role: "assistant",
      status: "completed",
      content: [{ type: "output_text", text: response.text, annotations: [] }],
    });
  }
  for (const call of calls) {
    const fn = call.function && typeof call.function === "object" ? call.function : call;
    output.push({
      type: "function_call",
      id: `fc_${crypto.randomUUID().replace(/-/g, "").slice(0, 24)}`,
      call_id: String(call.id || `call_${crypto.randomUUID().replace(/-/g, "").slice(0, 16)}`),
      name: String(fn.name || ""),
      arguments: String(fn.arguments ?? "{}"),
      status: "completed",
      ...(call.thought_signature ? { encrypted_content: String(call.thought_signature) } : {}),
    });
  }
  const mappedUsage = mapUsageOpenAI(response.usage);
  return {
    id: responseId || `resp_${crypto.randomUUID().replace(/-/g, "")}`,
    object: "response",
    created_at: Math.floor(Date.now() / 1000),
    model,
    status: "completed",
    output,
    // Responses usage uses input/output token keys (strict parsers reject
    // Chat-style prompt/completion keys here).
    usage: {
      input_tokens: mappedUsage.prompt_tokens,
      output_tokens: mappedUsage.completion_tokens,
      total_tokens: mappedUsage.total_tokens,
    },
  };
}

function geminiNativeToInternal(body) {
  // Preserve functionCall/functionResponse parts structurally (with thought
  // signatures) instead of flattening to text placeholders, so histories
  // replayed to a Gemini upstream via translation keep their signatures.
  // Gemini upstreams normally take the verbatim passthrough path instead.
  const messages = [];
  let callCounter = 0;
  const pendingByName = new Map();
  let lastCall = null;
  for (const content of Array.isArray(body.contents) ? body.contents : []) {
    if (!content || typeof content !== "object") continue;
    let role = String(content.role || "user");
    if (role === "model") role = "assistant";
    let pendingText = [];
    let pendingCalls = [];
    const flushAssistant = () => {
      if (pendingText.length || pendingCalls.length) {
        const entry = { role, content: pendingText.join("\n") };
        if (pendingCalls.length) entry.tool_calls = pendingCalls;
        messages.push(entry);
      }
      pendingText = [];
      pendingCalls = [];
    };
    for (const part of Array.isArray(content.parts) ? content.parts : []) {
      if (!part || typeof part !== "object") continue;
      const call = part.functionCall && typeof part.functionCall === "object" ? part.functionCall : null;
      if (call) {
        const callObj = {
          id: `call_gemini_${callCounter++}`,
          type: "function",
          function: { name: String(call.name || ""), arguments: JSON.stringify(call.args || {}) },
        };
        const sig = part.thoughtSignature || call.thoughtSignature;
        if (sig) callObj.thought_signature = String(sig);
        pendingCalls.push(callObj);
        lastCall = callObj;
        const queue = pendingByName.get(callObj.function.name) || [];
        queue.push(callObj.id);
        pendingByName.set(callObj.function.name, queue);
      } else if (part.functionResponse && typeof part.functionResponse === "object") {
        flushAssistant();
        const fr = part.functionResponse;
        const respName = String(fr.name || "");
        const queue = pendingByName.get(respName) || [];
        const cid = queue.length ? queue.shift() : `call_gemini_unknown_${callCounter++}`;
        const respObj = fr.response && typeof fr.response === "object" ? fr.response : {};
        const resultVal = respObj.result ?? fr.response ?? "";
        messages.push({
          role: "tool",
          tool_call_id: cid,
          name: respName,
          content: typeof resultVal === "string" ? resultVal : JSON.stringify(resultVal),
        });
      } else if (typeof part.text === "string" && !part.thought) {
        pendingText.push(part.text);
      }
      // Signature may ride on the part following a functionCall.
      if (!call && part.thoughtSignature && lastCall && !lastCall.thought_signature) {
        lastCall.thought_signature = String(part.thoughtSignature);
      }
    }
    flushAssistant();
  }
  const options = {};
  if (body.generationConfig && typeof body.generationConfig === "object") options.generationConfig = body.generationConfig;
  const sys = body.systemInstruction;
  if (sys && typeof sys === "object") {
    const textParts = (Array.isArray(sys.parts) ? sys.parts : []).filter((p) => p && typeof p.text === "string").map((p) => p.text);
    if (textParts.length) messages.unshift({ role: "system", content: textParts.join("\n") });
  } else if (typeof sys === "string") {
    messages.unshift({ role: "system", content: sys });
  }
  const tools = Array.isArray(body.tools) ? body.tools : [];
  if (Array.isArray(body.safetySettings)) options.safetySettings = body.safetySettings;
  return {
    messages: messages.length ? messages : [{ role: "user", content: String(body.contents ?? "") }],
    prompt: "",
    options,
    stream: !!body.stream,
    tools,
    _protocol: "gemini_native",
  };
}

function geminiNativeFromInternal(response, model) {
  const parts = [];
  if (response.text) parts.push({ text: response.text });
  for (const call of response.tool_calls || []) {
    if (!call || typeof call !== "object") continue;
    const fn = call.function && typeof call.function === "object" ? call.function : call;
    let args = {};
    if (typeof fn.arguments === "string") { try { args = JSON.parse(fn.arguments || "{}"); } catch { args = {}; } }
    else args = fn.arguments || {};
    const part = { functionCall: { name: String(fn.name || ""), args } };
    if (call.thought_signature) part.thoughtSignature = String(call.thought_signature);
    parts.push(part);
  }
  const u = mapUsageOpenAI(response.usage);
  return {
    candidates: [{
      content: { role: "model", parts: parts.length ? parts : [{ text: "" }] },
      finishReason: (response.tool_calls || []).length ? "TOOL_CALLS" : "STOP",
      index: 0,
    }],
    usageMetadata: { promptTokenCount: u.prompt_tokens, candidatesTokenCount: u.completion_tokens, totalTokenCount: u.total_tokens },
    modelVersion: response.model_id || model,
  };
}

// ── Provider calls (non-streaming) ───────────────────────────────────────────
async function parseJsonResponse(resp) {
  const text = await resp.text();
  try { return JSON.parse(text); } catch { throw new ProviderError("Provider returned invalid JSON.", { code: "upstream_error" }); }
}

async function callOpenAICompatible(spec, apiKey, modelRow, payload, baseUrl) {
  const resp = await fetchUpstream(spec, apiKey, `${baseUrl}/chat/completions`, openaiChatUpstreamBody(spec, modelRow, payload));
  const data = await parseJsonResponse(resp);
  const choice = Array.isArray(data.choices) && data.choices[0] ? data.choices[0] : {};
  const message = choice.message && typeof choice.message === "object" ? choice.message : {};
  return {
    text: String(message.content || choice.text || ""),
    tool_calls: Array.isArray(message.tool_calls) ? message.tool_calls.filter((c) => c && typeof c === "object") : [],
    usage: data.usage && typeof data.usage === "object" ? data.usage : {},
    model_id: modelRow.provider_model_id,
    response_headers: pickRateLimitHeaders(resp.headers),
  };
}

async function callGemini(spec, apiKey, modelRow, payload, baseUrl) {
  await primeSignatureVault(payload).catch(() => {});
  const modelPath = cleanModelId(modelRow.provider_model_id);
  // Capability-driven thinking defaults: keyed off the serving model's
  // advertised capabilities, never the model name.
  payload._geminiCapabilities = parseCapabilities(modelRow.capabilities_json);
  const resp = await fetchUpstream(spec, apiKey, `${baseUrl}/models/${modelPath}:generateContent`, geminiChatBody(payload, modelRow.provider_model_id));
  const data = await parseJsonResponse(resp);
  const candidate = Array.isArray(data.candidates) && data.candidates[0] ? data.candidates[0] : {};
  const parts = candidate.content && Array.isArray(candidate.content.parts) ? candidate.content.parts : [];
  const textParts = [];
  const toolCalls = [];
  for (const part of parts) {
    if (!part || typeof part !== "object") continue;
    if (typeof part.text === "string" && !part.thought) textParts.push(part.text);
    const call = part.functionCall;
    if (call && typeof call === "object") {
      const normalized = {
        id: `call_${crypto.randomUUID().replace(/-/g, "").slice(0, 16)}`,
        type: "function",
        function: { name: restoreGeminiToolName(call.name || "", payload._geminiToolNameMap), arguments: JSON.stringify(call.args || {}) },
      };
      const signature = part.thoughtSignature || call.thoughtSignature;
      if (signature) {
        normalized.thought_signature = signature;
        registerGeminiSignature(normalized.id, signature);
      }
      toolCalls.push(normalized);
    }
  }
  return {
    text: textParts.join(""),
    tool_calls: toolCalls,
    usage: data.usageMetadata && typeof data.usageMetadata === "object" ? data.usageMetadata : {},
    model_id: modelRow.provider_model_id,
    response_headers: pickRateLimitHeaders(resp.headers),
  };
}

async function callAnthropic(spec, apiKey, modelRow, payload, baseUrl) {
  const resp = await fetchUpstream(spec, apiKey, `${baseUrl}/messages`, anthropicChatBody(payload, modelRow.provider_model_id));
  const data = await parseJsonResponse(resp);
  const textParts = [];
  const toolCalls = [];
  for (const block of Array.isArray(data.content) ? data.content : []) {
    if (!block || typeof block !== "object") continue;
    if (block.type === "text") textParts.push(String(block.text || ""));
    else if (block.type === "tool_use") {
      toolCalls.push({
        id: block.id,
        type: "function",
        function: { name: block.name, arguments: JSON.stringify(block.input || {}) },
      });
    }
  }
  return {
    text: textParts.join(""),
    tool_calls: toolCalls,
    usage: data.usage && typeof data.usage === "object" ? data.usage : {},
    model_id: modelRow.provider_model_id,
    response_headers: pickRateLimitHeaders(resp.headers),
  };
}

async function callProviderChat(spec, apiKey, modelRow, payload, baseUrl) {
  if (spec.adapter === "openai_compatible") return callOpenAICompatible(spec, apiKey, modelRow, payload, baseUrl);
  if (spec.adapter === "gemini") return callGemini(spec, apiKey, modelRow, payload, baseUrl);
  if (spec.adapter === "anthropic") return callAnthropic(spec, apiKey, modelRow, payload, baseUrl);
  throw new ProviderError(`Unsupported adapter: ${spec.adapter}`, { code: "capability_unsupported" });
}

async function callRawAnthropic(spec, apiKey, modelRow, body, baseUrl, extraHeaders) {
  const raw = { ...body };
  for (const k of Object.keys(raw)) if (raw[k] == null) delete raw[k];
  raw.model = cleanModelId(modelRow.provider_model_id);
  const resp = await fetchUpstream(spec, apiKey, `${baseUrl}/messages`, raw, { extraHeaders });
  const text = await resp.text();
  const headers = {};
  for (const [k, v] of resp.headers.entries()) {
    if (k.toLowerCase().startsWith("anthropic-") || ["retry-after", "request-id"].includes(k.toLowerCase())) headers[k] = v;
  }
  return { kind: "rawText", text, headers, status: resp.status };
}

// ── Streaming: open + chunk iteration + client translators ──────────────────
async function openUpstreamStream(spec, apiKey, modelRow, payload, baseUrl, rawClientBody, { signal = null } = {}) {
  // Returns { resp, adapter } with headers received (<400 enforced).
  let url; let body;
  if (spec.adapter === "openai_compatible") {
    url = `${baseUrl}/chat/completions`;
    body = buildMergedStreamBody(rawClientBody, modelRow.provider_model_id, spec);
  } else if (spec.adapter === "gemini") {
    url = `${baseUrl}/models/${cleanModelId(modelRow.provider_model_id)}:streamGenerateContent?alt=sse`;
    await primeSignatureVault(payload).catch(() => {});
    payload._geminiCapabilities = parseCapabilities(modelRow.capabilities_json);
    body = geminiChatBody(payload, modelRow.provider_model_id);
  } else if (spec.adapter === "anthropic") {
    url = `${baseUrl}/messages`;
    body = anthropicChatBody(payload, modelRow.provider_model_id);
    body.stream = true;
  } else {
    throw new ProviderError(`Unsupported adapter: ${spec.adapter}`, { code: "capability_unsupported" });
  }
  const resp = await fetchUpstream(spec, apiKey, url, body, { stream: true, signal });
  return { resp, adapter: spec.adapter, toolNameMap: payload?._geminiToolNameMap || null };
}

function buildMergedStreamBody(clientBody, providerModelId, spec = null) {
  const merged = {};
  for (const [k, v] of Object.entries(clientBody || {})) {
    if (k === "extra_body" || k === "_protocol" || v == null) continue;
    merged[k] = v;
  }
  for (const src of [merged.options, merged.extra_body]) {
    if (src && typeof src === "object") {
      for (const [k, v] of Object.entries(src)) if (k !== "_protocol" && k !== "options" && v != null) merged[k] = v;
    }
  }
  delete merged.options;
  merged.model = cleanModelId(providerModelId);
  merged.stream = true;
  return normalizeMaxTokens(merged, spec);
}

async function* sseDataPayloads(bodyStream) {
  const reader = bodyStream.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let dataLines = [];
  const flush = () => {
    if (!dataLines.length) return null;
    const raw = dataLines.join("\n");
    dataLines = [];
    if (raw === "[DONE]") return null;
    try { return JSON.parse(raw); } catch { return null; }
  };
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buffer.indexOf("\n")) >= 0) {
        const line = buffer.slice(0, idx).replace(/\r$/, "");
        buffer = buffer.slice(idx + 1);
        if (line === "") {
          const payload = flush();
          if (payload && typeof payload === "object") yield payload;
        } else if (line.startsWith("data:")) {
          dataLines.push(line.slice(5).replace(/^ /, ""));
        }
      }
    }
    const payload = flush();
    if (payload && typeof payload === "object") yield payload;
  } finally {
    try { reader.releaseLock(); } catch { /* noop */ }
  }
}

const GEMINI_FINISH = { STOP: "stop", MAX_TOKENS: "length", SAFETY: "content_filter", RECITATION: "content_filter", BLOCKLIST: "content_filter", PROHIBITED_CONTENT: "content_filter", SPII: "content_filter", OTHER: "stop" };
const GEMINI_ERROR_FINISH = new Set(["MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL", "TOO_MANY_TOOL_CALLS", "MISSING_THOUGHT_SIGNATURE"]);

async function* iterateOpenAIChunks(streamHandle, requestedModel) {
  // Yields normalized OpenAI chunk objects ({choices:[{delta,finish_reason}],usage?}).
  const { resp, adapter } = streamHandle;
  if (adapter === "openai_compatible") {
    for await (const payload of sseDataPayloads(resp.body)) yield payload;
    return;
  }
  if (adapter === "gemini") {
    let finished = false;
    let sawToolCall = false;
    let usage = null;
    let toolIndex = 0;
    for await (const event of sseDataPayloads(resp.body)) {
      if (event.usageMetadata) usage = mapUsageOpenAI(event.usageMetadata);
      const candidate = Array.isArray(event.candidates) && event.candidates[0] ? event.candidates[0] : {};
      const parts = candidate.content && Array.isArray(candidate.content.parts) ? candidate.content.parts : [];
      const delta = {};
      for (const part of parts) {
        if (!part || typeof part !== "object") continue;
        if (typeof part.text === "string" && part.text) {
          const key = part.thought ? "reasoning_content" : "content";
          delta[key] = (delta[key] || "") + part.text;
        }
        const call = part.functionCall;
        if (call && typeof call === "object") {
          sawToolCall = true;
          delta.tool_calls = delta.tool_calls || [];
          const item = {
            index: toolIndex,
            id: `call_${crypto.randomUUID().replace(/-/g, "").slice(0, 16)}`,
            type: "function",
            function: { name: restoreGeminiToolName(call.name || "", streamHandle.toolNameMap), arguments: JSON.stringify(call.args || {}) },
          };
          const signature = part.thoughtSignature || call.thoughtSignature;
          if (signature) {
            item.thought_signature = signature;
            registerGeminiSignature(item.id, signature);
          }
          delta.tool_calls.push(item);
          toolIndex += 1;
        }
      }
      const rawFinish = String(candidate.finishReason || "");
      if (GEMINI_ERROR_FINISH.has(rawFinish)) {
        if (Object.keys(delta).length) {
          yield { choices: [{ index: 0, delta, finish_reason: null }] };
        }
        if (usage) yield { choices: [{ index: 0, delta: {}, finish_reason: null }], usage };
        throw new ProviderError(`Upstream Gemini stream terminated with ${rawFinish}.`, { code: `gemini_${rawFinish.toLowerCase()}`, retryable: false });
      }
      const mappedFinish = GEMINI_FINISH[rawFinish] || null;
      const finish = mappedFinish === "stop" && sawToolCall ? "tool_calls" : mappedFinish;
      if (Object.keys(delta).length || finish) {
        yield { choices: [{ index: 0, delta, finish_reason: finish }], ...(finish && usage ? { usage } : {}) };
      }
      if (finish) { finished = true; usage = null; }
    }
    if (!finished) {
      // Upstream socket died mid-generation (e.g. ~120s idle kill during
      // long Gemini thinking): surface as a retryable error instead of
      // fabricating a successful "stop" finish. Callers that have emitted
      // only reasoning may transparently restart the upstream.
      if (usage) yield { choices: [{ index: 0, delta: {}, finish_reason: null }], usage };
      throw new ProviderError("Upstream stream ended prematurely.", { code: "stream_premature_end", retryable: true });
    }
    if (usage) {
      yield { choices: [{ index: 0, delta: {}, finish_reason: null }], usage };
    }
    return;
  }
  if (adapter === "anthropic") {
    let finished = false;
    let usage = null;
    const toolBlocks = {};
    for await (const event of sseDataPayloads(resp.body)) {
      const kind = event.type;
      if (kind === "content_block_start") {
        const block = event.content_block && typeof event.content_block === "object" ? event.content_block : {};
        if (block.type === "tool_use") {
          toolBlocks[parseInt(event.index || 0, 10) || 0] = { id: String(block.id || ""), name: String(block.name || "") };
        }
      } else if (kind === "content_block_delta") {
        const delta = event.delta && typeof event.delta === "object" ? event.delta : {};
        if (delta.type === "text_delta" && typeof delta.text === "string") {
          yield { choices: [{ index: 0, delta: { content: delta.text }, finish_reason: null }] };
        } else if (delta.type === "thinking_delta" && typeof delta.thinking === "string") {
          yield { choices: [{ index: 0, delta: { reasoning_content: delta.thinking }, finish_reason: null }] };
        } else if (delta.type === "input_json_delta" && typeof delta.partial_json === "string") {
          const index = parseInt(event.index || 0, 10) || 0;
          const info = toolBlocks[index] || { id: "", name: "" };
          yield {
            choices: [{
              index: 0,
              delta: { tool_calls: [{ index, id: info.id, type: "function", function: { name: info.name, arguments: delta.partial_json } }] },
              finish_reason: null,
            }],
          };
        }
      } else if (kind === "message_delta") {
        const delta = event.delta && typeof event.delta === "object" ? event.delta : {};
        usage = mapUsageOpenAI(event.usage);
        const reason = { end_turn: "stop", max_tokens: "length", stop_sequence: "stop" }[String(delta.stop_reason || "")] || null;
        if (reason) {
          finished = true;
          yield { choices: [{ index: 0, delta: {}, finish_reason: reason }], usage };
        }
      } else if (kind === "message_stop") {
        finished = true;
      }
    }
    if (!finished) {
      if (usage) yield { choices: [{ index: 0, delta: {}, finish_reason: null }], usage };
      throw new ProviderError("Upstream stream ended prematurely.", { code: "stream_premature_end", retryable: true });
    }
    return;
  }
  throw new ProviderError(`Unsupported adapter: ${adapter}`, { code: "capability_unsupported" });
}

function openAIChunkFrame(model, chunkId, created, delta, finishReason = null, usage = null) {
  const chunk = {
    id: chunkId,
    object: "chat.completion.chunk",
    created,
    model,
    choices: [{ index: 0, delta, finish_reason: finishReason }],
  };
  if (usage) chunk.usage = usage;
  return `data: ${JSON.stringify(chunk)}\n\n`;
}

async function* streamToOpenAISSE(streamHandleOrFn, requestedModel, options = {}) {
  const chunkId = `chatcmpl-${crypto.randomUUID().replace(/-/g, "")}`;
  const created = Math.floor(Date.now() / 1000);
  let streamHandle = streamHandleOrFn;
  let gapStatusEmitted = false;
  let contextNoteEmitted = false;
  let reasoningPartOpen = false;
  let toolStatusEmitted = false;
  // Transparent restart bookkeeping: long Gemini thinking silences can
  // kill the upstream socket (~120s idle). While only reasoning/status
  // has been emitted, the generation can be safely restarted upstream
  // without duplicating client-visible content.
  let emittedContentOrTool = false;
  let streamRestartCount = 0;
  let sawFinishReason = false;
  let sawToolCallInStream = false;
  // Continuation state (stall recovery after partial content): text
  // already delivered to the client, and first-chunk overlap suppression
  // for the resumed generation.
  let emittedContentText = "";
  let emittedToolCall = false;
  let continuationBuffer = null; // string while overlap-checking resumed content
  let streamContinued = false;
  // Realtime gap telemetry: pure gateway narration (never model thought
  // content). Stages escalate only on elapsed silence so long Gemini
  // thinking feels live without spamming a line every keepalive tick.
  let gapStartedAt = null;
  let gapStage = 0;
  let gapCount = 0;
  let idleFrameCount = 0;
  let longestGapMs = 0;
  let lastUpstreamChunkAt = null;
  const noteGapProgress = () => {
    if (gapStartedAt == null) return;
    const elapsed = Date.now() - gapStartedAt;
    if (elapsed > longestGapMs) longestGapMs = elapsed;
  };
  const resetGapState = () => {
    noteGapProgress();
    gapStartedAt = null;
    gapStage = 0;
    gapStatusEmitted = false;
  };
  const idleReasoningFrame = () => {
    const nowMs = Date.now();
    reasoningPartOpen = true;
    idleFrameCount += 1;
    if (gapStartedAt == null) gapStartedAt = nowMs;
    const elapsed = nowMs - gapStartedAt;
    if (elapsed > longestGapMs) longestGapMs = elapsed;
    if (!gapStatusEmitted) {
      gapStatusEmitted = true;
      gapStage = 1;
      gapCount += 1;
      let text = "\nWaiting for response…\n";
      if (options.contextPrepared && !contextNoteEmitted) {
        contextNoteEmitted = true;
        text += "History shortened.\n";
      }
      return openAIChunkFrame(requestedModel, chunkId, created, { reasoning_content: text });
    }
    if (gapStage === 1 && elapsed >= 20000) {
      gapStage = 2;
      return openAIChunkFrame(requestedModel, chunkId, created, { reasoning_content: "Still thinking…\n" });
    }
    if (gapStage === 2 && elapsed >= 60000) {
      gapStage = 3;
      return openAIChunkFrame(requestedModel, chunkId, created, { reasoning_content: "Long generation — still waiting…\n" });
    }
    if (gapStage === 3 && elapsed >= 120000) {
      gapStage = 4;
      return openAIChunkFrame(requestedModel, chunkId, created, { reasoning_content: "Still working…\n" });
    }
    return openAIChunkFrame(requestedModel, chunkId, created, { reasoning_content: " " });
  };
  const generatingFrame = () => {
    reasoningPartOpen = true;
    return openAIChunkFrame(requestedModel, chunkId, created, { reasoning_content: "Generating…\n" });
  };
  const streamStartedAt = Date.now();
  let firstChunkAt = null;
  let streamActualTokens = null;
  let streamCachedTokens = null;
  let streamEventEmitted = false;
  let streamFinishReason = null;
  let streamSeq = 0;
  let firstTokenNotified = false;
  let streamLastUsage = null;
  let streamErrorCode = null;
  let streamErrorMessage = null;
  const finishStream = (outcome, err = null) => {
    if (streamEventEmitted) return;
    streamEventEmitted = true;
    const durationMs = Date.now() - streamStartedAt;
    const ttftMs = firstChunkAt != null ? firstChunkAt - streamStartedAt : null;
    const errorCode = err?.code || streamErrorCode || null;
    const errorMessage = err
      ? String(err?.message || err).slice(0, 500)
      : streamErrorMessage;
    logEvent("gateway_stream", {
      model: requestedModel, outcome,
      duration_ms: durationMs,
      first_chunk_ms: ttftMs,
      estimated_tokens: options.estimatedTokens ?? null,
      actual_tokens: streamActualTokens,
      cached_tokens: streamCachedTokens,
      tokens_source: streamActualTokens != null ? "provider" : "estimate",
      idle_frames: idleFrameCount,
      gaps: gapCount,
      longest_gap_ms: longestGapMs || null,
      gap_stage: gapStage,
      context_prepared: !!options.contextPrepared,
      restarts: streamRestartCount,
      continued: streamContinued,
      last_seq: streamSeq,
      finish_reason: streamFinishReason,
      ...(errorCode ? { error_code: errorCode } : {}),
    });
    if (typeof options.onComplete === "function") {
      try {
        options.onComplete({
          outcome,
          usage: streamLastUsage,
          ttftMs,
          durationMs,
          finishReason: streamFinishReason,
          lastSeq: streamSeq,
          errorCode,
          errorMessage,
        });
      } catch { /* noop */ }
    }
  };
  if (typeof streamHandleOrFn === "function") {
    // Lazy open: emit the initial role chunk immediately so the client sees
    // headers/first byte while the upstream (possibly slow to first chunk,
    // e.g. Gemini thinking models) is still being opened/rotated.
    yield openAIChunkFrame(requestedModel, chunkId, created, { role: "assistant", content: "" });
    // Live-waiting status for silent upstreams: the role chunk above is
    // the immediate "accepted" signal (OpenCode shows its spinner/timer
    // from it). If no real output arrives within 5s, open the client's
    // live reasoning part with ONE short human-readable status line
    // ("Got your request — waiting for the next response…", plus a
    // context-preparation note only when compaction really ran), then
    // whitespace keepalives (" ") that reset event-based watchdogs
    // (OpenCode/Codex) without claiming anything about the model.
    // Tool-call receipt is narrated the same way when a part is open;
    // the client's native tool UI still owns execution state/duration.
    // AI-SDK/OpenCode parsers require non-empty reasoning text to open
    // a part (verified upstream). Status text is gateway narration,
    // never fabricated thought content/signatures; history replay
    // ignores reasoning_content upstream. Real chunks reset the flag.
    try {
      let opened = null;
      let openError = null;
      const openWrapped = streamHandleOrFn().then(
        (h) => { opened = h; },
        (e) => { openError = e; },
      );
      while (!opened && !openError) {
        await Promise.race([openWrapped, sleep(3000)]);
        if (opened || openError) break;
        yield idleReasoningFrame();
      }
      if (openError) throw openError;
      streamHandle = opened;
      if (streamHandle.affinity_rebound) {
        yield openAIChunkFrame(requestedModel, chunkId, created, {
          reasoning_content: "Key changed.\n",
        });
      }
      if (gapStatusEmitted) {
        yield generatingFrame();
        resetGapState();
      }
    } catch (err) {
      finishStream("open_error", err);
      console.error("chat stream open error", err?.message || err);
      yield `data: ${JSON.stringify({ error: { message: String(err?.message || "Upstream stream failed."), type: "server_error", code: err?.code || "stream_error" } })}\n\n`;
      yield "data: [DONE]\n\n";
      return;
    }
    if (streamHandle?.adapter === "openai_compatible") {
      // Fallback rotation changed provider: proxy raw bytes after our chunk.
      try {
        const reader = streamHandle.resp.body.getReader();
        let pendingRead = reader.read();
        for (;;) {
          const racedRead = await Promise.race([
            pendingRead.then((r) => ({ ...r, __idle: false })),
            sleep(3000).then(() => ({ __idle: true })),
          ]);
          if (racedRead.__idle) {
            yield idleReasoningFrame();
            continue;
          }
          const { done, value } = racedRead;
          if (done) break;
          if (firstChunkAt == null) firstChunkAt = Date.now();
          if (gapStatusEmitted) {
            yield generatingFrame();
            resetGapState();
          }
          pendingRead = reader.read();
          yield value;
        }
        finishStream("completed");
      } catch (err) {
        finishStream("error", err);
        yield `data: ${JSON.stringify({ error: { message: String(err?.message || "Upstream stream failed."), type: "server_error", code: "stream_error" } })}\n\n`;
        yield "data: [DONE]\n\n";
      }
      return;
    }
  }
  let streamFinishedNormally = false;
  let streamFailed = false;
  try {
    for (;;) {
      try {
        const chunkIter = iterateOpenAIChunks(streamHandle, requestedModel)[Symbol.asyncIterator]();
        let pendingChunk = chunkIter.next();
        for (;;) {
          const raced = await Promise.race([pendingChunk, sleep(3000).then(() => "__idle__")]);
          if (raced === "__idle__") {
            // Once content or a tool call has started, NEVER inject fake
            // reasoning_content — doing so reopens a thinking part in the
            // middle of an unfinished tool call (e.g. `Preparing edit…`).
            // Use a neutral SSE comment keepalive instead.
            if (emittedContentOrTool) {
              idleFrameCount += 1;
              // Every Gemini functionCall part is complete JSON. If Gemini
              // already emitted tool_calls and then goes completely silent for
              // 15s without sending finishReason, finalize with
              // finish_reason="tool_calls" so the client executes instead of
              // hanging in "Preparing edit…" until socket death.
              if (
                streamHandle?.adapter === "gemini" &&
                sawToolCallInStream &&
                !sawFinishReason &&
                lastUpstreamChunkAt != null &&
                Date.now() - lastUpstreamChunkAt >= 15000
              ) {
                logEvent("gateway_stream_tool_finish_timeout", {
                  model: requestedModel,
                  silence_ms: Date.now() - lastUpstreamChunkAt,
                  duration_ms: Date.now() - streamStartedAt,
                });
                streamFinishReason = "tool_calls";
                streamSeq += 1;
                yield openAIChunkFrame(requestedModel, chunkId, created, {}, "tool_calls");
                pendingChunk?.catch?.(() => {});
                try { chunkIter.return?.()?.catch?.(() => {}); } catch { /* noop */ }
                try { streamHandle?.resp?.body?.cancel?.()?.catch?.(() => {}); } catch { /* noop */ }
                streamFinishedNormally = true;
                break;
              }
              yield ": keepalive\n\n";
            } else {
              yield idleReasoningFrame();
            }
            continue;
          }
          if (raced.done) break;
          const resumedAt = Date.now();
          lastUpstreamChunkAt = resumedAt;
          if (firstChunkAt == null) firstChunkAt = resumedAt;
          if (!firstTokenNotified) {
            firstTokenNotified = true;
            if (typeof options.onFirstToken === "function") {
              try { options.onFirstToken(resumedAt - streamStartedAt); } catch { /* noop */ }
            }
          }
          const hadGap = gapStatusEmitted;
          pendingChunk = chunkIter.next();
          const chunk = raced.value;
          if (chunk?.usage) {
            streamLastUsage = chunk.usage;
            const tot = chunk.usage.total_tokens ?? chunk.usage.totalTokens;
            if (typeof tot === "number") streamActualTokens = tot;
            if (typeof chunk.usage.cached_tokens === "number") streamCachedTokens = chunk.usage.cached_tokens;
          }
          const choice = Array.isArray(chunk.choices) && chunk.choices[0] ? chunk.choices[0] : {};
          const delta = choice.delta && typeof choice.delta === "object" ? choice.delta : {};
          if (typeof delta.reasoning_content === "string" && delta.reasoning_content) reasoningPartOpen = true;
          const toolCalls = Array.isArray(delta.tool_calls) ? delta.tool_calls.filter(Boolean) : [];
          // If Gemini sends reasoning alongside a functionCall in the same chunk,
          // keep them strictly separate: yield reasoning first, then the tool_call
          // chunk without reasoning_content.
          if (toolCalls.length && delta.reasoning_content) {
            const reasoningOnly = { reasoning_content: delta.reasoning_content };
            yield openAIChunkFrame(requestedModel, chunkId, created, reasoningOnly, null);
            delete delta.reasoning_content;
          }
          const hasVisibleDelta = !!(delta.content || delta.reasoning_content || toolCalls.length || choice.finish_reason);
          if (hadGap && hasVisibleDelta && !emittedContentOrTool && !toolCalls.length) {
            yield generatingFrame();
          }
          resetGapState();
          // Emit the tool call delta cleanly BEFORE any narration, and never
          // inject fake reasoning_content alongside or after a tool call —
          // AI-SDK/OpenCode keeps the tool call in "Preparing…" while any
          // reasoning block interrupts it before finish_reason arrives.
          if (toolCalls.length) emittedToolCall = true;
          // Overlap suppression: after a stall recovery the upstream may
          // re-emit the prefix we already delivered; suppress it so the client
          // sees each character exactly once.
          if (continuationBuffer && typeof delta.content === "string" && delta.content) {
            const echo = continuationBuffer;
            if (echo.startsWith(delta.content)) {
              // Whole chunk is echoed prefix — suppress.
              continuationBuffer = echo.slice(delta.content.length) || null;
              delta.content = "";
            } else if (delta.content.startsWith(echo)) {
              // Echo finished — emit only the tail (genuinely new content).
              delta.content = delta.content.slice(echo.length);
              continuationBuffer = null;
            } else {
              // Mismatch (should not happen): emit raw delta and stop suppressing.
              continuationBuffer = null;
            }
            if (!delta.content && !toolCalls.length && !choice.finish_reason && !delta.reasoning_content) {
              // Nothing new this chunk; keep the connection alive without reopening reasoning.
              yield emittedContentOrTool ? ": keepalive\n\n" : idleReasoningFrame();
              continue;
            }
          }
          // Accumulate delivered text (after overlap suppression) for stall recovery.
          if (typeof delta.content === "string" && delta.content) emittedContentText += delta.content;
          if (delta.content || toolCalls.length) emittedContentOrTool = true;
          if (toolCalls.length) sawToolCallInStream = true;
          if (choice.finish_reason) { sawFinishReason = true; streamFinishReason = choice.finish_reason; }
          if (delta.content || toolCalls.length || choice.finish_reason) reasoningPartOpen = false;
          streamSeq += 1;
          yield openAIChunkFrame(requestedModel, chunkId, created, delta, choice.finish_reason ?? null, chunk.usage || null);
        }
        streamFinishedNormally = true;
        break;
      } catch (err) {
        // If Gemini emitted complete tool_calls (every functionCall part is
        // atomic JSON) and then dropped the socket before sending the trailing
        // finishReason event, finalize with finish_reason="tool_calls" instead
        // of leaving OpenCode stuck in "Preparing edit…" -> Network connection lost.
        const isDisconnect =
          err?.code === "stream_premature_end" ||
          /network connection lost|connection reset|socket|terminated|eof/i.test(String(err?.message || err));
        if (streamHandle?.adapter === "gemini" && sawToolCallInStream && !sawFinishReason && isDisconnect) {
          logEvent("gateway_stream_tool_finish_recovered", {
            model: requestedModel,
            reason: String(err?.message || err),
            longest_gap_ms: longestGapMs,
            duration_ms: Date.now() - streamStartedAt,
          });
          streamFinishReason = "tool_calls";
          streamSeq += 1;
          yield openAIChunkFrame(requestedModel, chunkId, created, {}, "tool_calls");
          try {
            // Stop waiting on the old hung body reader after we emit the synthetic finish.
            streamHandle?.resp?.body?.cancel?.()?.catch?.(() => {});
          } catch { /* noop */ }
          streamFinishedNormally = true;
          break;
        }
        // Transparent restart: upstream died (idle-killed socket or
        // premature EOF) while only reasoning/status had been emitted.
        // No client-visible content/tool bytes exist yet, so re-opening
        // the same request cannot duplicate output. Bounded to 2.
        const isRetryable = err?.retryable !== false;
        const canRestart = isRetryable && !emittedContentOrTool && streamRestartCount < 2 && typeof streamHandleOrFn === "function";
        const canContinue = isRetryable && emittedContentText.trim().length > 0 &&
          streamRestartCount < 2 && !emittedToolCall &&
          options.resumePayload && typeof options.resumeExecutor === "function";
        if (canRestart) {
          streamRestartCount += 1;
          noteGapProgress();
          logEvent("gateway_stream_restart", {
            model: requestedModel,
            restart: streamRestartCount,
            reason: String(err?.message || err),
            code: err?.code || null,
            longest_gap_ms: longestGapMs,
            duration_ms: Date.now() - streamStartedAt,
          });
          console.error("chat stream upstream died during thinking; restarting", streamRestartCount, err?.message || err);
          let opened = null;
          let openError = null;
          const openWrapped = streamHandleOrFn().then(
            (h) => { opened = h; },
            (e) => { openError = e; },
          );
          while (!opened && !openError) {
            await Promise.race([openWrapped, sleep(3000)]);
            if (opened || openError) break;
            yield idleReasoningFrame();
          }
          if (openError) throw openError;
          streamHandle = opened;
          if (streamHandle?.affinity_rebound) {
            yield openAIChunkFrame(requestedModel, chunkId, created, { reasoning_content: "Key changed.\n" });
          }
          if (gapStatusEmitted) {
            yield generatingFrame();
          }
          resetGapState();
          continue;
        }
        if (canContinue) {
          streamRestartCount += 1;
          streamContinued = true;
          noteGapProgress();
          logEvent("gateway_stream_continue", {
            model: requestedModel,
            restart: streamRestartCount,
            reason: String(err?.message || err),
            code: err?.code || null,
            longest_gap_ms: longestGapMs,
            duration_ms: Date.now() - streamStartedAt,
            emitted_chars: emittedContentText.length,
          });
          console.error("chat stream upstream died after content; resuming from prefix", streamRestartCount, err?.message || err);
          const basePayload = options.resumePayload;
          const resumedPayload = {
            ...basePayload,
            messages: [
              ...(basePayload.messages || []),
              { role: "assistant", content: emittedContentText },
              { role: "user", content: "Continue." },
            ],
          };
          let newResult;
          try {
            newResult = await options.resumeExecutor(resumedPayload);
          } catch (resumeErr) {
            throw err;
          }
          streamHandle = newResult;
          continuationBuffer = emittedContentText;
          reasoningPartOpen = false;
          toolStatusEmitted = false;
          if (streamHandle?.affinity_rebound) {
            yield openAIChunkFrame(requestedModel, chunkId, created, { reasoning_content: "Key changed.\n" });
          }
          if (gapStatusEmitted) {
            yield generatingFrame();
          }
          resetGapState();
          continue; // outer loop: fresh iterator over the resumed stream
        }
        throw err;
      }
    }
  } catch (err) {
    streamFailed = true;
    streamErrorCode = err?.code || "stream_error";
    streamErrorMessage = String(err?.message || err).slice(0, 500);
    // Mid-stream upstream failure: explicit error frame instead of silently
    // truncating (clients report that as "ended without finish_reason").
    // Never fabricate a successful finish.
    console.error("chat stream error", err?.message || err);
    yield `data: ${JSON.stringify({ error: { message: String(err?.message || "Upstream stream failed."), type: "server_error", code: err?.code || "stream_error" } })}\n\n`;
  } finally {
    finishStream(streamFinishedNormally ? "completed" : streamFailed ? "error" : "cancelled");
  }
  yield "data: [DONE]\n\n";
}

function anthropicSseEvent(name, data) {
  return `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;
}

async function* withIdlePings(gen, intervalMs = 5000) {
  const iterator = gen[Symbol.asyncIterator]();
  for (;;) {
    let timer;
    const timeout = new Promise((resolve) => { timer = setTimeout(() => resolve({ timeout: true }), intervalMs); });
    const result = await Promise.race([
      iterator.next().then((r) => ({ ...r, timeout: false })),
      timeout,
    ]);
    clearTimeout(timer);
    if (result.timeout) {
      yield `event: ping\ndata: {"type": "ping"}\n\n`;
      continue;
    }
    if (result.done) return;
    yield result.value;
  }
}

async function* streamToAnthropicSSE(streamHandleOrFn, requestedModel) {
  const messageId = `msg_${crypto.randomUUID().replace(/-/g, "").slice(0, 24)}`;
  let inputTokens = 0;
  let outputTokens = 0;
  let finish = null;
  let active = null; // [kind, index]
  let nextIndex = 0;
  const toolBlocks = {};

  const gen = (async function* () {
    yield anthropicSseEvent("message_start", {
      type: "message_start",
      message: { id: messageId, type: "message", role: "assistant", model: requestedModel, content: [], stop_reason: null, stop_sequence: null, usage: { input_tokens: 0, output_tokens: 0 } },
    });

    // Lazy open after message_start so slow upstreams don't stall headers.
    // Periodic ping events while waiting keep client watchdogs alive.
    let streamHandle = streamHandleOrFn;
    if (typeof streamHandleOrFn === "function") {
      try {
        let opened = null;
        let openError = null;
        const openWrapped = streamHandleOrFn().then(
          (h) => { opened = h; },
          (e) => { openError = e; },
        );
        while (!opened && !openError) {
          await Promise.race([openWrapped, sleep(3000)]);
          if (opened || openError) break;
          yield anthropicSseEvent("ping", { type: "ping" });
        }
        if (openError) throw openError;
        streamHandle = opened;
      } catch (err) {
        console.error("anthropic stream open error", err?.message || err);
        yield anthropicSseEvent("error", {
          type: "error",
          error: { type: "api_error", message: String(err?.message || "Upstream stream failed.") },
        });
        return;
      }
    }

    const closeActive = function* () {
      if (active !== null) {
        yield anthropicSseEvent("content_block_stop", { type: "content_block_stop", index: active[1] });
        active = null;
      }
    };
    const openBlock = function* (kind, block) {
      if (active !== null && active[0] !== kind) yield* closeActive();
      if (active === null) {
        const index = nextIndex;
        nextIndex += 1;
        active = [kind, index];
        yield anthropicSseEvent("content_block_start", { type: "content_block_start", index, content_block: block });
      }
    };

    try {
    for await (const chunk of iterateOpenAIChunks(streamHandle, requestedModel)) {
      if (chunk.usage) {
        const u = mapUsageOpenAI(chunk.usage);
        inputTokens = u.prompt_tokens || inputTokens;
        outputTokens = u.completion_tokens || outputTokens;
      }
      const choice = Array.isArray(chunk.choices) && chunk.choices[0] ? chunk.choices[0] : {};
      if (choice.finish_reason) finish = String(choice.finish_reason);
      const delta = choice.delta && typeof choice.delta === "object" ? choice.delta : {};

      if (delta.reasoning_content) {
        yield* openBlock("thinking", { type: "thinking", thinking: "", signature: "" });
        yield anthropicSseEvent("content_block_delta", { type: "content_block_delta", index: active[1], delta: { type: "thinking_delta", thinking: delta.reasoning_content } });
      }
      if (delta.content) {
        yield* openBlock("text", { type: "text", text: "" });
        yield anthropicSseEvent("content_block_delta", { type: "content_block_delta", index: active[1], delta: { type: "text_delta", text: delta.content } });
      }
      for (const call of Array.isArray(delta.tool_calls) ? delta.tool_calls : []) {
        if (!call || typeof call !== "object") continue;
        const toolIndex = parseInt(call.index || 0, 10) || 0;
        const fn = call.function && typeof call.function === "object" ? call.function : {};
        if (call.thought_signature) {
          yield* openBlock("thinking", { type: "thinking", thinking: "", signature: "" });
          yield anthropicSseEvent("content_block_delta", { type: "content_block_delta", index: active[1], delta: { type: "signature_delta", signature: String(call.thought_signature) } });
        }
        if (!(toolIndex in toolBlocks)) {
          yield* closeActive();
          const index = nextIndex;
          nextIndex += 1;
          toolBlocks[toolIndex] = { index, id: String(call.id || `toolu_${crypto.randomUUID().replace(/-/g, "").slice(0, 16)}`), name: String(fn.name || "") };
          yield anthropicSseEvent("content_block_start", {
            type: "content_block_start", index,
            content_block: { type: "tool_use", id: toolBlocks[toolIndex].id, name: toolBlocks[toolIndex].name, input: {} },
          });
        }
        if (fn.arguments) {
          yield anthropicSseEvent("content_block_delta", {
            type: "content_block_delta", index: toolBlocks[toolIndex].index,
            delta: { type: "input_json_delta", partial_json: fn.arguments },
          });
        }
      }
    }
    } catch (err) {
      console.error("anthropic stream error", err?.message || err);
      yield anthropicSseEvent("error", {
        type: "error",
        error: { type: "api_error", message: String(err?.message || "Upstream stream failed.") },
      });
      return;
    }

    yield* closeActive();
    for (const info of Object.values(toolBlocks).sort((a, b) => a.index - b.index)) {
      yield anthropicSseEvent("content_block_stop", { type: "content_block_stop", index: info.index });
    }
    yield anthropicSseEvent("message_delta", {
      type: "message_delta",
      delta: { stop_reason: anthropicStopReason(finish, Object.keys(toolBlocks).length > 0), stop_sequence: null },
      usage: { input_tokens: inputTokens, output_tokens: outputTokens },
    });
    yield anthropicSseEvent("message_stop", { type: "message_stop" });
  })();

  yield* withIdlePings(gen);
}

async function* streamToResponsesSSE(streamHandleOrFn, requestedModel) {
  const responseId = `resp_${crypto.randomUUID().replace(/-/g, "")}`;
  const createdAt = Math.floor(Date.now() / 1000);
  // Canonical Responses streaming envelopes: every data payload carries
  // `type` + `sequence_number` (Codex's serde parser rejects events whose
  // data lacks `type`, regardless of the SSE `event:` line).
  let seq = 0;
  const ev = (type, fields = {}) => `event: ${type}\ndata: ${JSON.stringify({ type, sequence_number: seq++, ...fields })}\n\n`;
  const baseResponse = (status, output = [], usage = null) => ({
    id: responseId,
    object: "response",
    created_at: createdAt,
    model: requestedModel,
    status,
    output,
    usage,
  });
  yield ev("response.created", { response: baseResponse("in_progress") });
  yield ev("response.in_progress", { response: baseResponse("in_progress") });
  const textParts = [];
  const toolCalls = [];
  let usage = null;
  let nextOutputIndex = 0;
  let messageIndex = null;
  let messageItemId = null;
  const fcItems = new Map();
  // Reasoning (thought summaries) streams as proper Responses reasoning
  // events so clients like Codex show activity during long thinking instead
  // of a frozen spinner. The reasoning item occupies output_index 0; later
  // items (message, function calls) follow in start order.
  let reasoningId = null;
  let reasoningText = "";
  let reasoningDone = false;
  let streamHandle = streamHandleOrFn;
  if (typeof streamHandleOrFn === "function") {
    // Lazy open after response.created: clients (Codex) watchdog streams
    // that stay silent while a slow upstream opens; emitting created first
    // plus periodic reasoning events keeps the stream visibly alive.
    try {
      let opened = null;
      let openError = null;
      const openWrapped = streamHandleOrFn().then(
        (h) => { opened = h; },
        (e) => { openError = e; },
      );
      while (!opened && !openError) {
        await Promise.race([openWrapped, sleep(3000)]);
        if (opened || openError) break;
        if (!reasoningId) {
          reasoningId = `rs_${crypto.randomUUID().replace(/-/g, "").slice(0, 24)}`;
          nextOutputIndex = 1;
          yield ev("response.output_item.added", { output_index: 0, item: { id: reasoningId, type: "reasoning", summary: [] } });
          yield ev("response.reasoning_summary_part.added", { item_id: reasoningId, output_index: 0, summary_index: 0, part: { type: "summary_text", text: "" } });
        }
        yield ev("response.reasoning_summary_text.delta", { item_id: reasoningId, output_index: 0, summary_index: 0, delta: "" });
      }
      if (openError) throw openError;
      streamHandle = opened;
    } catch (err) {
      console.error("responses stream open error", err?.message || err);
      yield ev("response.failed", { response: { ...baseResponse("failed"), error: { code: err?.code || "stream_error", message: String(err?.message || "Upstream stream failed.") } } });
      yield "data: [DONE]\n\n";
      return;
    }
  }
  async function* closeReasoning() {
    if (!reasoningId || reasoningDone) return;
    reasoningDone = true;
    yield ev("response.reasoning_summary_text.done", { item_id: reasoningId, output_index: 0, summary_index: 0, text: reasoningText });
    yield ev("response.reasoning_summary_part.done", { item_id: reasoningId, output_index: 0, summary_index: 0, part: { type: "summary_text", text: reasoningText } });
    yield ev("response.output_item.done", { output_index: 0, item: { id: reasoningId, type: "reasoning", summary: [{ type: "summary_text", text: reasoningText }] } });
  }
  try {
  const chunkIter = iterateOpenAIChunks(streamHandle, requestedModel)[Symbol.asyncIterator]();
  let pendingChunk = chunkIter.next();
  for (;;) {
    const raced = await Promise.race([pendingChunk, sleep(3000).then(() => "__idle__")]);
    if (raced === "__idle__") {
      // Periodic reasoning events during long thinking pauses: Codex's
      // stream watchdog is event-based (comments don't reset it).
      if (!reasoningId) {
        reasoningId = `rs_${crypto.randomUUID().replace(/-/g, "").slice(0, 24)}`;
        nextOutputIndex = 1;
        yield ev("response.output_item.added", { output_index: 0, item: { id: reasoningId, type: "reasoning", summary: [] } });
        yield ev("response.reasoning_summary_part.added", { item_id: reasoningId, output_index: 0, summary_index: 0, part: { type: "summary_text", text: "" } });
      }
      if (!reasoningDone) {
        yield ev("response.reasoning_summary_text.delta", { item_id: reasoningId, output_index: 0, summary_index: 0, delta: "" });
      }
      continue;
    }
    if (raced.done) break;
    pendingChunk = chunkIter.next();
    const chunk = raced.value;
    if (chunk.usage) usage = chunk.usage;
    const choice = Array.isArray(chunk.choices) && chunk.choices[0] ? chunk.choices[0] : {};
    const delta = choice.delta && typeof choice.delta === "object" ? choice.delta : {};
    if (delta.reasoning_content) {
      if (!reasoningId) {
        reasoningId = `rs_${crypto.randomUUID().replace(/-/g, "").slice(0, 24)}`;
        nextOutputIndex = 1;
        yield ev("response.output_item.added", { output_index: 0, item: { id: reasoningId, type: "reasoning", summary: [] } });
        yield ev("response.reasoning_summary_part.added", { item_id: reasoningId, output_index: 0, summary_index: 0, part: { type: "summary_text", text: "" } });
      }
      reasoningText += delta.reasoning_content;
      yield ev("response.reasoning_summary_text.delta", { item_id: reasoningId, output_index: 0, summary_index: 0, delta: delta.reasoning_content });
    }
    if (delta.content) {
      yield* closeReasoning();
      if (messageIndex === null) {
        messageIndex = nextOutputIndex++;
        messageItemId = `msg_${crypto.randomUUID().replace(/-/g, "").slice(0, 24)}`;
        yield ev("response.output_item.added", { output_index: messageIndex, item: { id: messageItemId, type: "message", role: "assistant", status: "in_progress", content: [] } });
      }
      textParts.push(delta.content);
      yield ev("response.output_text.delta", { item_id: messageItemId, output_index: messageIndex, content_index: 0, delta: delta.content });
    }
    for (const call of Array.isArray(delta.tool_calls) ? delta.tool_calls : []) {
      yield* closeReasoning();
      toolCalls.push(call);
      const toolIndex = parseInt(call.index || 0, 10) || 0;
      const fn = call.function && typeof call.function === "object" ? call.function : {};
      let item = fcItems.get(toolIndex);
      if (!item) {
        item = {
          itemId: `fc_${crypto.randomUUID().replace(/-/g, "").slice(0, 24)}`,
          outputIndex: nextOutputIndex++,
          callId: String(call.id || `call_${crypto.randomUUID().replace(/-/g, "").slice(0, 16)}`),
          name: String(fn.name || ""),
          args: "",
          thought_signature: call.thought_signature ? String(call.thought_signature) : null,
        };
        fcItems.set(toolIndex, item);
        yield ev("response.output_item.added", { output_index: item.outputIndex, item: { id: item.itemId, type: "function_call", call_id: item.callId, name: item.name, arguments: "", status: "in_progress" } });
      }
      if (call.thought_signature) item.thought_signature = String(call.thought_signature);
      if (fn.name && !item.name) item.name = String(fn.name);
      const fragment = typeof fn.arguments === "string" ? fn.arguments : "";
      if (fragment) {
        item.args += fragment;
        yield ev("response.function_call_arguments.delta", { item_id: item.itemId, output_index: item.outputIndex, delta: fragment });
      }
    }
  }
  } catch (err) {
    console.error("responses stream error", err?.message || err);
    yield ev("response.failed", { response: { ...baseResponse("failed"), error: { code: err?.code || "stream_error", message: String(err?.message || "Upstream stream failed.") } } });
    yield "data: [DONE]\n\n";
    return;
  }
  yield* closeReasoning();
  for (const item of [...fcItems.values()].sort((a, b) => a.outputIndex - b.outputIndex)) {
    yield ev("response.function_call_arguments.done", { item_id: item.itemId, output_index: item.outputIndex, name: item.name, arguments: item.args || "{}" });
    yield ev("response.output_item.done", { output_index: item.outputIndex, item: { id: item.itemId, type: "function_call", call_id: item.callId, name: item.name, arguments: item.args || "{}", status: "completed", ...(item.thought_signature ? { encrypted_content: item.thought_signature } : {}) } });
  }
  const assembled = {
    text: textParts.join(""),
    tool_calls: [...fcItems.entries()].sort((a, b) => a[0] - b[0]).map(([, item]) => ({
      id: item.callId,
      function: { name: item.name, arguments: item.args || "{}" },
      ...(item.thought_signature ? { thought_signature: item.thought_signature } : {}),
    })),
    usage: usage || {},
    model_id: requestedModel,
  };
  const finalResponse = responsesFromInternal(assembled, requestedModel, responseId);
  // Align completed-output item IDs with the streamed added events: strict
  // clients (Codex) track items by ID and reject mismatches.
  for (const item of fcItems.values()) {
    const target = finalResponse.output.find((i) => i.type === "function_call" && i.call_id === item.callId);
    if (target) target.id = item.itemId;
  }
  if (messageItemId) {
    const msgItem = finalResponse.output.find((i) => i.type === "message");
    if (msgItem) msgItem.id = messageItemId;
  }
  if (reasoningText) {
    finalResponse.output.unshift({ id: reasoningId, type: "reasoning", summary: [{ type: "summary_text", text: reasoningText }] });
  }
  yield ev("response.completed", { response: finalResponse });
  yield "data: [DONE]\n\n";
}

async function* streamToGeminiSSE(streamHandleOrFn, requestedModel) {
  let sawTool = false;
  let streamHandle = streamHandleOrFn;
  if (typeof streamHandleOrFn === "function") {
    try {
      streamHandle = await streamHandleOrFn();
    } catch (err) {
      console.error("gemini stream open error", err?.message || err);
      yield `data: ${JSON.stringify({ error: { code: 500, message: String(err?.message || "Upstream stream failed."), status: "INTERNAL" } })}\n\n`;
      return;
    }
  }
  try {
  for await (const chunk of iterateOpenAIChunks(streamHandle, requestedModel)) {
    const choice = Array.isArray(chunk.choices) && chunk.choices[0] ? chunk.choices[0] : {};
    const delta = choice.delta && typeof choice.delta === "object" ? choice.delta : {};
    const parts = [];
    if (delta.reasoning_content) parts.push({ text: delta.reasoning_content, thought: true });
    if (delta.content) parts.push({ text: delta.content });
    for (const call of Array.isArray(delta.tool_calls) ? delta.tool_calls : []) {
      sawTool = true;
      const fn = call.function && typeof call.function === "object" ? call.function : {};
      let args = {};
      try { args = JSON.parse(String(fn.arguments || "{}")); } catch { args = {}; }
      const part = { functionCall: { name: String(fn.name || ""), args } };
      if (call.thought_signature) part.thoughtSignature = String(call.thought_signature);
      parts.push(part);
    }
    if (!parts.length && !choice.finish_reason) continue;
    const candidate = { content: { role: "model", parts }, index: 0 };
    if (choice.finish_reason) candidate.finishReason = sawTool ? "TOOL_CALLS" : String(choice.finish_reason).toUpperCase() === "LENGTH" ? "MAX_TOKENS" : "STOP";
    const payload = { candidates: [candidate] };
    if (chunk.usage) payload.usageMetadata = chunk.usage;
    yield `data: ${JSON.stringify(payload)}\n\n`;
  }
  } catch (err) {
    console.error("gemini stream error", err?.message || err);
    yield `data: ${JSON.stringify({ error: { code: 500, message: String(err?.message || "Upstream stream failed."), status: "INTERNAL" } })}\n\n`;
  }
}

function generatorToResponse(gen, headers = {}) {
  const encoder = new TextEncoder();
  // Capture the request ALS store now: pulls happen after the handler
  // returns, outside the run() scope, and without the store subrequest
  // counting/timing silently disables itself on lazy-open streams.
  const store = requestContext.getStore();
  const withStore = (fn) => (store ? requestContext.run(store, fn) : fn());
  let pending = null;

  const stream = new ReadableStream({
    async pull(controller) {
      return withStore(async () => {
      try {
        if (!pending) pending = gen.next();
        const TIMEOUT = Symbol("keepalive-timeout");
        const raced = await Promise.race([
          pending,
          new Promise((resolve2) => setTimeout(() => resolve2(TIMEOUT), 3000)),
        ]);
        if (raced === TIMEOUT) {
          // SSE comment keepalive: ignored by all client parsers, but keeps
          // proxies/clients from treating a long thinking pause as a dead
          // connection. The pending next() continues on the following pull.
          controller.enqueue(encoder.encode(": keepalive\n\n"));
          return;
        }
        pending = null;
        if (raced.done) controller.close();
        else controller.enqueue(raced.value instanceof Uint8Array ? raced.value : encoder.encode(raced.value));
      } catch (err) {
        pending = null;
        console.error("stream translation error", err?.message || err);
        try { controller.close(); } catch { /* noop */ }
      }
      });
    },
    async cancel() {
      return withStore(async () => {
        pending = null;
        try { await gen.return?.(); } catch { /* noop */ }
      });
    },
  });

  // Cloudflare HTTP Workers remain active for streaming responses without
  // waitUntil. waitUntil does not extend the CPU-time budget and is
  // unnecessary here; the stream keeps the Worker alive while chunks flow.
  return new Response(stream, {
    status: 200,
    headers: { "content-type": "text/event-stream", "cache-control": "no-cache", "x-accel-buffering": "no", "connection": "keep-alive", "access-control-allow-origin": "*", ...headers },
  });
}

// ── Quota recovery time (no sleep — returns epoch ms when first key recovers)
// Used for fail-fast 429 Retry-After so clients control retry timing and can
// subscribe to Supabase Realtime for headroom events instead of waiting on
// a blocked Worker isolate.
function computeEarliestQuotaRecoveryMs(quotaMap, model, estTokens) {
  const now = Date.now();
  const est = Math.max(0, Math.floor(estTokens || 0));
  let earliest = null;
  const consider = (epochMs) => {
    if (Number.isFinite(epochMs) && epochMs > now && (earliest === null || epochMs < earliest)) {
      earliest = epochMs;
    }
  };
  for (const row of (quotaMap || new Map()).values()) {
    if (!row || row.advisory || !row.enabled) continue;
    let readyAt = now;
    const u = windowUsage(row, now);
    const rpmLimit = positiveInt(row.rpm_limit);
    if (rpmLimit != null && !(u.rpmReset || u.rpmUsage < rpmLimit)) {
      const start = row.rpm_window_start ? new Date(row.rpm_window_start).getTime() : null;
      readyAt = Math.max(readyAt, Number.isFinite(start) ? start + 60000 : now + 60000);
    }
    const rpdLimit = positiveInt(row.rpd_limit);
    if (rpdLimit != null && !(u.rpdReset || u.rpdUsage < rpdLimit)) {
      const start = row.rpd_window_start ? new Date(row.rpd_window_start).getTime() : null;
      readyAt = Math.max(readyAt, Number.isFinite(start) ? start + 86400000 : now + 86400000);
    }
    const effTpm = positiveInt(row.tpm_limit);
    if (effTpm != null && !(u.tpmReset || effTpm - u.tpmUsage - u.tpmReserved >= est)) {
      const start = row.tpm_window_start ? new Date(row.tpm_window_start).getTime() : null;
      readyAt = Math.max(readyAt, Number.isFinite(start) ? start + 60000 : now + 60000);
    }
    if (readyAt <= now) return now;
    consider(readyAt);
  }
  return earliest ?? null;
}

// ── Rotation executor (mirrors _route_and_call, minus profile-family fallback) ─
const AFFINITY_TTL_MS = 30 * 60 * 1000;
const affinityCache = new Map();

function affinitySessionHeader(request) {
  try {
    return (request.headers.get("x-opencode-session") || request.headers.get("x-session-id") || request.headers.get("x-session-affinity") || "").trim().slice(0, 256);
  } catch { return ""; }
}

async function affinityForRequest(request, principal, profile, model, messages) {
  if (!model?.id) return null;
  // Explicit session identity only: header-less clients keep legacy
  // rotation semantics exactly (no fingerprint binding).
  const raw = affinitySessionHeader(request);
  if (!raw) return null;
  const scope = [DEFAULT_PROJECT, profile?.id || principal?.profile_id || "shared", model.provider_key || "", model.id, raw].join("|");
  return { sessionKey: await sha256Hex(scope) };
}

async function fetchAffinity(env, sessionKey) {
  const hit = affinityCache.get(sessionKey);
  if (hit && hit.expiresAt > Date.now()) {
    return { id: hit.id || null, credential_id: hit.credentialId, expires_at: new Date(hit.expiresAt).toISOString() };
  }
  if (!env?.SUPABASE_URL) return null;
  try {
    const rows = await sbSelect(env, "ai_gateway_affinities", {
      select: "id,credential_id,expires_at",
      filters: { project_id: `eq.${DEFAULT_PROJECT}`, session_key: `eq.${sessionKey}` },
      limit: 1,
    });
    const row = rows[0];
    if (!row) return null;
    if (row.expires_at && new Date(row.expires_at).getTime() <= Date.now()) return null;
    affinityCache.set(sessionKey, {
      credentialId: row.credential_id, id: row.id || null,
      expiresAt: row.expires_at ? Date.parse(row.expires_at) : Date.now() + AFFINITY_TTL_MS,
    });
    return row;
  } catch { return null; }
}

function upsertAffinity(env, sessionKey, model, credentialId, existingId) {
  const nowIso = new Date().toISOString();
  const expIso = new Date(Date.now() + AFFINITY_TTL_MS).toISOString();
  affinityCache.set(sessionKey, { credentialId, id: existingId || null, expiresAt: Date.now() + AFFINITY_TTL_MS });
  if (existingId) {
    return sbPatchQuiet(env, "ai_gateway_affinities", existingId, {
      credential_id: credentialId, expires_at: expIso, updated_at: nowIso,
    });
  }
  return sbInsert(env, "ai_gateway_affinities", {
    id: crypto.randomUUID(), project_id: DEFAULT_PROJECT, session_key: sessionKey,
    provider_key: model.provider_key || "", model_id: String(model.id),
    credential_id: credentialId, expires_at: expIso, created_at: nowIso, updated_at: nowIso,
  }).catch(() => {});
}

async function executeWithRotation(env, { candidates, profile, invoke, preserveUpstreamStatus = false, estimatedTokens = 0, affinity = null, budgetChecked = false, providerProjectId = null }) {
  let estTokens = Math.max(0, Math.floor(estimatedTokens || 0));
  const executeStartedAt = Date.now();
  let quotaBlocked = false;
  let earliestQuotaRecoveryMs = null; // epoch ms when the first key recovers
  let lastError = null;
  let lastCategory = null;
  let sawNonOversized = false;
  let attemptsTotal = 0;
  let quotaRejections = 0;
  let quotaWaitMs = 0;
  let lastUpstreamMs = null;
  const failEvent = (outcome, code, extra = {}) => logEvent("gateway_request_failed", {
    outcome, code: code || null,
    models: candidates.map((m) => m.provider_model_id),
    estimated_tokens: estTokens,
    attempts_total: attemptsTotal,
    quota_rejections: quotaRejections,
    quota_wait_ms: quotaWaitMs,
    execute_ms: Date.now() - executeStartedAt,
    ...extra,
  });
  const pinnedCredentialId = String(profile?.credential_id || "");
  let rotation = String(profile?.credential_rotation || "round_robin");
  if (!CREDENTIAL_ROTATIONS.has(rotation)) rotation = "round_robin";

  let retried = false;
  retryLoop:
  for (;;) {
    // Pre-flight budget check: if the estimated input exceeds the tightest
    // hard budget (fresh-project TPM ceiling, or context window minus max
    // output headroom), no key rotation can make it fit without shrinking
    // history. mark as oversized; compaction is handled in the caller
    // (handleOpenAIChat) where the full payload is available.
    // Skip this check after compaction — the compacted payload may still
    // exceed the fresh-project ceiling but individual keys might have
    // enough headroom; quota enforcement handles admission per key.
    if (!budgetChecked && estTokens > 0 && candidates.length > 0) {
      const firstModel = candidates[0];
      const hint = modelTpmHint(firstModel);
      const ctxRaw = positiveInt(firstModel.context_window);
      const maxOut = positiveInt(firstModel.max_output_tokens) || 0;
      const ctxHeadroom = ctxRaw && ctxRaw > maxOut ? ctxRaw - maxOut : ctxRaw;
      const budgetVals = [hint, ctxHeadroom].filter((v) => v != null);
      const budget = budgetVals.length ? Math.min(...budgetVals) : null;
      if (budget != null && estTokens > budget) {
        sawNonOversized = false;
        break retryLoop;
      }
    }
    for (const model of candidates) {
    const spec = await resolveProvider(env, model.provider_key);
    if (!spec) continue;
    const baseUrl = await effectiveBaseUrl(env, spec, profile);
    if (!baseUrl) continue;
    // Fetch credentials + quota usage ONCE per model per request. Rotation
    // rounds then pick/mutate locally with zero extra REST round trips,
    // keeping worst-case subrequest usage far below Cloudflare's cap.
    const [credRows, quotaMap] = await Promise.all([
      listCredentialsCached(env, model.provider_key, providerProjectId).catch(() => []),
      quotaRowsForModelCached(env, model.id).catch(() => new Map()),
    ]);
    const pinnedRow = pinnedCredentialId ? (credRows.find((c) => c.id === pinnedCredentialId) || null) : null;
    const affinityRow = affinity?.sessionKey ? await fetchAffinity(env, affinity.sessionKey) : null;
    const boundCredentialId = affinityRow?.credential_id || "";
    if (!budgetChecked && estTokens > 0) {
      const hint = modelTpmHint(model);
      const ctxRaw = positiveInt(model.context_window);
      const maxOut = positiveInt(model.max_output_tokens) || 0;
      const ctxHeadroom = ctxRaw && ctxRaw > maxOut ? ctxRaw - maxOut : ctxRaw;
      const budgetVals = [hint, ctxHeadroom].filter((v) => v != null);
      const budget = budgetVals.length ? Math.min(...budgetVals) : null;
      if (budget != null && estTokens > budget) {
        continue;
      }
      sawNonOversized = true;
    } else {
      sawNonOversized = true;
    }
    const tried = new Set();
    const modelHasHints = positiveInt(model.rpm_limit) != null || positiveInt(model.rpd_limit) != null;
    const thinkingModel = supportsGeminiThinking(model.capabilities_json);

    for (let round = 0; round < MAX_KEYS_PER_MODEL; round += 1) {
      let credential = null;
      let affinityHit = false;
      if (pinnedCredentialId && !tried.has(pinnedCredentialId)) {
        const pinned = pinnedRow;
        if (pinned && normalizeProviderKey(pinned.provider_key) === normalizeProviderKey(model.provider_key) && credentialAvailable(pinned)) {
          credential = pinned;
          noteCredentialUsed(env, credential);
        } else {
          tried.add(pinnedCredentialId);
        }
      }
      if (!credential && boundCredentialId && !tried.has(boundCredentialId)) {
        const affCred = credRows.find((c) => c.id === boundCredentialId);
        if (affCred && normalizeProviderKey(affCred.provider_key) === normalizeProviderKey(model.provider_key) && credentialAvailable(affCred)) {
          credential = affCred;
          affinityHit = true;
          noteCredentialUsed(env, credential);
        }
      }
      if (!credential) {
        credential = pickCredentialFromRows(credRows, rotation, tried, model, quotaMap, estTokens);
        if (!credential) {
          logEvent("gateway_selection", {
            model: model.provider_model_id, provider: model.provider_key,
            reason: tried.size >= credRows.length && credRows.length ? "all_credentials_tried" : "no_available_credential",
            credentials_total: credRows.length,
            credentials_available: credRows.filter((c) => credentialAvailable(c)).length,
            tried: tried.size, pinned: !!pinnedCredentialId,
          });
          break;
        }
        noteCredentialUsed(env, credential);
      }
      tried.add(credential.id);

      let reserved = false;
      let quotaReason = "";
      let waitRounds = 0;
      let waitedMs = 0;
      const quotaStartedAt = Date.now();
      while (true) {
        const reservation = await reserveQuota(env, credential, model, quotaMap, estTokens);
        if (reservation.ok) {
          reserved = true;
          break;
        }
        quotaBlocked = true;
        quotaRejections += 1;
        quotaReason = reservation.reason || "";
        const rec = computeEarliestQuotaRecoveryMs(quotaMap, model, estTokens);
        if (rec != null && (earliestQuotaRecoveryMs === null || rec < earliestQuotaRecoveryMs)) {
          earliestQuotaRecoveryMs = rec;
        }
        // Only RPD exhaustion (or a disabled quota pair) rotates the key.
        if (!["rpm", "tpm", "concurrency"].includes(quotaReason)) break;
        // RPM/TPM/concurrency windows are waited out on the SAME key, bounded
        // by this request's quota wait budget.
        const requestedWait = Math.max(50, Number(reservation.waitMs) || 0);
        const remainingWait = QUOTA_WAIT_BUDGET_MS - waitedMs;
        if (waitRounds >= 4 || remainingWait <= 0 || requestedWait > remainingWait) break;
        waitRounds += 1;
        const beforeWait = Date.now();
        await sleep(requestedWait);
        const sleptMs = Date.now() - beforeWait;
        waitedMs += sleptMs;
        if (sleptMs < Math.min(requestedWait, 50) && requestedWait > 50) break;
      }
      quotaWaitMs += Date.now() - quotaStartedAt;
      if (!reserved) {
        if (quotaReason === "rpd" || quotaReason === "disabled") {
          continue; // explicit RPD rotation / disabled key
        }
        // RPM/TPM/concurrency stayed closed (or wait budget elapsed): never
        // rotate the key; fail fast with a retryable 429 and recovery time.
        const recoveryMs = earliestQuotaRecoveryMs != null
          ? earliestQuotaRecoveryMs
          : computeEarliestQuotaRecoveryMs(quotaMap, model, estTokens);
        const retryAfterMs = Math.max(1000, recoveryMs != null ? recoveryMs - Date.now() : QUOTA_WAIT_BUDGET_MS);
        logEvent("gateway_quota_blocked", {
          models: [model.provider_model_id],
          estimated_tokens: estTokens,
          quota_rejections: quotaRejections,
          quota_rejection_reason: quotaReason || null,
          retry_after_ms: retryAfterMs,
        });
        throw new HttpError(
          429,
          `API key reached its ${String(quotaReason || "quota").toUpperCase()} limit for this model; retry after the window resets.`,
          "rate_limit_error",
          "quota_exhausted",
          { retry_after_ms: retryAfterMs },
        );
      }

      let apiKey;
      try {
        apiKey = await decryptCredential(env, credential);
      } catch (err) {
        logEvent("gateway_attempt", {
          model: model.provider_model_id, provider: model.provider_key,
          credential_ref: credentialRef(credential.id), via: "primary",
          outcome: "decrypt_failed", code: "invalid_credential",
        });
        console.error("credential decrypt failed", credentialRef(credential.id), err?.message || err);
        const decErr = new ProviderError("Stored credential could not be decrypted.", { code: "invalid_credential", statusCode: 401 });
        const decision = classifyError(decErr);
        await applyFailure(env, credential, decision, decErr, model);
        settleReservation(env, credential, model, quotaMap, estTokens, null, false);
        lastError = new HttpError(502, decErr.message, "upstream_error", decErr.code);
        continue;
      }

      // One credential's worth of attempts. Transient traffic errors and
      // provider RPM/TPM throttles retry on the SAME key. Only provider
      // RPD/daily exhaustion (or an invalid key) rotates to another key.
      // Resolves {value} on success, {value:null, nextModel:true} on
      // account-wide limits, {value:null, rotateKey:true} on explicit
      // rotation, or {value:null} when same-key retries are exhausted.
      const runAttempts = async (cred, key, via = "primary") => {
        const attemptsHere = Math.max(4, 2 + (modelHasHints ? 1 : 0) + (thinkingModel ? 2 : 0));
        // Project-level quota is reserved per key attempt (same budget across
        // every key in the provider project). Successful attempts keep the
        // provisional RPM/RPD increment and reconcile TPM; failed attempts
        // roll RPM/RPD back so only successful requests count. A hedge attempt
        // reserves its own project slot and never aborts the primary.
        let projectReserved = false;
        const releaseProject = async () => {
          if (!providerProjectId || !projectReserved) return;
          projectReserved = false;
          await reconcileProjectQuota(env, providerProjectId, model.id, estTokens, null, false, false);
        };
        if (providerProjectId) {
          const proj = await reserveProjectQuota(env, providerProjectId, model.id, estTokens);
          if (!proj.ok) {
            quotaBlocked = true;
            if (proj.retryAtMs != null && (earliestQuotaRecoveryMs === null || proj.retryAtMs < earliestQuotaRecoveryMs)) {
              earliestQuotaRecoveryMs = proj.retryAtMs;
            }
            logEvent("gateway_project_quota_exhausted", {
              model: model.provider_model_id, provider: model.provider_key,
              provider_project_id: providerProjectId, estimated_tokens: estTokens,
              reason: proj.reason || null, via,
            });
            // The per-credential reservation was taken by the caller before
            // dispatching; release it (rolling back provisional RPM/RPD) since
            // the attempt never reached the provider.
            settleReservation(env, cred, model, quotaMap, estTokens, null, false);
            return { value: null, nextModel: via !== "hedge" };
          }
          projectReserved = true;
        }
        for (let attempt = 0; attempt < attemptsHere; attempt += 1) {
          if (overSubrequestBudget(36)) break;
          const attemptStartedAt = Date.now();
          attemptsTotal += 1;
          try {
            const value = await invoke(spec, key, model, baseUrl, cred);
            lastUpstreamMs = Date.now() - attemptStartedAt;
            const mapped = value?.usage ? mapUsageOpenAI(value.usage) : null;
            logEvent("gateway_attempt", {
              model: model.provider_model_id, provider: model.provider_key,
              credential_ref: credentialRef(cred.id), via, attempt: attempt + 1,
              outcome: "success", duration_ms: lastUpstreamMs,
              actual_tokens: mapped?.total_tokens ?? null,
              tokens_source: mapped ? "provider" : "estimate",
            });
            const actual = mapped ? mapped.total_tokens : estTokens;
            const respHeaders = value?.resp?.headers
              ? pickRateLimitHeaders(value.resp.headers)
              : (value?.response_headers || null);
            settleReservation(env, cred, model, quotaMap, estTokens, actual, respHeaders, true);
            // ── Project-level quota reconciliation (success) ─────────────
            if (projectReserved) {
              projectReserved = false;
              await reconcileProjectQuota(env, providerProjectId, model.id, estTokens, actual, true, false);
            }
            return { value };
          } catch (err) {
            if (!(err instanceof ProviderError)) {
              logEvent("gateway_attempt", {
                model: model.provider_model_id, provider: model.provider_key,
                credential_ref: credentialRef(cred.id), via, attempt: attempt + 1,
                outcome: "error", duration_ms: Date.now() - attemptStartedAt,
              });
              settleReservation(env, cred, model, quotaMap, estTokens, null, false);
              await releaseProject();
              throw err;
            }
            const decision = classifyError(err);
            lastCategory = decision.category;
            await applyFailure(env, cred, decision, err, model);
            const status = preserveUpstreamStatus && err.statusCode ? err.statusCode : 502;
            lastError = new HttpError(status, err.message, "upstream_error", err.code);
            const retrySameKey = decision.retryable && !decision.rotate && decision.scope !== "account";
            const outcome = decision.category === "account"
              ? "next_model"
              : decision.rotate
                ? "rotate"
                : retrySameKey ? "retry_same_key" : "permanent";
            logEvent("gateway_attempt", {
              model: model.provider_model_id, provider: model.provider_key,
              credential_ref: credentialRef(cred.id), via, attempt: attempt + 1,
              outcome,
              category: decision.category, code: err.code || null,
              status: err.statusCode || null, rotate: !!decision.rotate,
              retryable: !!decision.retryable, duration_ms: Date.now() - attemptStartedAt,
            });
            if (decision.category === "permanent") {
              settleReservation(env, cred, model, quotaMap, estTokens, null, false);
              await releaseProject();
              failEvent("upstream_error", err.code);
              throw lastError;
            }
            if (decision.category === "account") {
              // Account/org-wide limits cannot be cleared by rotating keys.
              await releaseProject();
              settleReservation(env, cred, model, quotaMap, estTokens, null, false);
              return { value: null, nextModel: true };
            }
            if (decision.rotate) {
              // Explicit rotation trigger (daily/RPD exhaustion or invalid key).
              await releaseProject();
              settleReservation(env, cred, model, quotaMap, estTokens, null, false);
              return { value: null, rotateKey: true };
            }
            if (!decision.retryable) {
              // Billing/spend blocks and other non-retryable failures surface
              // the provider response instead of burning retries.
              settleReservation(env, cred, model, quotaMap, estTokens, null, false);
              await releaseProject();
              failEvent("upstream_error", err.code);
              throw lastError;
            }
            if (attempt + 1 >= attemptsHere) break;
            // RPM/TPM throttles and temporary traffic/overload/server/
            // timeout/network errors wait on the same key, never rotate.
            let delayMs = Math.min(200 * (attempt + 1), 5000);
            if (["rpm", "tpm"].includes(decision.category) && err.retryAfter != null) {
              delayMs = Math.min(Math.max(Number(err.retryAfter), 0.05), 60) * 1000;
            } else if (thinkingModel && ["overload", "server"].includes(decision.category)) {
              delayMs = Math.min(500 * (attempt + 1), 5000);
            }
            await sleep(delayMs);
          }
        }
        settleReservation(env, cred, model, quotaMap, estTokens, null, false);
        await releaseProject();
        return { value: null };
      };

      const cancelStreamValue = (value) => {
        try { value?.resp?.body?.cancel()?.catch?.(() => {}); } catch { /* noop */ }
      };

      // Hedged first attempt (Tail-at-Scale pattern): if the primary attempt
      // has produced no result within HEDGE_DELAY_MS, launch ONE duplicate
      // on a different credential and take whichever finishes first. The
      // loser is discarded (opened streams cancelled); exactly one duplicate
      // is ever launched and it shares this request's subrequest budget.
      const runHedged = async () => {
        let primarySettled = false;
        const hedgeState = { credential: null, launched: false };
        const wrap = (p, which) => p.then(
          (v) => ({ which, ok: true, ...v }),
          (e) => ({ which, ok: false, error: e }),
        );
        const primaryWrapped = wrap(runAttempts(credential, apiKey, "primary"), 1);
        primaryWrapped.then(() => { primarySettled = true; });
        const hedgeLog = (outcome, reason) => logEvent("gateway_hedge", {
          model: model.provider_model_id, provider: model.provider_key, outcome, reason: reason || null,
        });
        const hedgeWrapped = (async () => {
          await sleep(HEDGE_DELAY_MS);
          if (primarySettled) return { which: 2, skipped: true };
          if (affinityHit) { hedgeLog("suppressed", "conversation_affinity"); return { which: 2, skipped: true }; }
          if (overSubrequestBudget(38)) { hedgeLog("suppressed", "subrequest_budget"); return { which: 2, skipped: true }; }
          if (Date.now() - lastQuota429At < 60000) { hedgeLog("suppressed", "recent_quota_429"); return { which: 2, skipped: true }; }
          const cred2 = pickCredentialFromRows(credRows, rotation, tried, model, quotaMap, estTokens);
          if (!cred2) { hedgeLog("suppressed", "no_credential"); return { which: 2, skipped: true }; }
          hedgeState.launched = true;
          hedgeState.credential = cred2;
          tried.add(cred2.id);
          noteCredentialUsed(env, cred2);
          const quotaStartedAt2 = Date.now();
          const reserved2 = await reserveQuota(env, cred2, model, quotaMap, estTokens);
          quotaWaitMs += Date.now() - quotaStartedAt2;
          if (!reserved2.ok) {
            quotaBlocked = true; quotaRejections += 1; hedgeLog("suppressed", "quota_rejected");
            const rec = computeEarliestQuotaRecoveryMs(quotaMap, model, estTokens);
            if (rec != null && (earliestQuotaRecoveryMs === null || rec < earliestQuotaRecoveryMs)) earliestQuotaRecoveryMs = rec;
            return { which: 2, skipped: true };
          }
          hedgeLog("launched", null);
          let key2;
          try {
            key2 = await decryptCredential(env, cred2);
          } catch {
            const decErr = new ProviderError("Stored credential could not be decrypted.", { code: "invalid_credential", statusCode: 401 });
            logEvent("gateway_attempt", {
              model: model.provider_model_id, provider: model.provider_key,
              credential_ref: credentialRef(cred2.id), via: "hedge", outcome: "decrypt_failed", code: "invalid_credential",
            });
            await applyFailure(env, cred2, classifyError(decErr), decErr, model);
            settleReservation(env, cred2, model, quotaMap, estTokens, null, false);
            return { which: 2, skipped: true };
          }
          return wrap(runAttempts(cred2, key2, "hedge"), 2);
        })();
        const discardLoser = (wrapped, cred) => {
          wrapped.then((out) => {
            if (out && out.ok && out.value) {
              cancelStreamValue(out.value);
              if (cred) markSuccess(env, cred);
            }
          }).catch(() => {});
        };
        const first = await Promise.race([primaryWrapped, hedgeWrapped]);
        if (first.which === 1) {
          if (hedgeState.launched) discardLoser(hedgeWrapped, hedgeState.credential);
          if (!first.ok) throw first.error;
          if (first.nextModel) return { value: null, credential, nextModel: true, hedged: hedgeState.launched };
          if (first.value) return { value: first.value, credential, nextModel: false, hedged: hedgeState.launched };
          return {
            value: null, credential, nextModel: false,
            rotateKey: !!first.rotateKey, hedged: hedgeState.launched,
          };
        }
        if (first.skipped) {
          const p = await primaryWrapped;
          if (!p.ok) throw p.error;
          if (p.nextModel) return { value: null, credential, nextModel: true, hedged: false };
          return {
            value: p.value || null, credential, nextModel: false,
            rotateKey: !p.value && !!p.rotateKey, hedged: false,
          };
        }
        // Hedge finished first.
        if (first.ok && first.value) {
          discardLoser(primaryWrapped, credential);
          return { value: first.value, credential: hedgeState.credential, nextModel: false, hedged: true };
        }
        if (first.ok && first.nextModel) {
          discardLoser(primaryWrapped, credential);
          return { value: null, credential: hedgeState.credential, nextModel: true, hedged: true };
        }
        const p = await primaryWrapped;
        if (!p.ok) throw p.error;
        if (p.nextModel) return { value: null, credential, nextModel: true, hedged: true };
        return {
          value: p.value || null, credential, nextModel: false,
          rotateKey: !p.value && (!!first.rotateKey || !!p.rotateKey), hedged: true,
        };
      };

      const hedged = await runHedged();
      if (hedged.nextModel) break;
      if (hedged.value == null) {
        // Explicit RPD/daily exhaustion rotates to the next key. Same-key
        // retry exhaustion never rotates: stop trying keys for this model.
        if (hedged.rotateKey) continue;
        break;
      }
      markSuccess(env, hedged.credential);
      if (affinity?.sessionKey && hedged.credential?.id) {
        const servedId = hedged.credential.id;
        const affOutcome = !boundCredentialId ? "bound" : servedId === boundCredentialId ? "hit" : "rebound";
        if (affOutcome !== "hit") {
          logEvent("gateway_affinity", {
            outcome: affOutcome,
            reason: affOutcome === "rebound"
              ? (quotaRejections > 0 || ["rpm", "tpm", "daily", "monthly", "credits"].includes(lastCategory) ? "quota_fallback" : "health_fallback")
              : "initial_binding",
            model: model.provider_model_id, provider: model.provider_key,
            credential_ref: credentialRef(servedId),
            previous_ref: boundCredentialId ? credentialRef(boundCredentialId) : null,
            session_key_ref: affinity.sessionKey.slice(0, 12),
          });
        }
        track(upsertAffinity(env, affinity.sessionKey, model, servedId, affinityRow?.id || null));
        if (affOutcome === "rebound") {
          hedged.value.affinity_rebound = true;
        }
      }
      logTiming({
        model: model.provider_model_id,
        provider: model.provider_key,
        estimated_tokens: estTokens,
        actual_tokens: hedged.value?.usage ? (mapUsageOpenAI(hedged.value.usage).total_tokens ?? null) : null,
        tokens_source: hedged.value?.usage ? "provider" : "estimate",
        execute_ms: Date.now() - executeStartedAt,
        total_ms: requestStartedAt() ? Date.now() - requestStartedAt() : null,
        preflight_ms: requestStartedAt() ? executeStartedAt - requestStartedAt() : null,
        upstream_ms: lastUpstreamMs,
        quota_wait_ms: quotaWaitMs,
        quota_rejections: quotaRejections,
        attempts_total: attemptsTotal,
        affinity_hit: affinityHit,
        hedged: !!hedged.hedged,
      });
      return { result: hedged.value, model, credential: hedged.credential };
    }
  }

  // All models exhausted. Fail-fast: no server-side sleep. Return 429
  // immediately with Retry-After so the client (OpenCode/Codex/Flutter)
  // controls retry timing and can subscribe to Supabase Realtime for
  // millisecond-level "headroom available" events instead of waiting on
  // a blocked Worker isolate.
  if (!retried && quotaBlocked && earliestQuotaRecoveryMs != null) {
    const retryAfterMs = Math.max(1000, earliestQuotaRecoveryMs - Date.now());
    const retryAfterSeconds = Math.ceil(retryAfterMs / 1000);
    failEvent("quota_exhausted", "quota_exhausted", { retry_after_ms: retryAfterMs });
    logEvent("gateway_quota_blocked", {
      models: candidates.map((m) => m.provider_model_id),
      estimated_tokens: estTokens,
      quota_rejections: quotaRejections,
      retry_after_ms: retryAfterMs,
      earliest_recovery_ms: earliestQuotaRecoveryMs,
      fail_fast: true,
    });
    throw new HttpError(
      429,
      `All available accounts have reached their quota for this model. Retry in ${retryAfterSeconds}s.`,
      "rate_limit_error",
      "quota_exhausted",
      { retry_after_ms: retryAfterMs },
    );
  }

  break retryLoop;
  }

  if (!sawNonOversized && candidates.length > 0) {
    failEvent("oversized", "context_too_large_for_quota");
    throw new HttpError(413, `Request input is approximately ${estTokens} tokens, exceeding the per-project TPM limit for this model. Start a new session or shrink the context.`, "invalid_request_error", "context_too_large_for_quota");
  }
  if (quotaBlocked) {
    const fallbackRetryAfterMs = earliestQuotaRecoveryMs != null ? Math.max(1000, earliestQuotaRecoveryMs - Date.now()) : 30000;
    failEvent("quota_exhausted", "quota_exhausted", { retry_after_ms: fallbackRetryAfterMs });
    logEvent("gateway_quota_blocked", {
      models: candidates.map((m) => m.provider_model_id),
      estimated_tokens: estTokens,
      quota_rejections: quotaRejections,
      retry_after_ms: fallbackRetryAfterMs,
      earliest_recovery_ms: earliestQuotaRecoveryMs,
    });
    throw new HttpError(429, "All available accounts have reached their configured RPM/RPD limit for this model.", "rate_limit_error", "quota_exhausted", { retry_after_ms: fallbackRetryAfterMs });
  }
  if (lastError && ["rpm", "tpm", "daily", "monthly", "credits"].includes(lastCategory)) {
    // Every tried key was quota-limited (e.g. Gemini free-tier TPM): say so
    // plainly with a retryable 429 instead of an opaque no-capacity 503.
    failEvent("quota_exhausted", "quota_exhausted");
    throw new HttpError(429, `All available accounts have reached their ${lastCategory} limit for this model. Please retry shortly.`, "rate_limit_error", "quota_exhausted");
  }
  if (lastError) { failEvent("upstream_error", lastError.code); throw lastError; }
  failEvent("no_capacity", "no_capacity");
  throw new HttpError(503, "No upstream account is available for this model.", "server_error", "no_capacity");
}

// ── Response builders ────────────────────────────────────────────────────────
function chatCompletionResponse(requestedModel, response, servedModel) {
  const message = { role: "assistant", content: response.text || "" };
  const calls = (response.tool_calls || []).filter((c) => c && typeof c === "object");
  if (calls.length) {
    message.tool_calls = calls.map((call) => {
      const fn = call.function && typeof call.function === "object" ? call.function : call;
      const entry = {
        id: String(call.id || `call_${crypto.randomUUID().replace(/-/g, "").slice(0, 16)}`),
        type: "function",
        function: {
          name: String(fn.name || ""),
          arguments: String(fn.arguments ?? JSON.stringify(fn.args || {})),
        },
      };
      if (call.thought_signature) entry.thought_signature = call.thought_signature;
      return entry;
    });
  }
  return {
    id: `chatcmpl-${crypto.randomUUID().replace(/-/g, "")}`,
    object: "chat.completion",
    created: Math.floor(Date.now() / 1000),
    model: requestedModel || servedModel.provider_model_id,
    choices: [{ index: 0, message, finish_reason: calls.length ? "tool_calls" : "stop" }],
    usage: mapUsageOpenAI(response.usage),
  };
}

function modelsListPayload(records) {
  return {
    object: "list",
    data: records.map((row) => {
      const ctx = row.context_window;
      const maxOut = row.max_output_tokens;
      const entry = {
        id: row.provider_model_id,
        object: "model",
        created: row.discovered_at ? Math.floor(new Date(row.discovered_at).getTime() / 1000) : 0,
        owned_by: row.provider_key,
        display_name: row.display_name || row.provider_model_id,
      };
      if (ctx != null) {
        entry.context_length = ctx;
        entry.context_window = ctx;
        entry.max_input_tokens = ctx;
      }
      if (maxOut != null) entry.max_output_tokens = maxOut;
      if (ctx != null || maxOut != null) {
        const limit = {};
        if (ctx != null) limit.context = ctx;
        if (maxOut != null) limit.output = maxOut;
        entry.limit = limit;
      }
      return entry;
    }),
  };
}

function handleCapabilities() {
  return jsonResponse({
    gateway: "agentmesh",
    version: 1,
    protocols: {
      openai_chat: { endpoint: "/v1/chat/completions", streaming: true, tools: true, finish_reasons: ["stop", "length", "tool_calls", "content_filter"] },
      openai_responses: { endpoint: "/v1/responses", streaming: true, tools: true, reasoning_items: true, previous_response_id: "client-managed-history" },
      anthropic_messages: { endpoint: "/v1/messages", streaming: true, tools: true, thinking_signatures: true },
      gemini_native: { endpoints: ["/v1/models/{model}:generateContent", "/v1/models/{model}:streamGenerateContent", "/v1beta/models/{model}:generateContent", "/v1beta/models/{model}:streamGenerateContent"], streaming: true, tools: true, thought_signatures: "preserved" },
    },
    endpoints: {
      models: "/v1/models",
      gemini_models: "/v1beta/models",
      capabilities: "/v1/capabilities",
      health: "/healthz",
      gateway_health: "/v1/gateway/health",
      diagnostics: "/v1/gateway/diagnostics",
      bridge: "/v1/bridge/{provider}",
      profile_base: "/p/{project_id}/{profile_slug}/v1",
    },
    auth: { bearer: true, api_key_header: true, profile_tokens: true },
  });
}

function geminiErrorResponse(err) {
  const status = err instanceof HttpError ? err.status : 500;
  const grpc = { 400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND", 429: "RESOURCE_EXHAUSTED" }[status] || (status >= 500 ? "INTERNAL" : "UNKNOWN");
  return jsonResponse({ error: { code: status, message: String(err?.message || "Internal error"), status: grpc } }, status, httpErrorHeaders(err));
}

async function handleGeminiModelsList(env, principal, profileRoute) {
  try {
    let records;
    if (profileRoute) {
      const ctx = await resolveGatewayContext(env, principal, "", profileRoute);
      records = ctx.candidates;
    } else if (principal.profile_id) {
      records = [(await profileTokenModel(env, principal)).model];
    } else {
      records = (await listAllModels(env)).filter((m) => m.enabled);
    }
    return jsonResponse({
      models: records.map((m) => ({
        name: `models/${cleanModelId(m.provider_model_id)}`,
        baseModelId: cleanModelId(m.provider_model_id),
        displayName: m.display_name || m.provider_model_id,
        ...(m.context_window != null ? { inputTokenLimit: m.context_window } : {}),
        ...(m.max_output_tokens != null ? { outputTokenLimit: m.max_output_tokens } : {}),
        supportedGenerationMethods: ["generateContent", "streamGenerateContent"],
      })),
      nextPageToken: null,
    });
  } catch (err) {
    return geminiErrorResponse(err);
  }
}

async function handleDiagnostics(request, env, principal, profileRoute) {
  const body = (await readJsonBody(request)) || {};
  const started = Date.now();
  const checks = [{ name: "authentication", status: "pass", detail: `principal kind=${principal.kind}, scopes=${(principal.scopes || []).join(",")}` }];
  let model = null;
  try {
    const ctx = await resolveGatewayContext(env, principal, String(body.model || ""), profileRoute);
    model = ctx.candidates?.[0] || null;
    checks.push({ name: "model_resolution", status: model ? "pass" : "fail", detail: model ? model.provider_model_id : "no candidate model" });
    if (model) {
      const spec = await resolveProvider(env, model.provider_key);
      checks.push({ name: "provider_adapter", status: spec ? "pass" : "fail", detail: spec ? `${spec.key} (${spec.adapter})` : "provider not configured" });
      const baseUrl = spec ? await effectiveBaseUrl(env, spec, ctx.profile) : "";
      checks.push({ name: "provider_base_url", status: baseUrl ? "pass" : "fail", detail: baseUrl ? "configured" : "missing" });
      const creds = await listCredentialsCached(env, model.provider_key, ctx.providerProjectId).catch(() => []);
      const available = creds.filter((c) => credentialAvailable(c)).length;
      checks.push({ name: "credentials_available", status: available ? "pass" : "warn", detail: `${available}/${creds.length} available` });
      try {
        const qmap = await quotaRowsForModelCached(env, model.id);
        const tpmModelHint = modelTpmHint(model);
        let minRemaining = null;
        let effLimit = tpmModelHint;
        for (const cred of creds.filter((c) => credentialAvailable(c))) {
          const entry = qmap.get(cred.id);
          const lim = positiveInt(entry?.tpm_limit) ?? tpmModelHint;
          if (lim == null) continue;
          effLimit = lim;
          const u = entry ? windowUsage(entry, Date.now()) : { tpmUsage: 0, tpmReserved: 0 };
          const remaining = lim - (u.tpmUsage + u.tpmReserved + inFlightFor(cred.id, model.id));
          if (minRemaining == null || remaining < minRemaining) minRemaining = remaining;
        }
        if (minRemaining != null) {
          checks.push({
            name: "token_quota_headroom",
            status: minRemaining > 0 ? "pass" : "warn",
            detail: `min remaining TPM ${Math.max(0, minRemaining)} across available keys (limit ${effLimit}/min/key)`,
          });
        }
      } catch { /* headroom is advisory */ }
      if (body.live && spec) {
        const liveStarted = Date.now();
        try {
          const payload = { messages: [{ role: "user", content: "Reply with exactly OK." }], prompt: "", options: { max_tokens: 16 }, stream: false, tools: [] };
          const invoke = async (s, k, m, b) => callProviderChat(s, k, m, payload, b);
          const { result } = await executeWithRotation(env, { candidates: ctx.candidates, profile: ctx.profile, invoke });
          checks.push({ name: "live_completion", status: "pass", detail: `finish=${result.tool_calls?.length ? "tool_calls" : "stop"} latency_ms=${Date.now() - liveStarted}` });
        } catch (liveErr) {
          checks.push({ name: "live_completion", status: "fail", detail: String(liveErr?.message || liveErr).slice(0, 300) });
        }
      } else {
        checks.push({ name: "live_completion", status: "warn", detail: "skipped (send {\"live\": true} to probe the provider)" });
      }
    }
  } catch (err) {
    checks.push({ name: "model_resolution", status: "fail", detail: String(err?.message || err).slice(0, 300) });
  }
  const ok = checks.every((c) => c.status !== "fail");
  return jsonResponse({
    status: ok ? "ok" : "degraded",
    model: model?.provider_model_id || null,
    checks,
    latency_ms: Date.now() - started,
  }, ok ? 200 : 503);
}

const modelsResponseCache = new Map();
function cachedModelsPayload(key, producer) {
  const hit = modelsResponseCache.get(key);
  if (hit && hit.expires > Date.now()) return hit.payload;
  return producer().then((payload) => {
    modelsResponseCache.set(key, { expires: Date.now() + 300000, payload });
    return payload;
  });
}

// ── Handlers ─────────────────────────────────────────────────────────────────
function openAIError(env, err) {
  if (err instanceof HttpError) {
    return jsonResponse({ error: { message: err.message, type: err.type, code: err.code } }, err.status, httpErrorHeaders(err));
  }
  console.error("gateway error", err?.message || err);
  return jsonResponse({ error: { message: `Gateway error: ${err?.message || "Internal server error"}`, type: "server_error", code: "server_error" } }, 500);
}

function anthropicError(env, err) {
  if (err instanceof HttpError) {
    return jsonResponse(anthropicErrorBody(err.status, err.message, err.code), err.status, httpErrorHeaders(err));
  }
  console.error("anthropic gateway error", err?.message || err);
  return jsonResponse(anthropicErrorBody(500, `Gateway error: ${err?.message || "Internal server error"}`, "server_error"), 500);
}

async function readJsonBody(request) {
  try {
    const body = await request.json();
    if (!body || typeof body !== "object" || Array.isArray(body)) return null;
    return body;
  } catch { return null; }
}

async function handleModels(env, principal) {
  if (principal.profile_id) {
    const scoped = await profileTokenModel(env, principal);
    const payload = await cachedModelsPayload(`scoped:${principal.profile_id}`, async () => modelsListPayload([scoped.model]));
    return jsonResponse(payload);
  }
  const payload = await cachedModelsPayload("all", async () => {
    const rows = (await listAllModels(env)).filter((m) => m.enabled);
    return modelsListPayload(rows);
  });
  return jsonResponse(payload);
}

async function handleProfileModels(env, principal, projectId, slug) {
  if (projectId !== DEFAULT_PROJECT) {
    return jsonResponse({ error: { message: "Profile not found.", type: "invalid_request_error", code: "profile_not_found" } }, 404);
  }
  const profile = await getProfileBySlug(env, projectId, slug);
  if (!profile || !profile.enabled || !profile.model_id) {
    return jsonResponse({ error: { message: "Profile not found.", type: "invalid_request_error", code: "profile_not_found" } }, 404);
  }
  if (principal.profile_id && String(principal.profile_id) !== String(profile.id)) {
    return jsonResponse({ error: { message: "This token is scoped to a different profile.", type: "invalid_request_error", code: "profile_not_allowed" } }, 403);
  }
  const model = await getModelById(env, profile.model_id);
  if (!model || !model.enabled) {
    return jsonResponse({ error: { message: "Profile model is unavailable.", type: "invalid_request_error", code: "model_unavailable" } }, 404);
  }
  const payload = await cachedModelsPayload(`profile:${projectId}:${slug}`, async () => modelsListPayload([model]));
  return jsonResponse(payload);
}

const STRUCTURAL_KEYS = new Set(["messages", "model", "stream", "tools", "extra_body"]);

function buildOpenAIPayload(body) {
  const options = {};
  for (const [k, v] of Object.entries(body)) if (!STRUCTURAL_KEYS.has(k) && v != null) options[k] = v;
  const extra = body.extra_body;
  if (extra && typeof extra === "object" && !Array.isArray(extra)) {
    for (const [k, v] of Object.entries(extra)) if (v != null) options[k] = v;
  }
  return { messages: body.messages || [], prompt: "", options, stream: false, tools: body.tools || [] };
}

async function handleOpenAIChat(request, env, principal, profileRoute) {
  const body = await readJsonBody(request);
  if (!body) return jsonResponse({ error: { message: "Request body must be valid JSON.", type: "invalid_request_error", code: "invalid_request_error" } }, 400);
  const streaming = !!body.stream;
  const executionMode = extractExecutionMode(request);
  const idempotencyKey = extractIdempotencyKey(request);
  const requestId = extractRequestId(request);
  const trackSupervisor = Boolean(idempotencyKey || executionMode === EXECUTION_MODE.RECOVERABLE_JOB || env?.SUPERVISOR_DO);
  let sup = null;
  let supCtx = null;

  try {
    const ctx = await resolveGatewayContext(env, principal, String(body.model || ""), profileRoute);

    if (trackSupervisor) {
      sup = createSupervisorForEnv(env);
      const started = await sup.recovery.beginRequest({
        requestId,
        projectId: profileRoute?.[0] || DEFAULT_PROJECT,
        idempotencyKey,
        executionMode,
        protocol: "openai_chat",
        requestedModel: String(body.model || ""),
        providerKey: ctx.candidates?.[0]?.provider_key || "",
      });
      if (started.duplicate) {
        return buildReplayResponse(started.record, started.backend);
      }
      if (started.ambiguous) {
        return jsonResponse({
          error: {
            message: "Supervisor state write had an ambiguous outcome. Automatic execution halted to prevent duplicate billing.",
            type: "server_error",
            code: "supervisor_outcome_unknown",
            request_id: requestId,
          },
        }, 503, supervisorHeaders({ requestId, backend: started.backend, executionMode }));
      }
      supCtx = {
        requestId: started.record?.request_id || requestId,
        backend: started.backend,
        fencingToken: started.record?.fencing_token || 1,
        executionMode,
      };
      // Mark running asynchronously before provider dispatch so recovery knows
      // a provider call may have been accepted.
      if (idempotencyKey || executionMode === EXECUTION_MODE.RECOVERABLE_JOB) {
        await sup.recovery.markRunning(supCtx.requestId, {
          fencingToken: supCtx.fencingToken,
          providerKey: ctx.candidates?.[0]?.provider_key || "",
        }).catch(() => {});
      }
    }

    // In live streaming mode, cancel upstream when the client disconnects.
    // In recoverable job mode, keep the request decoupled from client abort.
    const upstreamSignal = executionMode === EXECUTION_MODE.LIVE_STREAM ? request.signal : null;
    const reqHeaders = supervisorHeaders(supCtx);

    // Streaming must preserve request options exactly like non-streaming
    // (reasoning_effort / thinkingConfig / extra_body / temperature …):
    // dropping them silently disabled Gemini thought summaries and effort
    // control for every streaming OpenCode/Codex session.
    let payload = buildOpenAIPayload(body);
    payload.stream = streaming;
    const affinity = await affinityForRequest(request, principal, ctx.profile, ctx.candidates?.[0], payload.messages);
    const invoke = async (spec, apiKey, model, baseUrl) => {
      if (streaming) return await openUpstreamStream(spec, apiKey, model, payload, baseUrl, body, { signal: upstreamSignal });
      return await callProviderChat(spec, apiKey, model, payload, baseUrl);
    };
    const execOpts = { candidates: ctx.candidates, profile: ctx.profile, invoke, estimatedTokens: estimateTokens(payload), affinity, providerProjectId: ctx.providerProjectId };
    const resumeExecutor = async (newPayload) => {
      const execOpts2 = { candidates: ctx.candidates, profile: ctx.profile, invoke: (spec, apiKey, model, baseUrl) => openUpstreamStream(spec, apiKey, model, newPayload, baseUrl, body, { signal: upstreamSignal }), estimatedTokens: estimateTokens(newPayload), affinity, providerProjectId: ctx.providerProjectId };
      const rotationResult = await executeWithRotation(env, execOpts2);
      return rotationResult.result;
    };
    const streamHooks = supCtx ? {
      onFirstToken: (ttftMs) => {
        // Keep per-token path write-free: log TTFT without writing to DO/KV/Supabase.
        logEvent("supervisor_ttft", { request_id: supCtx.requestId, supervisor_backend: supCtx.backend, ttft_ms: ttftMs });
      },
      onComplete: ({ outcome, usage, ttftMs, durationMs, finishReason, lastSeq, errorCode, errorMessage }) => {
        const definitePreFlightFailure =
          outcome === "open_error" &&
          errorCode &&
          !["timeout", "provider_unavailable"].includes(errorCode);
        const providerStatus = outcome === "completed"
          ? PROVIDER_STATUS.COMPLETED
          : outcome === "cancelled"
            ? PROVIDER_STATUS.CANCELLED
            : definitePreFlightFailure
              ? PROVIDER_STATUS.FAILED
              : PROVIDER_STATUS.UNKNOWN;
        const deliveryStatus = outcome === "completed"
          ? DELIVERY_STATUS.DELIVERED
          : outcome === "cancelled"
            ? (executionMode === EXECUTION_MODE.RECOVERABLE_JOB ? DELIVERY_STATUS.RECOVERABLE : DELIVERY_STATUS.DISCONNECTED)
            : DELIVERY_STATUS.FAILED;
        if (idempotencyKey || executionMode === EXECUTION_MODE.RECOVERABLE_JOB || outcome !== "completed") {
          track(sup.recovery.finalizeSafely(supCtx.requestId, {
            fencingToken: supCtx.fencingToken,
            providerStatus,
            finishReason,
            usage,
            ttftMs,
            totalMs: durationMs,
            lastSeq,
            deliveryStatus,
            disconnectReason: outcome === "cancelled" ? "client_disconnected" : null,
            errorCode: errorCode || null,
            errorMessage: errorMessage || null,
          }));
        }
      },
    } : {};
    let result;
    let served;
    try {
      if (streaming) {
        const specs = [];
        for (const c of ctx.candidates) specs.push(await resolveProvider(env, c.provider_key));
        const rawPossible = ctx.candidates.length > 0 && specs.every((s) => s && s.adapter === "openai_compatible");
        if (!rawPossible) {
          // Translated streaming (e.g. Gemini/Anthropic upstream): open lazily
          // after the initial role chunk so slow-thinking upstreams don't stall
          // response headers and trip client stream watchdogs.
          return generatorToResponse(streamToOpenAISSE(
            async () => (await executeWithRotation(env, execOpts)).result,
            ctx.responseModel,
            { resumeExecutor, resumePayload: payload, ...streamHooks },
          ), reqHeaders);
        }
        const { result: r } = await executeWithRotation(env, execOpts);
        if (r.adapter === "openai_compatible") {
          return new Response(r.resp.body, {
            status: 200,
            headers: { "content-type": "text/event-stream", "cache-control": "no-cache", "x-accel-buffering": "no", "access-control-allow-origin": "*", ...reqHeaders },
          });
        }
        return generatorToResponse(streamToOpenAISSE(r, ctx.responseModel, streamHooks), reqHeaders);
      }
      const rotationResult = await executeWithRotation(env, execOpts);
      result = rotationResult.result;
      served = rotationResult.model;
    } catch (err) {
      // Only compact on quota/oversize errors; try all keys first before
      // shrinking history. If compaction produces a smaller payload, retry
      // once with the compacted history.
      if (err.code === "quota_exhausted" || err.code === "context_too_large_for_quota") {
        const comp = await maybeCompactPayload(env, payload, ctx.candidates?.[0]);
        if (comp.compacted) {
          payload = comp.payload;
          execOpts.estimatedTokens = estimateTokens(payload);
        }
        execOpts.budgetChecked = true; // skip pre-flight budget check after compaction attempt
        if (streaming) {
          const specs = [];
          for (const c of ctx.candidates) specs.push(await resolveProvider(env, c.provider_key));
          const rawPossible = ctx.candidates.length > 0 && specs.every((s) => s && s.adapter === "openai_compatible");
          if (!rawPossible) {
            return generatorToResponse(streamToOpenAISSE(
              async () => (await executeWithRotation(env, execOpts)).result,
              ctx.responseModel,
              { resumeExecutor, resumePayload: payload, ...streamHooks },
            ), reqHeaders);
          }
          const { result: r } = await executeWithRotation(env, execOpts);
          if (r.adapter === "openai_compatible") {
            return new Response(r.resp.body, {
              status: 200,
              headers: { "content-type": "text/event-stream", "cache-control": "no-cache", "x-accel-buffering": "no", "access-control-allow-origin": "*", ...reqHeaders },
            });
          }
          return generatorToResponse(streamToOpenAISSE(r, ctx.responseModel, streamHooks), reqHeaders);
        }
        const rotationResult2 = await executeWithRotation(env, execOpts);
        result = rotationResult2.result;
        served = rotationResult2.model;
      } else {
        throw err;
      }
    }
    const responsePayload = chatCompletionResponse(ctx.responseModel, result, served);
    if (supCtx && sup) {
      const assistantText = responsePayload?.choices?.[0]?.message?.content ?? null;
      const fin = await sup.recovery.finalizeSafely(supCtx.requestId, {
        fencingToken: supCtx.fencingToken,
        providerStatus: PROVIDER_STATUS.COMPLETED,
        resultText: typeof assistantText === "string" ? assistantText : null,
        resultJson: responsePayload,
        finishReason: responsePayload?.choices?.[0]?.finish_reason || "stop",
        usage: responsePayload?.usage || null,
        totalMs: requestStartedAt() ? Date.now() - requestStartedAt() : null,
        deliveryStatus: DELIVERY_STATUS.DELIVERED,
      });
      if (fin?.record) {
        reqHeaders["x-provider-status"] = fin.record.provider_status;
        reqHeaders["x-persistence-status"] = fin.record.persistence_status;
        reqHeaders["x-delivery-status"] = fin.record.delivery_status;
      }
    }
    return jsonResponse(responsePayload, 200, reqHeaders);
  } catch (err) {
    if (supCtx && sup) {
      const ambiguous = err?.code === "timeout" || err?.code === "provider_unavailable";
      track(sup.recovery.finalizeSafely(supCtx.requestId, {
        fencingToken: supCtx.fencingToken,
        providerStatus: ambiguous ? PROVIDER_STATUS.UNKNOWN : PROVIDER_STATUS.FAILED,
        errorCode: err?.code || "server_error",
        errorMessage: String(err?.message || err).slice(0, 500),
        deliveryStatus: DELIVERY_STATUS.FAILED,
      }));
    }
    return openAIError(env, err);
  }
}

function anthropicForwardHeaders(request) {
  const headers = {};
  for (const [k, v] of request.headers.entries()) {
    const low = k.toLowerCase();
    if (["anthropic-version", "anthropic-beta", "anthropic-workspace-id"].includes(low) || low.startsWith("x-claude-code-")) {
      headers[low] = v;
    }
  }
  return headers;
}

async function handleAnthropicMessages(request, env, principal, profileRoute) {
  const body = await readJsonBody(request);
  if (!body) return jsonResponse(anthropicErrorBody(400, "Request body must be valid JSON.", "invalid_request_error"), 400);
  const streaming = !!body.stream;
  const forwardHeaders = anthropicForwardHeaders(request);
  const executionMode = extractExecutionMode(request);
  const idempotencyKey = extractIdempotencyKey(request);
  const requestId = extractRequestId(request);
  const trackSupervisor = Boolean(idempotencyKey || executionMode === EXECUTION_MODE.RECOVERABLE_JOB || env?.SUPERVISOR_DO);
  let sup = null;
  let supCtx = null;
  try {
    const ctx = await resolveGatewayContext(env, principal, String(body.model || ""), profileRoute);
    if (trackSupervisor) {
      sup = createSupervisorForEnv(env);
      const started = await sup.recovery.beginRequest({
        requestId,
        projectId: profileRoute?.[0] || DEFAULT_PROJECT,
        idempotencyKey,
        executionMode,
        protocol: "anthropic_messages",
        requestedModel: String(body.model || ""),
        providerKey: ctx.candidates?.[0]?.provider_key || "",
      });
      if (started.duplicate) {
        return buildReplayResponse(started.record, started.backend);
      }
      if (started.ambiguous) {
        return jsonResponse(anthropicErrorBody(503, "Supervisor state write had an ambiguous outcome. Automatic execution halted to prevent duplicate billing.", "api_error"), 503, supervisorHeaders({ requestId, backend: started.backend, executionMode }));
      }
      supCtx = {
        requestId: started.record?.request_id || requestId,
        backend: started.backend,
        fencingToken: started.record?.fencing_token || 1,
        executionMode,
      };
      if (idempotencyKey || executionMode === EXECUTION_MODE.RECOVERABLE_JOB) {
        await sup.recovery.markRunning(supCtx.requestId, {
          fencingToken: supCtx.fencingToken,
          providerKey: ctx.candidates?.[0]?.provider_key || "",
        }).catch(() => {});
      }
    }
    const reqHeaders = supervisorHeaders(supCtx);
    const specs = [];
    for (const c of ctx.candidates) specs.push(await resolveProvider(env, c.provider_key));
    const rawUpstream = ctx.candidates.length > 0 && specs.every((s) => s && s.adapter === "anthropic");
    const internal = anthropicPayload(body);
    const affinity = await affinityForRequest(request, principal, ctx.profile, ctx.candidates?.[0], internal.messages);

    const invoke = async (spec, apiKey, model, baseUrl) => {
      if (rawUpstream) {
        if (streaming) {
          const raw = { ...body };
          for (const k of Object.keys(raw)) if (raw[k] == null) delete raw[k];
          raw.model = cleanModelId(model.provider_model_id);
          const resp = await fetchUpstream(spec, apiKey, `${baseUrl}/messages`, raw, { extraHeaders: forwardHeaders, stream: true });
          return { kind: "rawStream", resp };
        }
        return await callRawAnthropic(spec, apiKey, model, body, baseUrl, forwardHeaders);
      }
      if (streaming) return await openUpstreamStream(spec, apiKey, model, internal, baseUrl, body);
      return await callProviderChat(spec, apiKey, model, internal, baseUrl);
    };

    const execOpts = {
      candidates: ctx.candidates,
      profile: ctx.profile,
      invoke,
      preserveUpstreamStatus: true,
      estimatedTokens: estimateTokens(internal),
      affinity,
      providerProjectId: ctx.providerProjectId,
    };

    const finalizeNonStream = async (finishReason, usage, resultText = null, resultJson = null) => {
      if (!supCtx || !sup) return;
      const fin = await sup.recovery.finalizeSafely(supCtx.requestId, {
        fencingToken: supCtx.fencingToken,
        providerStatus: PROVIDER_STATUS.COMPLETED,
        resultText,
        resultJson,
        finishReason: finishReason || "end_turn",
        usage: usage || null,
        totalMs: requestStartedAt() ? Date.now() - requestStartedAt() : null,
        deliveryStatus: DELIVERY_STATUS.DELIVERED,
      });
      if (fin?.record) {
        reqHeaders["x-provider-status"] = fin.record.provider_status;
        reqHeaders["x-persistence-status"] = fin.record.persistence_status;
        reqHeaders["x-delivery-status"] = fin.record.delivery_status;
      }
    };

    let result;
    try {
      if (streaming && !rawUpstream) {
        return generatorToResponse(streamToAnthropicSSE(
          async () => (await executeWithRotation(env, execOpts)).result,
          ctx.responseModel,
        ), reqHeaders);
      }

      const { result: r } = await executeWithRotation(env, execOpts);
      result = r;

    } catch (err) {
      // Only compact on quota/oversize errors; try all keys first
      if (err.code === "quota_exhausted" || err.code === "context_too_large_for_quota") {
        const comp = await maybeCompactPayload(env, internal, ctx.candidates?.[0]);
        if (comp.compacted) {
          internal.messages = comp.payload.messages;
          execOpts.estimatedTokens = estimateTokens(internal);
          if (streaming && !rawUpstream) {
            return generatorToResponse(streamToAnthropicSSE(
              async () => (await executeWithRotation(env, execOpts)).result,
              ctx.responseModel,
            ), reqHeaders);
          }
          const { result: r2 } = await executeWithRotation(env, execOpts);
          result = r2;
        } else {
          throw err;
        }
      } else {
        throw err;
      }
    }

    if (streaming) {
      if (rawUpstream) {
        return new Response(result.resp.body, {
          status: 200,
          headers: { "content-type": "text/event-stream", "cache-control": "no-cache", "x-accel-buffering": "no", "access-control-allow-origin": "*", ...reqHeaders },
        });
      }
      return generatorToResponse(streamToAnthropicSSE(result, ctx.responseModel), reqHeaders);
    }
    if (rawUpstream) {
      let parsed = null;
      try { parsed = JSON.parse(result.text); } catch {}
      await finalizeNonStream(parsed?.stop_reason, parsed?.usage, null, parsed);
      return new Response(result.text, { status: 200, headers: { "content-type": "application/json", "access-control-allow-origin": "*", ...result.headers, ...reqHeaders } });
    }
    const respObj = anthropicResponseObject(ctx.responseModel, result);
    await finalizeNonStream(respObj?.stop_reason, respObj?.usage, null, respObj);
    return jsonResponse(respObj, 200, reqHeaders);
  } catch (err) {
    if (supCtx && sup) {
      const ambiguous = err?.code === "timeout" || err?.code === "provider_unavailable";
      track(sup.recovery.finalizeSafely(supCtx.requestId, {
        fencingToken: supCtx.fencingToken,
        providerStatus: ambiguous ? PROVIDER_STATUS.UNKNOWN : PROVIDER_STATUS.FAILED,
        errorCode: err?.code || "server_error",
        errorMessage: String(err?.message || err).slice(0, 500),
        deliveryStatus: DELIVERY_STATUS.FAILED,
      }));
    }
    return anthropicError(env, err);
  }
}

async function handleAnthropicCountTokens(request, env, principal, profileRoute) {
  const body = (await readJsonBody(request)) || {};
  try {
    await resolveGatewayContext(env, principal, String(body.model || ""), profileRoute);
  } catch (err) {
    return anthropicError(env, err);
  }
  const payload = anthropicPayload(body);
  let text = "";
  for (const message of payload.messages) {
    if (message && Array.isArray(message.content)) {
      for (const part of message.content) if (part && typeof part.text === "string") text += part.text;
    }
  }
  return jsonResponse({ input_tokens: Math.max(1, Math.floor(text.length / 4)) });
}

async function handleResponses(request, env, principal, profileRoute) {
  const body = await readJsonBody(request);
  if (!body) return jsonResponse({ error: { message: "Request body must be valid JSON.", type: "invalid_request_error", code: "invalid_request_error" } }, 400);
  const streaming = !!body.stream;
  const executionMode = extractExecutionMode(request);
  const idempotencyKey = extractIdempotencyKey(request);
  const requestId = extractRequestId(request);
  const trackSupervisor = Boolean(idempotencyKey || executionMode === EXECUTION_MODE.RECOVERABLE_JOB || env?.SUPERVISOR_DO);
  let sup = null;
  let supCtx = null;
  try {
    const ctx = await resolveGatewayContext(env, principal, String(body.model || ""), profileRoute);
    if (trackSupervisor) {
      sup = createSupervisorForEnv(env);
      const started = await sup.recovery.beginRequest({
        requestId,
        projectId: profileRoute?.[0] || DEFAULT_PROJECT,
        idempotencyKey,
        executionMode,
        protocol: "openai_responses",
        requestedModel: String(body.model || ""),
        providerKey: ctx.candidates?.[0]?.provider_key || "",
      });
      if (started.duplicate) return buildReplayResponse(started.record, started.backend);
      if (started.ambiguous) {
        return jsonResponse({
          error: {
            message: "Supervisor state write had an ambiguous outcome. Automatic execution halted to prevent duplicate billing.",
            type: "server_error",
            code: "supervisor_outcome_unknown",
            request_id: requestId,
          },
        }, 503, supervisorHeaders({ requestId, backend: started.backend, executionMode }));
      }
      supCtx = {
        requestId: started.record?.request_id || requestId,
        backend: started.backend,
        fencingToken: started.record?.fencing_token || 1,
        executionMode,
      };
      if (idempotencyKey || executionMode === EXECUTION_MODE.RECOVERABLE_JOB) {
        await sup.recovery.markRunning(supCtx.requestId, {
          fencingToken: supCtx.fencingToken,
          providerKey: ctx.candidates?.[0]?.provider_key || "",
        }).catch(() => {});
      }
    }
    const reqHeaders = supervisorHeaders(supCtx);
    const internal = responsesToInternal(body);
    const affinity = await affinityForRequest(request, principal, ctx.profile, ctx.candidates?.[0], internal.messages);
    const invoke = async (spec, apiKey, model, baseUrl) => {
      if (streaming) return await openUpstreamStream(spec, apiKey, model, internal, baseUrl, body);
      return await callProviderChat(spec, apiKey, model, internal, baseUrl);
    };

    let result;
    try {
      if (streaming) {
        return generatorToResponse(streamToResponsesSSE(
          async () => (await executeWithRotation(env, {
            candidates: ctx.candidates, profile: ctx.profile, invoke, estimatedTokens: estimateTokens(internal), affinity, providerProjectId: ctx.providerProjectId,
          })).result,
          ctx.responseModel,
        ), reqHeaders);
      }
      const { result: r } = await executeWithRotation(env, {
        candidates: ctx.candidates, profile: ctx.profile, invoke, estimatedTokens: estimateTokens(internal), affinity, providerProjectId: ctx.providerProjectId,
      });
      result = r;
    } catch (err) {
      if (err.code === "quota_exhausted" || err.code === "context_too_large_for_quota") {
        const comp = await maybeCompactPayload(env, internal, ctx.candidates?.[0]);
        if (comp.compacted) {
          internal.messages = comp.payload.messages;
          if (streaming) {
            return generatorToResponse(streamToResponsesSSE(
              async () => (await executeWithRotation(env, {
                candidates: ctx.candidates, profile: ctx.profile, invoke, estimatedTokens: estimateTokens(internal), affinity, providerProjectId: ctx.providerProjectId,
              })).result,
              ctx.responseModel,
            ), reqHeaders);
          }
          const { result: r2 } = await executeWithRotation(env, {
            candidates: ctx.candidates, profile: ctx.profile, invoke, estimatedTokens: estimateTokens(internal), affinity, providerProjectId: ctx.providerProjectId,
          });
          result = r2;
        } else {
          throw err;
        }
      } else {
        throw err;
      }
    }

    const respObj = responsesFromInternal(result, ctx.responseModel);
    if (supCtx && sup) {
      const fin = await sup.recovery.finalizeSafely(supCtx.requestId, {
        fencingToken: supCtx.fencingToken,
        providerStatus: PROVIDER_STATUS.COMPLETED,
        resultJson: respObj,
        finishReason: respObj?.status || "completed",
        usage: respObj?.usage || null,
        totalMs: requestStartedAt() ? Date.now() - requestStartedAt() : null,
        deliveryStatus: DELIVERY_STATUS.DELIVERED,
      });
      if (fin?.record) {
        reqHeaders["x-provider-status"] = fin.record.provider_status;
        reqHeaders["x-persistence-status"] = fin.record.persistence_status;
        reqHeaders["x-delivery-status"] = fin.record.delivery_status;
      }
    }
    return jsonResponse(respObj, 200, reqHeaders);
  } catch (err) {
    if (supCtx && sup) {
      const ambiguous = err?.code === "timeout" || err?.code === "provider_unavailable";
      track(sup.recovery.finalizeSafely(supCtx.requestId, {
        fencingToken: supCtx.fencingToken,
        providerStatus: ambiguous ? PROVIDER_STATUS.UNKNOWN : PROVIDER_STATUS.FAILED,
        errorCode: err?.code || "server_error",
        errorMessage: String(err?.message || err).slice(0, 500),
        deliveryStatus: DELIVERY_STATUS.FAILED,
      }));
    }
    return openAIError(env, err);
  }
}

async function handleGeminiNative(request, env, principal, modelId, operation, profileRoute) {
  const body = await readJsonBody(request);
  if (!body) return jsonResponse({ error: { message: "Request body must be valid JSON.", type: "invalid_request_error", code: "invalid_request_error" } }, 400);
  const streaming = operation === "streamGenerateContent";
  const executionMode = extractExecutionMode(request);
  const idempotencyKey = extractIdempotencyKey(request);
  const requestId = extractRequestId(request);
  const trackSupervisor = Boolean(idempotencyKey || executionMode === EXECUTION_MODE.RECOVERABLE_JOB || env?.SUPERVISOR_DO);
  let sup = null;
  let supCtx = null;
  try {
    const ctx = await resolveGatewayContext(env, principal, String(modelId || ""), profileRoute);
    if (trackSupervisor) {
      sup = createSupervisorForEnv(env);
      const started = await sup.recovery.beginRequest({
        requestId,
        projectId: profileRoute?.[0] || DEFAULT_PROJECT,
        idempotencyKey,
        executionMode,
        protocol: "gemini_native",
        requestedModel: String(modelId || ""),
        providerKey: ctx.candidates?.[0]?.provider_key || "",
      });
      if (started.duplicate) return buildReplayResponse(started.record, started.backend);
      if (started.ambiguous) {
        return jsonResponse({
          error: {
            message: "Supervisor state write had an ambiguous outcome. Automatic execution halted to prevent duplicate billing.",
            type: "server_error",
            code: "supervisor_outcome_unknown",
            request_id: requestId,
          },
        }, 503, supervisorHeaders({ requestId, backend: started.backend, executionMode }));
      }
      supCtx = {
        requestId: started.record?.request_id || requestId,
        backend: started.backend,
        fencingToken: started.record?.fencing_token || 1,
        executionMode,
      };
      if (idempotencyKey || executionMode === EXECUTION_MODE.RECOVERABLE_JOB) {
        await sup.recovery.markRunning(supCtx.requestId, {
          fencingToken: supCtx.fencingToken,
          providerKey: ctx.candidates?.[0]?.provider_key || "",
        }).catch(() => {});
      }
    }
    const reqHeaders = supervisorHeaders(supCtx);
    const specs = [];
    for (const c of ctx.candidates) specs.push(await resolveProvider(env, c.provider_key));
    const nativeUpstream = ctx.candidates.length > 0 && specs.every((s) => s && s.adapter === "gemini");
    const internal = geminiNativeToInternal(body);
    const affinity = await affinityForRequest(request, principal, ctx.profile, ctx.candidates?.[0], internal.messages);
    internal.stream = streaming;

    const invoke = async (spec, apiKey, model, baseUrl) => {
      if (nativeUpstream) {
        // Client and upstream both speak Gemini native: forward verbatim
        // (path model swapped for the resolved upstream model id).
        const url = `${baseUrl}/models/${cleanModelId(model.provider_model_id)}:${operation}${streaming ? "?alt=sse" : ""}`;
        const resp = await fetchUpstream(spec, apiKey, url, body, { stream: streaming });
        if (streaming) return { kind: "rawStream", resp, adapter: "gemini" };
        const text = await resp.text();
        return { kind: "rawText", text, status: resp.status };
      }
      if (streaming) return await openUpstreamStream(spec, apiKey, model, internal, baseUrl, body);
      return await callProviderChat(spec, apiKey, model, internal, baseUrl);
    };

    if (streaming && !nativeUpstream) {
      return generatorToResponse(streamToGeminiSSE(
        async () => (await executeWithRotation(env, { candidates: ctx.candidates, profile: ctx.profile, invoke, estimatedTokens: estimateTokens(internal), affinity, providerProjectId: ctx.providerProjectId })).result,
        ctx.responseModel,
      ), reqHeaders);
    }

    const { result } = await executeWithRotation(env, { candidates: ctx.candidates, profile: ctx.profile, invoke, estimatedTokens: estimateTokens(internal), affinity, providerProjectId: ctx.providerProjectId });
    if (streaming) {
      if (nativeUpstream) {
        return new Response(result.resp.body, {
          status: 200,
          headers: { "content-type": "text/event-stream", "cache-control": "no-cache", "x-accel-buffering": "no", "access-control-allow-origin": "*", ...reqHeaders },
        });
      }
      return generatorToResponse(streamToGeminiSSE(result, ctx.responseModel), reqHeaders);
    }
    if (nativeUpstream) {
      if (supCtx && sup) {
        let parsed = null;
        try { parsed = JSON.parse(result.text); } catch {}
        const fin = await sup.recovery.finalizeSafely(supCtx.requestId, {
          fencingToken: supCtx.fencingToken,
          providerStatus: PROVIDER_STATUS.COMPLETED,
          resultJson: parsed,
          finishReason: parsed?.candidates?.[0]?.finishReason || "STOP",
          usage: parsed?.usageMetadata ? { total_tokens: parsed.usageMetadata.totalTokenCount, prompt_tokens: parsed.usageMetadata.promptTokenCount, completion_tokens: parsed.usageMetadata.candidatesTokenCount } : null,
          totalMs: requestStartedAt() ? Date.now() - requestStartedAt() : null,
          deliveryStatus: DELIVERY_STATUS.DELIVERED,
        });
        if (fin?.record) {
          reqHeaders["x-provider-status"] = fin.record.provider_status;
          reqHeaders["x-persistence-status"] = fin.record.persistence_status;
          reqHeaders["x-delivery-status"] = fin.record.delivery_status;
        }
      }
      return new Response(result.text, { status: 200, headers: { "content-type": "application/json", "access-control-allow-origin": "*", ...reqHeaders } });
    }
    const respObj = geminiNativeFromInternal(result, ctx.responseModel);
    if (supCtx && sup) {
      const fin = await sup.recovery.finalizeSafely(supCtx.requestId, {
        fencingToken: supCtx.fencingToken,
        providerStatus: PROVIDER_STATUS.COMPLETED,
        resultJson: respObj,
        finishReason: respObj?.candidates?.[0]?.finishReason || "STOP",
        totalMs: requestStartedAt() ? Date.now() - requestStartedAt() : null,
        deliveryStatus: DELIVERY_STATUS.DELIVERED,
      });
      if (fin?.record) {
        reqHeaders["x-provider-status"] = fin.record.provider_status;
        reqHeaders["x-persistence-status"] = fin.record.persistence_status;
        reqHeaders["x-delivery-status"] = fin.record.delivery_status;
      }
    }
    return jsonResponse(respObj, 200, reqHeaders);
  } catch (err) {
    if (supCtx && sup) {
      const ambiguous = err?.code === "timeout" || err?.code === "provider_unavailable";
      track(sup.recovery.finalizeSafely(supCtx.requestId, {
        fencingToken: supCtx.fencingToken,
        providerStatus: ambiguous ? PROVIDER_STATUS.UNKNOWN : PROVIDER_STATUS.FAILED,
        errorCode: err?.code || "server_error",
        errorMessage: String(err?.message || err).slice(0, 500),
        deliveryStatus: DELIVERY_STATUS.FAILED,
      }));
    }
    return openAIError(env, err);
  }
}

// ── Transparent bridge (ports app/ai/bridge.py, single provider) ─────────────
const BRIDGE_STRIP_REQUEST = new Set([
  "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "trailers",
  "transfer-encoding", "upgrade", "host", "content-length", "cookie", "set-cookie", "x-csrf-token",
  "cf-connecting-ip", "cf-ray", "cf-ipcountry",
]);
const BRIDGE_STRIP_AUTH = new Set(["authorization", "x-api-key", "x-goog-api-key", "x-auth-token", "api-key"]);
const BRIDGE_AUTH_QUERY = new Set(["key", "api_key", "api-key", "access_token"]);
const BRIDGE_IDEMPOTENT = new Set(["GET", "HEAD", "OPTIONS", "PUT", "DELETE", "TRACE"]);

function bridgeError(status, message, code, headers = {}) {
  return jsonResponse({ error: { message, type: "bridge_error", code } }, status, headers);
}

function validateBridgeBaseUrl(raw) {
  const url = String(raw || "").trim();
  if (!url) throw new HttpError(400, "The provider has no configured base URL.", "bridge_error", "missing_base_url");
  let parsed;
  try { parsed = new URL(url); } catch { throw new HttpError(400, "The provider base URL is invalid.", "bridge_error", "invalid_base_url"); }
  if (!["http:", "https:"].includes(parsed.protocol) || !parsed.hostname) {
    throw new HttpError(400, "Provider base URL must be an absolute http(s) URL.", "bridge_error", "invalid_base_url");
  }
  if (parsed.username || parsed.password) {
    throw new HttpError(400, "Provider base URL must not embed credentials.", "bridge_error", "invalid_base_url");
  }
  if (["169.254.169.254", "metadata.google.internal", "metadata.goog"].includes(parsed.hostname.toLowerCase())) {
    throw new HttpError(400, "Cloud metadata endpoints are not allowed as provider base URLs.", "bridge_error", "blocked_base_url");
  }
  return url.replace(/\/+$/, "");
}

async function handleBridge(request, env, principal, pathname, search) {
  const match = pathname.match(/^\/v1\/bridge\/([^/]+)(\/.*)?$/);
  if (!match) return bridgeError(404, "Provider not found.", "provider_not_found");
  const providerKey = decodeURIComponent(match[1]);
  const suffix = match[2] || "/";

  if (principal.profile_id) {
    const profile = await getProfileById(env, principal.profile_id).catch(() => null);
    const expected = profile && profile.enabled && profile.model_id ? profile.provider_key : null;
    if (!expected || normalizeProviderKey(expected) !== normalizeProviderKey(providerKey)) {
      return bridgeError(403, "This bearer token is scoped to a different provider.", "provider_not_allowed");
    }
  }

  const spec = await resolveProvider(env, providerKey);
  if (!spec) return bridgeError(404, `Provider '${normalizeProviderKey(providerKey)}' is not configured.`, "provider_not_found");
  let baseUrl;
  try { baseUrl = validateBridgeBaseUrl(await effectiveBaseUrl(env, spec, null)); }
  catch (err) { return bridgeError(err.status || 400, err.message, err.code || "invalid_base_url"); }

  // Query: strip inline auth params for header-auth providers (Gemini key).
  let query = search.startsWith("?") ? search.slice(1) : search;
  if (query && String(spec.auth_header || "").toLowerCase() === "x-goog-api-key") {
    query = query.split("&").filter((part) => !BRIDGE_AUTH_QUERY.has(part.split("=")[0].toLowerCase())).join("&");
  }
  const targetUrl = `${baseUrl}${suffix.startsWith("/") ? suffix : `/${suffix}`}${query ? `?${query}` : ""}`;

  const method = request.method.toUpperCase();
  const hasBody = !["GET", "HEAD"].includes(method);
  const bodyBytes = hasBody ? new Uint8Array(await request.arrayBuffer()) : null;
  const isSinglePass = false; // worker buffers the body, so replay is safe

  const rotationHeader = String(request.headers.get("x-agentmesh-routing") || "").trim().toLowerCase();
  const rotation = CREDENTIAL_ROTATIONS.has(rotationHeader) ? rotationHeader : "round_robin";
  const pinnedId = String(request.headers.get("x-agentmesh-credential") || "").trim();

  const buildHeaders = (apiKey) => {
    const headers = {};
    const strippedAuth = new Set(BRIDGE_STRIP_AUTH);
    strippedAuth.add(String(spec.auth_header || "").toLowerCase());
    for (const [k, v] of request.headers.entries()) {
      const low = k.toLowerCase();
      if (BRIDGE_STRIP_REQUEST.has(low) || strippedAuth.has(low) || low.startsWith("x-agentmesh-") || low.startsWith("x-forwarded-")) continue;
      headers[k] = v;
    }
    for (const [k, v] of Object.entries(spec.extra_headers || {})) {
      if (!(k.toLowerCase() in Object.fromEntries(Object.keys(headers).map((h) => [h.toLowerCase(), h])))) headers[k] = v;
    }
    Object.assign(headers, authHeaders(spec, apiKey));
    return headers;
  };

  const attempt = async (credential, apiKey) => {
    const resp = await fetch(targetUrl, {
      method,
      headers: buildHeaders(apiKey),
      body: hasBody ? bodyBytes : undefined,
      redirect: "manual",
      signal: AbortSignal.timeout(DEFAULT_TIMEOUT_MS),
    }).catch((err) => {
      throw new ProviderError(`Provider request failed: ${err?.name || "network error"}`, { code: "provider_unavailable", retryable: true });
    });
    return resp;
  };

  const pinned = pinnedId ? (await sbSelect(env, "ai_provider_credentials", {
    select: "id,provider_key,secret_encrypted,enabled,status,cooldown_until,consecutive_failures,success_count,failure_count,request_count",
    filters: { id: `eq.${encodeURIComponent(pinnedId)}` }, limit: 1,
  }).catch(() => []))[0] : null;
  if (pinnedId) {
    if (!pinned || normalizeProviderKey(pinned.provider_key) !== normalizeProviderKey(spec.key)) {
      return bridgeError(400, "The pinned API key does not belong to this provider.", "invalid_pinned_credential");
    }
    if (!pinned.enabled || pinned.status === "invalid") {
      return bridgeError(400, "The pinned API key is unavailable.", "pinned_credential_unavailable");
    }
  }

  const tried = new Set();
  let lastProviderResponse = null;
  let quotaBlocked = false;
  let lastTransportError = false;
  const maxKeys = pinnedId ? 1 : 4;
  const sameKeyAttempts = 4;

  const successBridgeResponse = (resp) => {
    const headers = new Headers();
    for (const [k, v] of resp.headers.entries()) {
      const low = k.toLowerCase();
      if (["connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-authenticate", "proxy-authorization"].includes(low)) continue;
      if (low === "content-length" && method === "HEAD") continue;
      headers.set(k, v);
    }
    headers.set("access-control-allow-origin", "*");
    const body = method === "HEAD" || [204, 304].includes(resp.status) ? null : resp.body;
    return new Response(body, { status: resp.status, statusText: resp.statusText, headers });
  };

  for (let i = 0; i < maxKeys; i += 1) {
    let credential = pinned;
    if (!pinnedId) {
      credential = await selectCredential(env, spec.key, rotation, tried, null);
      if (!credential) break;
    }
    tried.add(credential.id);
    let apiKey;
    try { apiKey = await decryptCredential(env, credential); }
    catch {
      const decErr = new ProviderError("Stored credential could not be decrypted.", { code: "invalid_credential", statusCode: 401 });
      await applyFailure(env, credential, classifyError(decErr), decErr, null);
      continue;
    }

    let rotateKey = false;
    let stopKeys = false;
    for (let attempt = 0; attempt < sameKeyAttempts; attempt += 1) {
      let resp;
      try {
        resp = await attempt(credential, apiKey);
      } catch (err) {
        const decision = classifyError(err);
        await applyFailure(env, credential, decision, err, null);
        lastTransportError = true;
        // Temporary transport failures retry the SAME key; non-idempotent
        // requests and exhausted attempts surface the failure immediately.
        if (!BRIDGE_IDEMPOTENT.has(method) || isSinglePass) break;
        if (attempt + 1 >= sameKeyAttempts || !decision.retryable) break;
        await sleep(Math.min(50 * (attempt + 1), 500));
        continue;
      }

      if (resp.status < 400) {
        await markSuccess(env, credential);
        return successBridgeResponse(resp);
      }

      // Upstream rejection: only explicit RPD/daily exhaustion (or an
      // invalid key) rotates to another key. RPM/TPM throttles and temporary
      // traffic errors wait on the same key; everything else is returned
      // verbatim upstream.
      lastProviderResponse = resp.clone();
      const providerErr = await responseError(resp);
      const decision = classifyError(providerErr);
      const category = decision.category;
      await applyFailure(env, credential, decision, providerErr, null);
      if (resp.status === 429) quotaBlocked = true;

      if (category === "permanent") break;
      if (category === "account") {
        // Account-wide limit: rotating keys cannot clear it.
        stopKeys = true;
        break;
      }
      if (decision.rotate) {
        // Explicit rotation trigger (RPD daily exhaustion or invalid key).
        tried.add(credential.id);
        rotateKey = true;
        break;
      }
      if (["rpm", "tpm"].includes(category)) {
        // Provider RPM/TPM throttle: wait on the SAME key only.
        if (attempt + 1 >= sameKeyAttempts) break;
        const retryAfter = retryAfterSeconds(resp.headers.get("retry-after"));
        const delayMs = Math.min(Math.max(Number(retryAfter ?? 1), 0.05), 60) * 1000;
        await sleep(delayMs);
        continue;
      }
      if (decision.retryable) {
        // Temporary traffic/overload/server/timeout: retry the same key only
        // for requests that are safe to repeat.
        if (!BRIDGE_IDEMPOTENT.has(method) || isSinglePass) break;
        if (attempt + 1 >= sameKeyAttempts) break;
        await sleep(Math.min(50 * (attempt + 1), 500));
        continue;
      }
      // Billing/credits and other non-rotating failures: return verbatim.
      break;
    }
    if (stopKeys) break;
    if (pinnedId) break; // a pinned key never silently rotates to siblings
    if (!rotateKey) break; // same-key retry exhaustion does not rotate keys
  }

  if (lastProviderResponse) {
    const headers = new Headers(lastProviderResponse.headers);
    headers.set("access-control-allow-origin", "*");
    return new Response(lastProviderResponse.body, { status: lastProviderResponse.status, statusText: lastProviderResponse.statusText, headers });
  }
  if (quotaBlocked) return bridgeError(429, "All accounts have reached their configured quota for this model.", "quota_exhausted", { "retry-after": "60" });
  if (lastTransportError) return bridgeError(502, "The upstream provider could not be reached.", "upstream_unavailable");
  return bridgeError(503, `No active API key is configured for provider '${normalizeProviderKey(providerKey)}'.`, "credential_unavailable");
}

// ── Health ───────────────────────────────────────────────────────────────────
async function handleHealthz(request, env) {
  const isHead = request.method === "HEAD";
  try {
    await sbSelect(env, "ai_models", { select: "id", limit: 1 });
  } catch {
    return isHead
      ? new Response(null, { status: 503 })
      : jsonResponse({ status: "degraded", database: "error", gateway: "universal" }, 503);
  }
  return isHead
    ? new Response(null, { status: 200 })
    : jsonResponse({ status: "ok", database: "ok", gateway: "universal" });
}

async function handleGatewayHealth(env) {
  let databaseOk = true;
  let healthy = 0;
  let total = 0;
  try {
    const rows = await sbSelect(env, "ai_provider_credentials", { select: "enabled,status,cooldown_until", limit: 1000 });
    total = rows.length;
    healthy = rows.filter((r) => credentialAvailable(r)).length;
  } catch { databaseOk = false; }
  const ok = databaseOk && (total === 0 || healthy > 0);
  return jsonResponse({
    status: ok ? "ok" : "degraded",
    database: databaseOk ? "ok" : "error",
    credentials: { healthy, total },
    gateway: "universal",
    protocols: ["openai_chat", "openai_responses", "anthropic_messages", "gemini_native"],
    supervisor: supervisorFallbackController.snapshot(),
  }, ok ? 200 : 503);
}

// ── Missing secrets guard (no Render fallback) ───────────────────────────────
// ── Router ───────────────────────────────────────────────────────────────────
function routeNotFound(env, method, path) {
  const base = String(env.API_PUBLIC_BASE_URL || env.PUBLIC_BASE_URL || "https://agentmesh-aoq.pages.dev").replace(/\/+$/, "");
  return jsonResponse({
    error: {
      message: `No route matches ${method} ${path}.`,
      type: "not_found_error",
      code: "route_not_found",
      details: { method, path, suggested_base: `${base}/v1` },
    },
  }, 404);
}

async function handleRequest(request, env) {
  const url = new URL(request.url);
  const path = normalizePath(url.pathname);
  const method = request.method.toUpperCase();

  if (method === "OPTIONS") {
    return new Response(null, {
      status: 204,
      headers: {
        "access-control-allow-origin": "*",
        "access-control-allow-methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
        "access-control-allow-headers": "authorization, content-type, x-api-key, anthropic-version, anthropic-beta, x-claude-code-session-id, user-agent, idempotency-key, x-idempotency-key, x-request-id, x-execution-mode",
        "access-control-expose-headers": "anthropic-version, request-id, retry-after, x-request-id, x-supervisor-backend, x-execution-mode, x-idempotent-replay, x-provider-status, x-persistence-status, x-delivery-status",
        "access-control-max-age": "86400",
      },
    });
  }

  if (!env.SUPABASE_SERVICE_ROLE_KEY || !env.SUPABASE_URL || !env.SECRET_KEY) {
    return jsonResponse({
      error: {
        message: "Gateway Worker is missing required secrets (SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, SECRET_KEY).",
        type: "server_error",
        code: "gateway_misconfigured",
      },
    }, 503);
  }

  if (path === "/healthz") return handleHealthz(request, env);

  let principal;
  try {
    principal = await authenticate(request, env);
    requireAiGatewayScope(principal);
  } catch (err) {
    if (err instanceof HttpError) {
      return jsonResponse({ error: { message: err.message, type: err.type, code: err.code } }, err.status);
    }
    throw err;
  }

  // Profile routes: /p/{project}/{slug}/v1/... (and the no-/v1 Gemini form).
  const profileMatch = path.match(/^\/p\/([^/]+)\/([^/]+)\/(.*)$/);
  let profileRoute = null;
  let rest = path;
  if (profileMatch) {
    const [, projectId, slug, tail] = profileMatch;
    if (tail.startsWith("v1/")) {
      profileRoute = [projectId, slug];
      rest = `/${tail}`;
    } else if (tail === "v1") {
      profileRoute = [projectId, slug];
      rest = "/v1";
    } else if (tail.startsWith("v1beta/")) {
      profileRoute = [projectId, slug];
      rest = `/${tail}`;
    } else if (tail.startsWith("models/")) {
      profileRoute = [projectId, slug];
      rest = `/v1/${tail}`;
    } else {
      return routeNotFound(env, method, path);
    }
  }

  // Bridge must be matched before the generic /v1 routes.
  let effectivePath = rest;
  if (effectivePath.startsWith("/v1/v1/")) effectivePath = effectivePath.slice(3); // /v1/v1/x → /v1/x (after profile strip)
  if (effectivePath === "/v1/bridge" || effectivePath.startsWith("/v1/bridge/")) {
    return handleBridge(request, env, principal, effectivePath, url.search);
  }

  const geminiMatch = effectivePath.match(/^(?:\/v1beta|\/v1)?\/models\/([^/]+):(generateContent|streamGenerateContent)$/);
  if (geminiMatch && method === "POST") {
    const modelId = decodeURIComponent(geminiMatch[1]);
    return handleGeminiNative(request, env, principal, modelId, geminiMatch[2], profileRoute);
  }

  if (effectivePath === "/v1/models" && method === "GET") {
    if (profileRoute) return handleProfileModels(env, principal, profileRoute[0], profileRoute[1]);
    return handleModels(env, principal);
  }
  if (effectivePath === "/v1/gateway/health" && method === "GET") return handleGatewayHealth(env);
  if (effectivePath === "/v1/gateway/supervisor" && method === "GET") {
    return jsonResponse({
      supervisor: supervisorFallbackController.snapshot(),
      bindings: {
        durable_object: Boolean(env?.SUPERVISOR_DO),
        kv: Boolean(env?.SIGVAULT),
        supabase: Boolean(env?.SUPABASE_URL && env?.SUPABASE_SERVICE_ROLE_KEY),
      },
    });
  }
  const reqStatusMatch = effectivePath.match(/^\/v1\/requests\/([^/]+)$/);
  if (reqStatusMatch && method === "GET") {
    return handleGetSupervisorRequest(env, decodeURIComponent(reqStatusMatch[1]));
  }
  const reqRecoverMatch = effectivePath.match(/^\/v1\/requests\/([^/]+)\/recover$/);
  if (reqRecoverMatch && method === "POST") {
    return handleRecoverSupervisorRequest(env, decodeURIComponent(reqRecoverMatch[1]));
  }
  if (effectivePath === "/v1/gateway/diagnostics" && method === "POST") return handleDiagnostics(request, env, principal, profileRoute);
  if (effectivePath === "/v1/capabilities" && method === "GET") return handleCapabilities();
  if ((effectivePath === "/v1beta/models" || effectivePath === "/v1/models" || effectivePath === "/models") && method === "GET" && !profileRoute && effectivePath !== "/v1/models") {
    return handleGeminiModelsList(env, principal, profileRoute);
  }
  if (effectivePath.startsWith("/v1beta/models") && method === "GET" && profileRoute) {
    return handleGeminiModelsList(env, principal, profileRoute);
  }
  if (effectivePath === "/v1/chat/completions" && method === "POST") return handleOpenAIChat(request, env, principal, profileRoute);
  if (effectivePath === "/v1/messages" && method === "POST") return handleAnthropicMessages(request, env, principal, profileRoute);
  if (effectivePath === "/v1/messages/count_tokens" && method === "POST") return handleAnthropicCountTokens(request, env, principal, profileRoute);
  if ((effectivePath === "/v1/responses" || effectivePath === "/responses") && method === "POST") {
    return handleResponses(request, env, principal, profileRoute);
  }
  if (effectivePath === "/v1/models" && method !== "GET") return routeNotFound(env, method, path);

  return routeNotFound(env, method, path);
}

export default {
  async fetch(request, env, ctx) {
    try {
      const response = await requestContext.run({ ctx, startedAt: Date.now(), subrequests: 0, env }, () => handleRequest(request, env));
      if (!response.headers.has("x-request-id")) {
        const headers = new Headers(response.headers);
        headers.set("x-request-id", crypto.randomUUID());
        return new Response(response.body, { status: response.status, statusText: response.statusText, headers });
      }
      return response;
    } catch (err) {
      console.error("gateway worker error", err?.message || err);
      if (err instanceof HttpError) {
        return jsonResponse({ error: { message: err.message, type: err.type, code: err.code } }, err.status, httpErrorHeaders(err));
      }
      return jsonResponse({
        error: { message: `Gateway error: ${err?.message || "Internal server error"}`, type: "server_error", code: "server_error" },
      }, 500);
    }
  },
};
