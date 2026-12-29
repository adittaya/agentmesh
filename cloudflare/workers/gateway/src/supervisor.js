/**
 * AgentMesh Resilient Supervisor Fallback Module
 *
 * Components:
 *   - CircuitBreaker: per-backend and per-provider health tracking (closed / open / half_open).
 *   - QuotaMonitor: free-tier quota tracking & graceful degradation (KV 1k writes/day,
 *     DO 100k req/day & 100k row-writes/day, Supabase 500MB/5GB egress).
 *   - KVSupervisor: read-heavy config/cache/pinning & non-atomic metadata fallback
 *     (never used for atomic locks or critical coordination when DO is healthy).
 *   - DurableObjectSupervisor: strongly-consistent request coordination backed by
 *     SQLite-enabled Cloudflare Durable Objects (atomic claim/lease/fencing/finalization).
 *   - FallbackController: explicit, observable backend selection & pinning.
 *     New requests use configured healthy backend; KV quota/outage fails over to DO;
 *     existing requests stay pinned to their original backend (no blind cross-backend retry).
 *   - SupervisorRouter: unified facade over KVSupervisor / DurableObjectSupervisor /
 *     local degraded mode, plus idempotency mapping & safe handoff checks.
 *   - RequestRecoveryManager: unique request IDs, ownership leases, fencing tokens,
 *     heartbeats, safe idempotent 5-step finalization protocol, UNKNOWN state handling,
 *     and duplicate-execution prevention.
 *   - RequestSupervisorDO: Cloudflare Durable Object class with SQLite storage.
 *
 * Free-tier design notes (do NOT assume unlimited):
 *   - Cloudflare Workers KV Free: 100k reads/day, 1k writes/day, 1k deletes/day.
 *   - Cloudflare Durable Objects Free (SQLite): 100k req/day, 13k GB-s/day,
 *     5M rows read/day, 100k rows written/day, 5 GB total storage.
 *   - Normal streaming stays Provider -> Worker -> Client (zero per-token DO/KV/Supabase writes).
 */

export const SUPERVISOR_BACKENDS = Object.freeze({
  DURABLE_OBJECT: "durable_object",
  KV: "kv",
  DEGRADED_LOCAL: "degraded_local",
});

export const PROVIDER_STATUS = Object.freeze({
  PENDING: "pending",
  RUNNING: "running",
  COMPLETED: "completed",
  FAILED: "failed",
  CANCELLED: "cancelled",
  TIMEOUT: "timeout",
  UNKNOWN: "unknown",
});

export const PERSISTENCE_STATUS = Object.freeze({
  NONE: "none",
  PENDING: "pending",
  PERSISTED_DO: "persisted_do",
  PERSISTED_KV: "persisted_kv",
  PERSISTED_SUPABASE: "persisted_supabase",
  PARTIAL: "partial",
  FAILED: "failed",
});

export const DELIVERY_STATUS = Object.freeze({
  PENDING: "pending",
  STREAMING: "streaming",
  DELIVERED: "delivered",
  DISCONNECTED: "disconnected",
  FAILED: "failed",
  RECOVERABLE: "recoverable",
});

export const EXECUTION_MODE = Object.freeze({
  LIVE_STREAM: "live_stream",
  RECOVERABLE_JOB: "recoverable_job",
});

// Safe default thresholds calibrated to free-tier limits
export const FREE_TIER_LIMITS = Object.freeze({
  KV_WRITES_PER_DAY: 1000,
  KV_READS_PER_DAY: 100000,
  KV_WRITE_SOFT_LIMIT: 800, // begin routing new requests away before hard 429
  DO_REQUESTS_PER_DAY: 100000,
  DO_ROW_WRITES_PER_DAY: 100000,
  DO_ROW_WRITE_SOFT_LIMIT: 85000,
  MAX_INLINE_RESULT_BYTES: 512 * 1024, // 512 KB cap per DO/KV inline result
  DEFAULT_LEASE_MS: 30000,
  DEFAULT_HEARTBEAT_MS: 10000,
});

function nowMs() {
  return Date.now();
}

function isoNow() {
  return new Date(nowMs()).toISOString();
}

export function isQuotaError(err) {
  const msg = String(err?.message || err || "");
  return (
    err?.code === "kv_quota_exhausted" ||
    err?.code === "quota_exhausted" ||
    err?.status === 429 ||
    /limit exceeded|quota|daily write limit|too many requests|429/i.test(msg)
  );
}

export function isUnavailableError(err) {
  const msg = String(err?.message || err || "");
  return (
    err?.code === "kv_unavailable" ||
    err?.code === "do_unavailable" ||
    err?.status === 503 ||
    err?.status === 500 ||
    /unavailable|overloaded|internal error|network|fetch failed|timeout|abort|reset/i.test(msg)
  );
}

export function isAmbiguousWriteError(err) {
  // Timeout, reset, or 5xx after sending a state-changing request: the remote
  // backend may or may not have committed the write.
  const msg = String(err?.message || err || "");
  return /timeout|abort|network|reset|disconnected|socket|502|503|504|ambiguous/i.test(msg);
}

function dayBucket(ts = nowMs()) {
  return new Date(ts).toISOString().slice(0, 10);
}

function byteLength(str) {
  return new TextEncoder().encode(String(str || "")).byteLength;
}

// ── CircuitBreaker ───────────────────────────────────────────────────────────
export class CircuitBreaker {
  constructor({
    failureThreshold = 3,
    cooldownMs = 30000,
    halfOpenMaxProbes = 1,
    clock = nowMs,
  } = {}) {
    this.failureThreshold = failureThreshold;
    this.cooldownMs = cooldownMs;
    this.halfOpenMaxProbes = halfOpenMaxProbes;
    this.clock = clock;
    this.breakers = new Map();
  }

  _entry(name) {
    let e = this.breakers.get(name);
    if (!e) {
      e = {
        name,
        state: "closed", // closed | open | half_open
        consecutiveFailures: 0,
        totalFailures: 0,
        totalSuccesses: 0,
        openedAt: null,
        lastFailureAt: null,
        lastError: null,
        halfOpenInFlight: 0,
      };
      this.breakers.set(name, e);
    }
    return e;
  }

  getState(name) {
    const e = this._entry(name);
    if (e.state === "open" && e.openedAt != null && this.clock() - e.openedAt >= this.cooldownMs) {
      e.state = "half_open";
      e.halfOpenInFlight = 0;
    }
    return {
      name: e.name,
      state: e.state,
      consecutiveFailures: e.consecutiveFailures,
      totalFailures: e.totalFailures,
      totalSuccesses: e.totalSuccesses,
      openedAt: e.openedAt,
      lastFailureAt: e.lastFailureAt,
      lastError: e.lastError,
    };
  }

  allowRequest(name) {
    const e = this._entry(name);
    const state = this.getState(name).state;
    if (state === "closed") return true;
    if (state === "open") return false;
    if (e.halfOpenInFlight < this.halfOpenMaxProbes) {
      e.halfOpenInFlight += 1;
      return true;
    }
    return false;
  }

  recordSuccess(name) {
    const e = this._entry(name);
    e.state = "closed";
    e.consecutiveFailures = 0;
    e.totalSuccesses += 1;
    e.openedAt = null;
    e.halfOpenInFlight = 0;
  }

  recordFailure(name, err, { forceOpen = false } = {}) {
    const e = this._entry(name);
    e.consecutiveFailures += 1;
    e.totalFailures += 1;
    e.lastFailureAt = this.clock();
    e.lastError = String(err?.message || err || "unknown error").slice(0, 240);
    e.halfOpenInFlight = 0;
    if (forceOpen || e.state === "half_open" || e.consecutiveFailures >= this.failureThreshold) {
      e.state = "open";
      e.openedAt = this.clock();
    }
  }

  trip(name, reason) {
    this.recordFailure(name, reason, { forceOpen: true });
  }

  snapshot() {
    const out = {};
    for (const name of this.breakers.keys()) out[name] = this.getState(name);
    return out;
  }
}

// ── QuotaMonitor (free-tier guardrails) ──────────────────────────────────────
export class QuotaMonitor {
  constructor(limits = FREE_TIER_LIMITS, clock = nowMs) {
    this.limits = limits;
    this.clock = clock;
    this.day = dayBucket(clock());
    this.counts = {
      kvWrites: 0,
      kvReads: 0,
      kvErrors: 0,
      kvQuotaExhausted: false,
      doRequests: 0,
      doRowWrites: 0,
      doErrors: 0,
      doQuotaExhausted: false,
      supabaseErrors: 0,
    };
  }

  _rollover() {
    const today = dayBucket(this.clock());
    if (today !== this.day) {
      this.day = today;
      this.counts = {
        kvWrites: 0,
        kvReads: 0,
        kvErrors: 0,
        kvQuotaExhausted: false,
        doRequests: 0,
        doRowWrites: 0,
        doErrors: 0,
        doQuotaExhausted: false,
        supabaseErrors: 0,
      };
    }
  }

  recordKvRead() {
    this._rollover();
    this.counts.kvReads += 1;
  }

  recordKvWrite() {
    this._rollover();
    this.counts.kvWrites += 1;
  }

  recordKvError(err) {
    this._rollover();
    this.counts.kvErrors += 1;
    if (isQuotaError(err)) this.counts.kvQuotaExhausted = true;
  }

  recordDoRequest(rowWrites = 0) {
    this._rollover();
    this.counts.doRequests += 1;
    this.counts.doRowWrites += rowWrites;
  }

  recordDoError(err) {
    this._rollover();
    this.counts.doErrors += 1;
    if (isQuotaError(err)) this.counts.doQuotaExhausted = true;
  }

  recordSupabaseError() {
    this._rollover();
    this.counts.supabaseErrors += 1;
  }

  isKvWriteNearLimit() {
    this._rollover();
    return this.counts.kvQuotaExhausted || this.counts.kvWrites >= this.limits.KV_WRITE_SOFT_LIMIT;
  }

  isDoNearLimit() {
    this._rollover();
    return (
      this.counts.doQuotaExhausted ||
      this.counts.doRequests >= this.limits.DO_REQUESTS_PER_DAY * 0.9 ||
      this.counts.doRowWrites >= this.limits.DO_ROW_WRITE_SOFT_LIMIT
    );
  }

  snapshot() {
    this._rollover();
    return {
      day: this.day,
      ...this.counts,
      limits: {
        kvWritesPerDay: this.limits.KV_WRITES_PER_DAY,
        kvReadsPerDay: this.limits.KV_READS_PER_DAY,
        doRequestsPerDay: this.limits.DO_REQUESTS_PER_DAY,
        doRowWritesPerDay: this.limits.DO_ROW_WRITES_PER_DAY,
      },
      kvWriteNearLimit: this.isKvWriteNearLimit(),
      doNearLimit: this.isDoNearLimit(),
    };
  }
}

// ── KVSupervisor (config, caching, read-heavy metadata; NOT atomic locks) ───
export class KVSupervisor {
  constructor(kvNamespace, { quotaMonitor = null, prefix = "sup:", ttlSeconds = 86400 } = {}) {
    this.kv = kvNamespace || null;
    this.quotaMonitor = quotaMonitor;
    this.prefix = prefix;
    this.ttlSeconds = ttlSeconds;
    this.backend = SUPERVISOR_BACKENDS.KV;
  }

  isConfigured() {
    return Boolean(this.kv && typeof this.kv.get === "function" && typeof this.kv.put === "function");
  }

  _key(kind, id) {
    return `${this.prefix}${kind}:${id}`;
  }

  async _getJson(kind, id) {
    if (!this.isConfigured()) {
      const err = new Error("KV namespace not configured");
      err.code = "kv_unavailable";
      throw err;
    }
    this.quotaMonitor?.recordKvRead();
    try {
      const raw = await this.kv.get(this._key(kind, id));
      return raw ? JSON.parse(raw) : null;
    } catch (err) {
      this.quotaMonitor?.recordKvError(err);
      throw err;
    }
  }

  async _putJson(kind, id, value, ttlSeconds = this.ttlSeconds) {
    if (!this.isConfigured()) {
      const err = new Error("KV namespace not configured");
      err.code = "kv_unavailable";
      throw err;
    }
    this.quotaMonitor?.recordKvWrite();
    try {
      await this.kv.put(this._key(kind, id), JSON.stringify(value), { expirationTtl: ttlSeconds });
    } catch (err) {
      this.quotaMonitor?.recordKvError(err);
      throw err;
    }
  }

  async getPin(requestId) {
    return this._getJson("pin", requestId);
  }

  async setPin(requestId, backend) {
    await this._putJson("pin", requestId, { backend, pinnedAt: isoNow() });
  }

  async getByIdempotencyKey(projectId, idempotencyKey) {
    return this._getJson("idem", `${projectId}:${idempotencyKey}`);
  }

  async setIdempotencyKey(projectId, idempotencyKey, requestId, backend) {
    await this._putJson("idem", `${projectId}:${idempotencyKey}`, { requestId, backend, createdAt: isoNow() });
  }

  async getRequest(requestId) {
    return this._getJson("req", requestId);
  }

  async createRequest(record) {
    // WARNING: KV is eventually consistent and does NOT provide atomic CAS locks.
    // We check existing first, but callers must prefer DurableObjectSupervisor
    // whenever atomic claim/idempotency guarantees are required.
    const existing = await this.getRequest(record.request_id);
    if (existing) {
      return { ok: true, created: false, duplicate: true, record: existing };
    }
    const stored = {
      ...record,
      supervisor_backend: SUPERVISOR_BACKENDS.KV,
      fencing_token: record.fencing_token || 1,
      updated_at: isoNow(),
    };
    await this._putJson("req", record.request_id, stored);
    if (record.idempotency_key) {
      await this.setIdempotencyKey(record.project_id || "default", record.idempotency_key, record.request_id, SUPERVISOR_BACKENDS.KV);
    }
    return { ok: true, created: true, duplicate: false, record: stored };
  }

  async heartbeat(requestId, { ownerWorkerId, fencingToken, leaseMs = FREE_TIER_LIMITS.DEFAULT_LEASE_MS, lastSeq } = {}) {
    const rec = await this.getRequest(requestId);
    if (!rec) return { ok: false, reason: "not_found" };
    if (fencingToken != null && Number(rec.fencing_token) !== Number(fencingToken)) {
      return { ok: false, reason: "stale_fencing_token", currentFencingToken: rec.fencing_token };
    }
    if (ownerWorkerId && rec.owner_worker_id && rec.owner_worker_id !== ownerWorkerId) {
      return { ok: false, reason: "not_owner", currentOwner: rec.owner_worker_id };
    }
    const updated = {
      ...rec,
      lease_expires_at: new Date(nowMs() + leaseMs).toISOString(),
      last_seq: lastSeq != null ? Math.max(rec.last_seq || 0, lastSeq) : (rec.last_seq || 0),
      updated_at: isoNow(),
    };
    await this._putJson("req", requestId, updated);
    return { ok: true, record: updated };
  }

  async updateState(requestId, patch = {}, { fencingToken } = {}) {
    const rec = await this.getRequest(requestId);
    if (!rec) return { ok: false, reason: "not_found" };
    if (fencingToken != null && Number(rec.fencing_token) !== Number(fencingToken)) {
      return { ok: false, reason: "stale_fencing_token", currentFencingToken: rec.fencing_token };
    }
    const updated = { ...rec, ...patch, updated_at: isoNow() };
    await this._putJson("req", requestId, updated);
    return { ok: true, record: updated };
  }

  async claimRecovery(requestId, { ownerWorkerId, leaseMs = FREE_TIER_LIMITS.DEFAULT_LEASE_MS, clock = nowMs } = {}) {
    // Non-atomic best-effort fallback when DO is unavailable.
    const rec = await this.getRequest(requestId);
    if (!rec) return { ok: false, reason: "not_found" };
    if (["completed", "failed", "cancelled"].includes(rec.provider_status)) {
      return { ok: false, reason: "already_terminal", record: rec };
    }
    const leaseExp = rec.lease_expires_at ? Date.parse(rec.lease_expires_at) : 0;
    if (leaseExp > clock()) {
      return { ok: false, reason: "lease_active", leaseExpiresAt: rec.lease_expires_at, record: rec };
    }
    const nextToken = (Number(rec.fencing_token) || 0) + 1;
    // Never automatically replay a potentially billable provider call if outcome is ambiguous.
    const nextProviderStatus = rec.provider_status === PROVIDER_STATUS.RUNNING ? PROVIDER_STATUS.UNKNOWN : rec.provider_status;
    const updated = {
      ...rec,
      owner_worker_id: ownerWorkerId,
      fencing_token: nextToken,
      lease_expires_at: new Date(clock() + leaseMs).toISOString(),
      provider_status: nextProviderStatus,
      recovery_attempts: (Number(rec.recovery_attempts) || 0) + 1,
      updated_at: isoNow(),
    };
    await this._putJson("req", requestId, updated);
    return { ok: true, fencingToken: nextToken, record: updated };
  }

  async finalize(requestId, finalization = {}, { fencingToken } = {}) {
    const rec = await this.getRequest(requestId);
    if (!rec) return { ok: false, reason: "not_found" };
    // Idempotent finalization: if already completed & persisted, return existing.
    if (
      rec.provider_status === PROVIDER_STATUS.COMPLETED &&
      [PERSISTENCE_STATUS.PERSISTED_KV, PERSISTENCE_STATUS.PERSISTED_DO, PERSISTENCE_STATUS.PERSISTED_SUPABASE].includes(rec.persistence_status)
    ) {
      return { ok: true, idempotent: true, record: rec };
    }
    if (fencingToken != null && Number(rec.fencing_token) !== Number(fencingToken)) {
      return { ok: false, reason: "stale_fencing_token", currentFencingToken: rec.fencing_token };
    }
    const resultText = finalization.result_text != null ? String(finalization.result_text) : rec.result_text;
    const capped = resultText && byteLength(resultText) > FREE_TIER_LIMITS.MAX_INLINE_RESULT_BYTES
      ? null
      : resultText;
    const updated = {
      ...rec,
      provider_status: finalization.provider_status || PROVIDER_STATUS.COMPLETED,
      persistence_status: finalization.persistence_status || (capped != null ? PERSISTENCE_STATUS.PERSISTED_KV : PERSISTENCE_STATUS.PARTIAL),
      delivery_status: finalization.delivery_status || rec.delivery_status || DELIVERY_STATUS.PENDING,
      result_text: capped,
      result_ref: finalization.result_ref || rec.result_ref || null,
      finish_reason: finalization.finish_reason ?? rec.finish_reason ?? null,
      prompt_tokens: finalization.prompt_tokens ?? rec.prompt_tokens ?? 0,
      completion_tokens: finalization.completion_tokens ?? rec.completion_tokens ?? 0,
      total_tokens: finalization.total_tokens ?? rec.total_tokens ?? 0,
      ttft_ms: finalization.ttft_ms ?? rec.ttft_ms ?? null,
      total_ms: finalization.total_ms ?? rec.total_ms ?? null,
      last_seq: finalization.last_seq != null ? Math.max(rec.last_seq || 0, finalization.last_seq) : (rec.last_seq || 0),
      disconnect_reason: finalization.disconnect_reason ?? rec.disconnect_reason ?? null,
      error_code: finalization.error_code ?? rec.error_code ?? null,
      error_message: finalization.error_message ?? rec.error_message ?? null,
      provider_completed_at: rec.provider_completed_at || isoNow(),
      persisted_at: isoNow(),
      updated_at: isoNow(),
    };
    await this._putJson("req", requestId, updated);
    return { ok: true, idempotent: false, record: updated };
  }
}

// ── DurableObjectSupervisor (strongly consistent SQLite-backed coordination) ─
export class DurableObjectSupervisor {
  constructor(namespace, { quotaMonitor = null } = {}) {
    this.namespace = namespace || null;
    this.quotaMonitor = quotaMonitor;
    this.backend = SUPERVISOR_BACKENDS.DURABLE_OBJECT;
  }

  isConfigured() {
    return Boolean(this.namespace && typeof this.namespace.idFromName === "function" && typeof this.namespace.get === "function");
  }

  _stub(key) {
    const id = this.namespace.idFromName(String(key));
    return this.namespace.get(id);
  }

  async _call(key, path, payload = {}, { rowWrites = 0 } = {}) {
    if (!this.isConfigured()) {
      const err = new Error("Durable Object namespace not configured");
      err.code = "do_unavailable";
      throw err;
    }
    this.quotaMonitor?.recordDoRequest(rowWrites);
    try {
      const stub = this._stub(key);
      const resp = await stub.fetch(`https://supervisor.internal${path}`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        const err = new Error(data?.error || `Durable Object error HTTP ${resp.status}`);
        err.status = resp.status;
        err.code = resp.status === 429 ? "quota_exhausted" : "do_unavailable";
        throw err;
      }
      return data;
    } catch (err) {
      this.quotaMonitor?.recordDoError(err);
      throw err;
    }
  }

  async getByIdempotencyKey(projectId, idempotencyKey) {
    return this._call(`idem:${projectId}:${idempotencyKey}`, "/idem/get", { projectId, idempotencyKey });
  }

  async claimIdempotencyKey(projectId, idempotencyKey, requestId) {
    return this._call(
      `idem:${projectId}:${idempotencyKey}`,
      "/idem/claim",
      { projectId, idempotencyKey, requestId, backend: SUPERVISOR_BACKENDS.DURABLE_OBJECT },
      { rowWrites: 1 },
    );
  }

  async getRequest(requestId) {
    return this._call(`req:${requestId}`, "/request/get", { requestId });
  }

  async createRequest(record) {
    return this._call(`req:${record.request_id}`, "/request/create", { record }, { rowWrites: 2 });
  }

  async heartbeat(requestId, opts = {}) {
    return this._call(`req:${requestId}`, "/request/heartbeat", { requestId, ...opts }, { rowWrites: 1 });
  }

  async updateState(requestId, patch = {}, opts = {}) {
    return this._call(`req:${requestId}`, "/request/update", { requestId, patch, ...opts }, { rowWrites: 1 });
  }

  async claimRecovery(requestId, opts = {}) {
    return this._call(`req:${requestId}`, "/request/claim-recovery", { requestId, ...opts }, { rowWrites: 2 });
  }

  async finalize(requestId, finalization = {}, opts = {}) {
    return this._call(`req:${requestId}`, "/request/finalize", { requestId, finalization, ...opts }, { rowWrites: 2 });
  }

  async appendEvent(requestId, eventType, details = {}) {
    return this._call(`req:${requestId}`, "/request/event", { requestId, eventType, details }, { rowWrites: 1 });
  }

  async getEvents(requestId) {
    return this._call(`req:${requestId}`, "/request/events", { requestId });
  }
}

// ── FallbackController (backend selection, pinning & explicit transitions) ──
export class FallbackController {
  constructor({
    preferredBackend = SUPERVISOR_BACKENDS.DURABLE_OBJECT,
    circuitBreaker = new CircuitBreaker(),
    quotaMonitor = new QuotaMonitor(),
    onTransition = null,
  } = {}) {
    this.preferredBackend = preferredBackend;
    this.circuitBreaker = circuitBreaker;
    this.quotaMonitor = quotaMonitor;
    this.onTransition = onTransition;
    this.lastSelectedBackend = null;
    this.transitions = [];
  }

  _recordTransition(from, to, reason) {
    if (from === to) return;
    const ev = { from, to, reason, at: isoNow() };
    this.transitions.push(ev);
    if (this.transitions.length > 50) this.transitions.shift();
    this.lastSelectedBackend = to;
    if (typeof this.onTransition === "function") {
      try { this.onTransition(ev); } catch { /* noop */ }
    }
  }

  selectForNewRequest({ doSupervisor, kvSupervisor, requiresAtomicLock = true } = {}) {
    const doReady =
      doSupervisor?.isConfigured?.() &&
      this.circuitBreaker.allowRequest(SUPERVISOR_BACKENDS.DURABLE_OBJECT) &&
      !this.quotaMonitor.isDoNearLimit();
    const kvReady =
      kvSupervisor?.isConfigured?.() &&
      this.circuitBreaker.allowRequest(SUPERVISOR_BACKENDS.KV) &&
      !this.quotaMonitor.isKvWriteNearLimit();

    let chosen = SUPERVISOR_BACKENDS.DEGRADED_LOCAL;
    let reason = "all_backends_unavailable";

    if (requiresAtomicLock) {
      // Atomic locks / critical coordination MUST prefer Durable Objects.
      if (doReady) {
        chosen = SUPERVISOR_BACKENDS.DURABLE_OBJECT;
        reason = "healthy_atomic_primary";
      } else if (kvReady) {
        chosen = SUPERVISOR_BACKENDS.KV;
        reason = "do_unavailable_or_quota_degraded_kv";
      }
    } else if (this.preferredBackend === SUPERVISOR_BACKENDS.KV) {
      if (kvReady) {
        chosen = SUPERVISOR_BACKENDS.KV;
        reason = "preferred_healthy";
      } else if (doReady) {
        chosen = SUPERVISOR_BACKENDS.DURABLE_OBJECT;
        reason = this.quotaMonitor.isKvWriteNearLimit() ? "kv_quota_near_limit" : "kv_unhealthy";
      }
    } else {
      if (doReady) {
        chosen = SUPERVISOR_BACKENDS.DURABLE_OBJECT;
        reason = "preferred_healthy";
      } else if (kvReady) {
        chosen = SUPERVISOR_BACKENDS.KV;
        reason = this.quotaMonitor.isDoNearLimit() ? "do_quota_near_limit" : "do_unhealthy";
      }
    }

    if (this.lastSelectedBackend && this.lastSelectedBackend !== chosen) {
      this._recordTransition(this.lastSelectedBackend, chosen, reason);
    } else {
      this.lastSelectedBackend = chosen;
    }
    return { backend: chosen, reason };
  }

  recordBackendSuccess(backend) {
    if (backend === SUPERVISOR_BACKENDS.DURABLE_OBJECT || backend === SUPERVISOR_BACKENDS.KV) {
      this.circuitBreaker.recordSuccess(backend);
    }
  }

  recordBackendFailure(backend, err) {
    if (backend !== SUPERVISOR_BACKENDS.DURABLE_OBJECT && backend !== SUPERVISOR_BACKENDS.KV) return;
    if (isQuotaError(err)) {
      this.circuitBreaker.trip(backend, err);
    } else if (isUnavailableError(err)) {
      this.circuitBreaker.recordFailure(backend, err);
    }
  }

  snapshot() {
    return {
      preferredBackend: this.preferredBackend,
      lastSelectedBackend: this.lastSelectedBackend,
      breakers: this.circuitBreaker.snapshot(),
      quota: this.quotaMonitor.snapshot(),
      recentTransitions: this.transitions.slice(-10),
    };
  }
}

// ── SupervisorRouter (unified facade + strict backend pinning) ───────────────
export class SupervisorRouter {
  constructor({
    doSupervisor = null,
    kvSupervisor = null,
    fallbackController = new FallbackController(),
    logger = () => {},
  } = {}) {
    this.doSupervisor = doSupervisor;
    this.kvSupervisor = kvSupervisor;
    this.fallback = fallbackController;
    this.logger = logger;
    // In-isolate fallback store only used when both DO and KV are unavailable.
    this._localStore = new Map();
    this._localIdem = new Map();
    this._pinCache = new Map();
  }

  _adapter(backend) {
    if (backend === SUPERVISOR_BACKENDS.DURABLE_OBJECT) return this.doSupervisor;
    if (backend === SUPERVISOR_BACKENDS.KV) return this.kvSupervisor;
    return null;
  }

  pinRequest(requestId, backend) {
    this._pinCache.set(requestId, backend);
  }

  getPinnedBackend(requestId) {
    return this._pinCache.get(requestId) || null;
  }

  async resolvePinnedBackend(requestId) {
    const cached = this._pinCache.get(requestId);
    if (cached) return cached;
    // Read-only probe: DO first (strong consistency), then KV, then local.
    if (this.doSupervisor?.isConfigured?.() && this.fallback.circuitBreaker.allowRequest(SUPERVISOR_BACKENDS.DURABLE_OBJECT)) {
      try {
        const rec = await this.doSupervisor.getRequest(requestId);
        this.fallback.recordBackendSuccess(SUPERVISOR_BACKENDS.DURABLE_OBJECT);
        if (rec) {
          this.pinRequest(requestId, SUPERVISOR_BACKENDS.DURABLE_OBJECT);
          return SUPERVISOR_BACKENDS.DURABLE_OBJECT;
        }
      } catch (err) {
        this.fallback.recordBackendFailure(SUPERVISOR_BACKENDS.DURABLE_OBJECT, err);
      }
    }
    if (this.kvSupervisor?.isConfigured?.() && this.fallback.circuitBreaker.allowRequest(SUPERVISOR_BACKENDS.KV)) {
      try {
        const pin = await this.kvSupervisor.getPin(requestId);
        this.fallback.recordBackendSuccess(SUPERVISOR_BACKENDS.KV);
        if (pin?.backend) {
          this.pinRequest(requestId, pin.backend);
          return pin.backend;
        }
        const rec = await this.kvSupervisor.getRequest(requestId);
        if (rec) {
          this.pinRequest(requestId, SUPERVISOR_BACKENDS.KV);
          return SUPERVISOR_BACKENDS.KV;
        }
      } catch (err) {
        this.fallback.recordBackendFailure(SUPERVISOR_BACKENDS.KV, err);
      }
    }
    if (this._localStore.has(requestId)) {
      return SUPERVISOR_BACKENDS.DEGRADED_LOCAL;
    }
    return null;
  }

  async startRequest(record, { requiresAtomicLock = true } = {}) {
    const requestId = record.request_id;
    const projectId = record.project_id || "default";
    const idempotencyKey = record.idempotency_key || null;

    // 1. Safe duplicate-request detection via idempotency key.
    if (idempotencyKey) {
      const existing = await this.lookupIdempotencyKey(projectId, idempotencyKey);
      if (existing?.requestId) {
        const existingRec = await this.getRequest(existing.requestId);
        if (existingRec) {
          return {
            ok: true,
            duplicate: true,
            backend: existing.backend || existingRec.supervisor_backend,
            record: existingRec,
          };
        }
      }
    }

    // 2. Choose backend for NEW request. Never retry ambiguously across backends.
    const candidates = [];
    const primary = this.fallback.selectForNewRequest({
      doSupervisor: this.doSupervisor,
      kvSupervisor: this.kvSupervisor,
      requiresAtomicLock,
    });
    candidates.push(primary);
    const other =
      primary.backend === SUPERVISOR_BACKENDS.DURABLE_OBJECT
        ? SUPERVISOR_BACKENDS.KV
        : primary.backend === SUPERVISOR_BACKENDS.KV
          ? SUPERVISOR_BACKENDS.DURABLE_OBJECT
          : null;
    if (other && this._adapter(other)?.isConfigured?.() && this.fallback.circuitBreaker.allowRequest(other)) {
      candidates.push({ backend: other, reason: "secondary_before_commit" });
    }

    for (const candidate of candidates) {
      const adapter = this._adapter(candidate.backend);
      if (!adapter?.isConfigured?.()) continue;
      try {
        // Atomically claim idempotency key on DO before creating request record.
        if (idempotencyKey && candidate.backend === SUPERVISOR_BACKENDS.DURABLE_OBJECT) {
          const claim = await adapter.claimIdempotencyKey(projectId, idempotencyKey, requestId);
          if (claim && !claim.claimed && claim.requestId && claim.requestId !== requestId) {
            const existingRec = await adapter.getRequest(claim.requestId);
            this.fallback.recordBackendSuccess(candidate.backend);
            return {
              ok: true,
              duplicate: true,
              backend: SUPERVISOR_BACKENDS.DURABLE_OBJECT,
              record: existingRec || { request_id: claim.requestId, provider_status: PROVIDER_STATUS.UNKNOWN },
            };
          }
        }
        const created = await adapter.createRequest({
          ...record,
          supervisor_backend: candidate.backend,
        });
        this.fallback.recordBackendSuccess(candidate.backend);
        this.pinRequest(requestId, candidate.backend);
        if (idempotencyKey && candidate.backend === SUPERVISOR_BACKENDS.KV) {
          this._localIdem.set(`${projectId}:${idempotencyKey}`, { requestId, backend: candidate.backend });
        }
        this.logger("supervisor_request_started", {
          request_id: requestId,
          supervisor_backend: candidate.backend,
          reason: candidate.reason,
          duplicate: Boolean(created.duplicate),
        });
        return {
          ok: true,
          duplicate: Boolean(created.duplicate),
          backend: candidate.backend,
          record: created.record,
        };
      } catch (err) {
        this.fallback.recordBackendFailure(candidate.backend, err);
        this.logger("supervisor_backend_error", {
          request_id: requestId,
          supervisor_backend: candidate.backend,
          op: "startRequest",
          error: String(err?.message || err),
          ambiguous: isAmbiguousWriteError(err),
        });
        // CRITICAL: Never blindly retry a state-changing operation against
        // another backend after an ambiguous failure (write may have committed).
        if (isAmbiguousWriteError(err) && !isQuotaError(err)) {
          this.pinRequest(requestId, candidate.backend);
          return {
            ok: false,
            ambiguous: true,
            backend: candidate.backend,
            error: String(err?.message || err),
            record: {
              ...record,
              supervisor_backend: candidate.backend,
              provider_status: PROVIDER_STATUS.UNKNOWN,
              persistence_status: PERSISTENCE_STATUS.FAILED,
              delivery_status: DELIVERY_STATUS.PENDING,
            },
          };
        }
        // Definitively rejected (e.g. quota exceeded 429 or unconfigured): safe to fail over to next candidate.
      }
    }

    // 3. Graceful degraded local fallback (in-isolate only; clearly marked non-durable).
    const localRec = {
      ...record,
      supervisor_backend: SUPERVISOR_BACKENDS.DEGRADED_LOCAL,
      fencing_token: 1,
      updated_at: isoNow(),
    };
    this._localStore.set(requestId, localRec);
    if (idempotencyKey) {
      this._localIdem.set(`${projectId}:${idempotencyKey}`, { requestId, backend: SUPERVISOR_BACKENDS.DEGRADED_LOCAL });
    }
    this.pinRequest(requestId, SUPERVISOR_BACKENDS.DEGRADED_LOCAL);
    this.logger("supervisor_degraded_local", { request_id: requestId });
    return { ok: true, duplicate: false, degraded: true, backend: SUPERVISOR_BACKENDS.DEGRADED_LOCAL, record: localRec };
  }

  async lookupIdempotencyKey(projectId, idempotencyKey) {
    if (!idempotencyKey) return null;
    if (this.doSupervisor?.isConfigured?.() && this.fallback.circuitBreaker.allowRequest(SUPERVISOR_BACKENDS.DURABLE_OBJECT)) {
      try {
        const res = await this.doSupervisor.getByIdempotencyKey(projectId, idempotencyKey);
        this.fallback.recordBackendSuccess(SUPERVISOR_BACKENDS.DURABLE_OBJECT);
        if (res?.requestId) return { requestId: res.requestId, backend: res.backend || SUPERVISOR_BACKENDS.DURABLE_OBJECT };
      } catch (err) {
        this.fallback.recordBackendFailure(SUPERVISOR_BACKENDS.DURABLE_OBJECT, err);
      }
    }
    if (this.kvSupervisor?.isConfigured?.() && this.fallback.circuitBreaker.allowRequest(SUPERVISOR_BACKENDS.KV)) {
      try {
        const res = await this.kvSupervisor.getByIdempotencyKey(projectId, idempotencyKey);
        this.fallback.recordBackendSuccess(SUPERVISOR_BACKENDS.KV);
        if (res?.requestId) return { requestId: res.requestId, backend: res.backend || SUPERVISOR_BACKENDS.KV };
      } catch (err) {
        this.fallback.recordBackendFailure(SUPERVISOR_BACKENDS.KV, err);
      }
    }
    return this._localIdem.get(`${projectId}:${idempotencyKey}`) || null;
  }

  async getRequest(requestId) {
    const backend = await this.resolvePinnedBackend(requestId);
    if (!backend) return null;
    if (backend === SUPERVISOR_BACKENDS.DEGRADED_LOCAL) return this._localStore.get(requestId) || null;
    const adapter = this._adapter(backend);
    try {
      const rec = await adapter.getRequest(requestId);
      this.fallback.recordBackendSuccess(backend);
      return rec;
    } catch (err) {
      this.fallback.recordBackendFailure(backend, err);
      throw err;
    }
  }

  async heartbeat(requestId, opts = {}) {
    const backend = await this.resolvePinnedBackend(requestId);
    if (!backend) return { ok: false, reason: "not_found" };
    if (backend === SUPERVISOR_BACKENDS.DEGRADED_LOCAL) {
      const rec = this._localStore.get(requestId);
      if (!rec) return { ok: false, reason: "not_found" };
      if (opts.fencingToken != null && Number(rec.fencing_token) !== Number(opts.fencingToken)) {
        return { ok: false, reason: "stale_fencing_token" };
      }
      rec.lease_expires_at = new Date(nowMs() + (opts.leaseMs || FREE_TIER_LIMITS.DEFAULT_LEASE_MS)).toISOString();
      if (opts.lastSeq != null) rec.last_seq = Math.max(rec.last_seq || 0, opts.lastSeq);
      rec.updated_at = isoNow();
      return { ok: true, record: rec };
    }
    const adapter = this._adapter(backend);
    return adapter.heartbeat(requestId, opts);
  }

  async updateState(requestId, patch = {}, opts = {}) {
    const backend = await this.resolvePinnedBackend(requestId);
    if (!backend) return { ok: false, reason: "not_found" };
    if (backend === SUPERVISOR_BACKENDS.DEGRADED_LOCAL) {
      const rec = this._localStore.get(requestId);
      if (!rec) return { ok: false, reason: "not_found" };
      if (opts.fencingToken != null && Number(rec.fencing_token) !== Number(opts.fencingToken)) {
        return { ok: false, reason: "stale_fencing_token" };
      }
      Object.assign(rec, patch, { updated_at: isoNow() });
      return { ok: true, record: rec };
    }
    return this._adapter(backend).updateState(requestId, patch, opts);
  }

  async claimRecovery(requestId, opts = {}) {
    // Strictly pinned to original backend — never migrate an active request blindly.
    const backend = await this.resolvePinnedBackend(requestId);
    if (!backend) return { ok: false, reason: "not_found" };
    if (backend === SUPERVISOR_BACKENDS.DEGRADED_LOCAL) {
      const rec = this._localStore.get(requestId);
      if (!rec) return { ok: false, reason: "not_found" };
      const leaseExp = rec.lease_expires_at ? Date.parse(rec.lease_expires_at) : 0;
      if (leaseExp > nowMs()) return { ok: false, reason: "lease_active", leaseExpiresAt: rec.lease_expires_at };
      const nextToken = (Number(rec.fencing_token) || 0) + 1;
      rec.owner_worker_id = opts.ownerWorkerId;
      rec.fencing_token = nextToken;
      rec.lease_expires_at = new Date(nowMs() + (opts.leaseMs || FREE_TIER_LIMITS.DEFAULT_LEASE_MS)).toISOString();
      if (rec.provider_status === PROVIDER_STATUS.RUNNING) rec.provider_status = PROVIDER_STATUS.UNKNOWN;
      rec.recovery_attempts = (Number(rec.recovery_attempts) || 0) + 1;
      rec.updated_at = isoNow();
      return { ok: true, backend, fencingToken: nextToken, record: rec };
    }
    const res = await this._adapter(backend).claimRecovery(requestId, opts);
    return { ...res, backend };
  }

  async finalize(requestId, finalization = {}, opts = {}) {
    const backend = await this.resolvePinnedBackend(requestId);
    if (!backend) return { ok: false, reason: "not_found" };
    if (backend === SUPERVISOR_BACKENDS.DEGRADED_LOCAL) {
      const rec = this._localStore.get(requestId);
      if (!rec) return { ok: false, reason: "not_found" };
      if (rec.provider_status === PROVIDER_STATUS.COMPLETED && rec.persistence_status !== PERSISTENCE_STATUS.NONE) {
        return { ok: true, idempotent: true, backend, record: rec };
      }
      if (opts.fencingToken != null && Number(rec.fencing_token) !== Number(opts.fencingToken)) {
        return { ok: false, reason: "stale_fencing_token" };
      }
      Object.assign(rec, finalization, {
        provider_status: finalization.provider_status || PROVIDER_STATUS.COMPLETED,
        persistence_status: finalization.persistence_status || PERSISTENCE_STATUS.PARTIAL,
        provider_completed_at: rec.provider_completed_at || isoNow(),
        persisted_at: isoNow(),
        updated_at: isoNow(),
      });
      return { ok: true, idempotent: false, backend, record: rec };
    }
    const res = await this._adapter(backend).finalize(requestId, finalization, opts);
    return { ...res, backend };
  }
}

// ── RequestRecoveryManager (safe lifecycle, fencing & 5-step finalization) ───
export class RequestRecoveryManager {
  constructor({
    router,
    persistToSupabase = null,
    logger = () => {},
    workerId = null,
  } = {}) {
    this.router = router;
    this.persistToSupabase = persistToSupabase;
    this.logger = logger;
    this.workerId = workerId || `worker_${crypto.randomUUID().slice(0, 12)}`;
  }

  newRequestRecord({
    requestId = null,
    projectId = "default",
    idempotencyKey = null,
    executionMode = EXECUTION_MODE.LIVE_STREAM,
    protocol = "openai_chat",
    requestedModel = "",
    providerKey = "",
    leaseMs = FREE_TIER_LIMITS.DEFAULT_LEASE_MS,
  } = {}) {
    const id = requestId || `req_${crypto.randomUUID().replace(/-/g, "")}`;
    return {
      request_id: id,
      project_id: projectId,
      idempotency_key: idempotencyKey || null,
      execution_mode: executionMode,
      protocol,
      requested_model: requestedModel,
      served_model: null,
      provider_key: providerKey,
      credential_ref: null,
      provider_status: PROVIDER_STATUS.PENDING,
      persistence_status: PERSISTENCE_STATUS.NONE,
      delivery_status: DELIVERY_STATUS.PENDING,
      owner_worker_id: this.workerId,
      fencing_token: 1,
      lease_expires_at: new Date(nowMs() + leaseMs).toISOString(),
      result_text: null,
      result_json: null,
      result_ref: null,
      finish_reason: null,
      last_seq: 0,
      prompt_tokens: 0,
      completion_tokens: 0,
      total_tokens: 0,
      ttft_ms: null,
      total_ms: null,
      disconnect_reason: null,
      error_code: null,
      error_message: null,
      recovery_attempts: 0,
      duplicate_prevented: false,
      created_at: isoNow(),
      provider_completed_at: null,
      persisted_at: null,
      delivered_at: null,
      updated_at: isoNow(),
    };
  }

  async beginRequest(opts = {}) {
    const record = this.newRequestRecord(opts);
    const res = await this.router.startRequest(record, { requiresAtomicLock: true });
    if (res.duplicate) {
      this.logger("supervisor_duplicate_prevented", {
        idempotency_key: opts.idempotencyKey,
        existing_request_id: res.record?.request_id,
        provider_status: res.record?.provider_status,
        persistence_status: res.record?.persistence_status,
      });
      return {
        ...res,
        shouldExecuteProvider: false, // NEVER auto-execute on duplicate
        action: this._duplicateAction(res.record),
      };
    }
    if (res.ambiguous) {
      return {
        ...res,
        shouldExecuteProvider: false, // Outcome unknown: do NOT double-bill
        action: "return_unknown",
      };
    }
    return {
      ...res,
      shouldExecuteProvider: true,
      action: "execute",
    };
  }

  _duplicateAction(rec) {
    if (!rec) return "return_unknown";
    if (
      rec.provider_status === PROVIDER_STATUS.COMPLETED &&
      rec.persistence_status &&
      rec.persistence_status !== PERSISTENCE_STATUS.NONE &&
      rec.persistence_status !== PERSISTENCE_STATUS.FAILED
    ) {
      return "return_persisted_result";
    }
    if (rec.provider_status === PROVIDER_STATUS.RUNNING) return "return_in_progress";
    if (rec.provider_status === PROVIDER_STATUS.UNKNOWN) return "return_unknown";
    if (rec.provider_status === PROVIDER_STATUS.FAILED || rec.provider_status === PROVIDER_STATUS.TIMEOUT) {
      return "return_failed_no_auto_replay";
    }
    return "return_unknown";
  }

  async markRunning(requestId, { fencingToken, providerKey, credentialRef, servedModel } = {}) {
    return this.router.updateState(
      requestId,
      {
        provider_status: PROVIDER_STATUS.RUNNING,
        ...(providerKey ? { provider_key: providerKey } : {}),
        ...(credentialRef ? { credential_ref: credentialRef } : {}),
        ...(servedModel ? { served_model: servedModel } : {}),
      },
      { fencingToken },
    );
  }

  async markUnknown(requestId, { fencingToken, errorCode = "provider_outcome_unknown", errorMessage = "Provider outcome ambiguous after timeout or interruption." } = {}) {
    return this.router.updateState(
      requestId,
      {
        provider_status: PROVIDER_STATUS.UNKNOWN,
        error_code: errorCode,
        error_message: errorMessage,
      },
      { fencingToken },
    );
  }

  /**
   * Safe, idempotent 5-step finalization protocol:
   *   1. Record provider final event & completion state.
   *   2. Record final usage & latency metadata.
   *   3. Persist final output or durable reference to pinned supervisor backend.
   *   4. Mark request completed (persisted separately from delivery).
   *   5. Best-effort long-term mirror to Supabase (outside critical path;
   *      Supabase outage NEVER flips a persisted DO/KV result back to failed).
   */
  async finalizeSafely(requestId, {
    fencingToken,
    providerStatus = PROVIDER_STATUS.COMPLETED,
    resultText = null,
    resultJson = null,
    resultRef = null,
    finishReason = null,
    usage = null,
    ttftMs = null,
    totalMs = null,
    lastSeq = 0,
    deliveryStatus = DELIVERY_STATUS.PENDING,
    disconnectReason = null,
    errorCode = null,
    errorMessage = null,
  } = {}) {
    const promptTokens = usage?.prompt_tokens ?? 0;
    const completionTokens = usage?.completion_tokens ?? 0;
    const totalTokens = usage?.total_tokens ?? promptTokens + completionTokens;

    const payload = {
      provider_status: providerStatus,
      finish_reason: finishReason,
      result_text: resultText,
      result_json: resultJson,
      result_ref: resultRef,
      prompt_tokens: promptTokens,
      completion_tokens: completionTokens,
      total_tokens: totalTokens,
      ttft_ms: ttftMs,
      total_ms: totalMs,
      last_seq: lastSeq,
      delivery_status: deliveryStatus,
      disconnect_reason: disconnectReason,
      error_code: errorCode,
      error_message: errorMessage,
    };

    // Steps 1-4: atomic/idempotent finalization on the pinned supervisor backend.
    const res = await this.router.finalize(requestId, payload, { fencingToken });
    if (!res?.ok) {
      return res;
    }

    // Step 5: long-term persistence in Supabase (best-effort; degrades gracefully).
    // Skip if already mirrored durably to Supabase on an earlier idempotent call.
    if (res.idempotent && res.record?.persistence_status === PERSISTENCE_STATUS.PERSISTED_SUPABASE) {
      return { ...res, supabasePersisted: true };
    }
    let supabasePersisted = false;
    if (typeof this.persistToSupabase === "function") {
      try {
        await this.persistToSupabase({
          ...res.record,
          ...payload,
          persistence_status: PERSISTENCE_STATUS.PERSISTED_SUPABASE,
        });
        supabasePersisted = true;
        await this.router.updateState(
          requestId,
          { persistence_status: PERSISTENCE_STATUS.PERSISTED_SUPABASE },
          { fencingToken },
        ).catch(() => {});
      } catch (err) {
        this.router.fallback?.quotaMonitor?.recordSupabaseError?.();
        this.logger("supervisor_supabase_persist_failed", {
          request_id: requestId,
          error: String(err?.message || err),
        });
      }
    }

    return {
      ...res,
      supabasePersisted,
      record: {
        ...res.record,
        ...(supabasePersisted ? { persistence_status: PERSISTENCE_STATUS.PERSISTED_SUPABASE } : {}),
      },
    };
  }

  async markDelivered(requestId, { fencingToken, lastSeq = null } = {}) {
    return this.router.updateState(
      requestId,
      {
        delivery_status: DELIVERY_STATUS.DELIVERED,
        delivered_at: isoNow(),
        ...(lastSeq != null ? { last_seq: lastSeq } : {}),
      },
      { fencingToken },
    );
  }

  async markDisconnected(requestId, { fencingToken, reason = "client_disconnected", lastSeq = null, recoverable = false } = {}) {
    return this.router.updateState(
      requestId,
      {
        delivery_status: recoverable ? DELIVERY_STATUS.RECOVERABLE : DELIVERY_STATUS.DISCONNECTED,
        disconnect_reason: reason,
        ...(lastSeq != null ? { last_seq: lastSeq } : {}),
      },
      { fencingToken },
    );
  }

  async recoverRequest(requestId) {
    const claim = await this.router.claimRecovery(requestId, { ownerWorkerId: this.workerId });
    if (!claim?.ok) return { ...claim, safeToReplayProvider: false };
    const rec = claim.record;
    // CRITICAL SAFETY RULE: never automatically repeat a potentially billable
    // provider request if its previous execution outcome is UNKNOWN or RUNNING.
    const safeToReplayProvider = rec.provider_status === PROVIDER_STATUS.PENDING;
    return {
      ...claim,
      safeToReplayProvider,
      hasPersistedResult:
        rec.provider_status === PROVIDER_STATUS.COMPLETED &&
        rec.persistence_status !== PERSISTENCE_STATUS.NONE &&
        rec.persistence_status !== PERSISTENCE_STATUS.FAILED,
    };
  }
}

// ── SQLite-backed Cloudflare Durable Object ──────────────────────────────────
export class RequestSupervisorDO {
  constructor(state, env) {
    this.state = state;
    this.env = env;
    this.sql = state?.storage?.sql || null;
    this._schemaReady = false;
  }

  _ensureSchema() {
    if (this._schemaReady || !this.sql) return;
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS requests (
        request_id TEXT PRIMARY KEY,
        payload_json TEXT NOT NULL,
        fencing_token INTEGER NOT NULL DEFAULT 1,
        lease_expires_at_ms INTEGER NOT NULL DEFAULT 0,
        provider_status TEXT NOT NULL DEFAULT 'pending',
        persistence_status TEXT NOT NULL DEFAULT 'none',
        delivery_status TEXT NOT NULL DEFAULT 'pending',
        updated_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS idempotency (
        idem_key TEXT PRIMARY KEY,
        request_id TEXT NOT NULL,
        backend TEXT NOT NULL,
        created_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        request_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        details_json TEXT NOT NULL,
        created_at TEXT NOT NULL
      );
    `);
    this._schemaReady = true;
  }

  _readRow(requestId) {
    const rows = this.sql.exec("SELECT payload_json, fencing_token, lease_expires_at_ms, provider_status, persistence_status, delivery_status FROM requests WHERE request_id = ?", requestId).toArray();
    if (!rows.length) return null;
    return JSON.parse(rows[0].payload_json);
  }

  _writeRow(rec) {
    const leaseMs = rec.lease_expires_at ? Date.parse(rec.lease_expires_at) : 0;
    this.sql.exec(
      `INSERT INTO requests (request_id, payload_json, fencing_token, lease_expires_at_ms, provider_status, persistence_status, delivery_status, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(request_id) DO UPDATE SET
         payload_json = excluded.payload_json,
         fencing_token = excluded.fencing_token,
         lease_expires_at_ms = excluded.lease_expires_at_ms,
         provider_status = excluded.provider_status,
         persistence_status = excluded.persistence_status,
         delivery_status = excluded.delivery_status,
         updated_at = excluded.updated_at`,
      rec.request_id,
      JSON.stringify(rec),
      Number(rec.fencing_token) || 1,
      Number.isFinite(leaseMs) ? leaseMs : 0,
      rec.provider_status || PROVIDER_STATUS.PENDING,
      rec.persistence_status || PERSISTENCE_STATUS.NONE,
      rec.delivery_status || DELIVERY_STATUS.PENDING,
      rec.updated_at || isoNow(),
    );
  }

  _logEvent(requestId, eventType, details = {}) {
    this.sql.exec(
      "INSERT INTO events (request_id, event_type, details_json, created_at) VALUES (?, ?, ?, ?)",
      requestId,
      eventType,
      JSON.stringify(details),
      isoNow(),
    );
  }

  async fetch(request) {
    try {
      this._ensureSchema();
      const url = new URL(request.url);
      const body = await request.json().catch(() => ({}));
      const path = url.pathname;

      if (path === "/idem/get") {
        const key = `${body.projectId || "default"}:${body.idempotencyKey}`;
        const rows = this.sql.exec("SELECT request_id, backend, created_at FROM idempotency WHERE idem_key = ?", key).toArray();
        return Response.json(rows.length ? { requestId: rows[0].request_id, backend: rows[0].backend, createdAt: rows[0].created_at } : null);
      }

      if (path === "/idem/claim") {
        const key = `${body.projectId || "default"}:${body.idempotencyKey}`;
        const existing = this.sql.exec("SELECT request_id, backend FROM idempotency WHERE idem_key = ?", key).toArray();
        if (existing.length) {
          return Response.json({ claimed: false, requestId: existing[0].request_id, backend: existing[0].backend });
        }
        this.sql.exec(
          "INSERT INTO idempotency (idem_key, request_id, backend, created_at) VALUES (?, ?, ?, ?)",
          key,
          body.requestId,
          body.backend || SUPERVISOR_BACKENDS.DURABLE_OBJECT,
          isoNow(),
        );
        return Response.json({ claimed: true, requestId: body.requestId, backend: body.backend || SUPERVISOR_BACKENDS.DURABLE_OBJECT });
      }

      if (path === "/request/get") {
        return Response.json(this._readRow(body.requestId));
      }

      if (path === "/request/create") {
        const rec = body.record;
        const existing = this._readRow(rec.request_id);
        if (existing) {
          return Response.json({ ok: true, created: false, duplicate: true, record: existing });
        }
        const stored = {
          ...rec,
          supervisor_backend: SUPERVISOR_BACKENDS.DURABLE_OBJECT,
          fencing_token: Number(rec.fencing_token) || 1,
          updated_at: isoNow(),
        };
        this._writeRow(stored);
        this._logEvent(rec.request_id, "created", { fencing_token: stored.fencing_token, execution_mode: stored.execution_mode });
        return Response.json({ ok: true, created: true, duplicate: false, record: stored });
      }

      if (path === "/request/heartbeat") {
        const rec = this._readRow(body.requestId);
        if (!rec) return Response.json({ ok: false, reason: "not_found" });
        if (body.fencingToken != null && Number(rec.fencing_token) !== Number(body.fencingToken)) {
          return Response.json({ ok: false, reason: "stale_fencing_token", currentFencingToken: rec.fencing_token });
        }
        if (body.ownerWorkerId && rec.owner_worker_id && rec.owner_worker_id !== body.ownerWorkerId) {
          return Response.json({ ok: false, reason: "not_owner", currentOwner: rec.owner_worker_id });
        }
        rec.lease_expires_at = new Date(nowMs() + (body.leaseMs || FREE_TIER_LIMITS.DEFAULT_LEASE_MS)).toISOString();
        if (body.lastSeq != null) rec.last_seq = Math.max(rec.last_seq || 0, body.lastSeq);
        rec.updated_at = isoNow();
        this._writeRow(rec);
        return Response.json({ ok: true, record: rec });
      }

      if (path === "/request/update") {
        const rec = this._readRow(body.requestId);
        if (!rec) return Response.json({ ok: false, reason: "not_found" });
        if (body.fencingToken != null && Number(rec.fencing_token) !== Number(body.fencingToken)) {
          return Response.json({ ok: false, reason: "stale_fencing_token", currentFencingToken: rec.fencing_token });
        }
        const updated = { ...rec, ...(body.patch || {}), updated_at: isoNow() };
        this._writeRow(updated);
        return Response.json({ ok: true, record: updated });
      }

      if (path === "/request/claim-recovery") {
        const rec = this._readRow(body.requestId);
        if (!rec) return Response.json({ ok: false, reason: "not_found" });
        if ([PROVIDER_STATUS.COMPLETED, PROVIDER_STATUS.FAILED, PROVIDER_STATUS.CANCELLED].includes(rec.provider_status)) {
          return Response.json({ ok: false, reason: "already_terminal", record: rec });
        }
        const leaseExp = rec.lease_expires_at ? Date.parse(rec.lease_expires_at) : 0;
        if (leaseExp > nowMs()) {
          return Response.json({ ok: false, reason: "lease_active", leaseExpiresAt: rec.lease_expires_at, record: rec });
        }
        const nextToken = (Number(rec.fencing_token) || 0) + 1;
        // CRITICAL: Never automatically flip a RUNNING execution back to PENDING;
        // mark it UNKNOWN so recovery cannot duplicate a billable provider call.
        if (rec.provider_status === PROVIDER_STATUS.RUNNING) {
          rec.provider_status = PROVIDER_STATUS.UNKNOWN;
        }
        rec.owner_worker_id = body.ownerWorkerId;
        rec.fencing_token = nextToken;
        rec.lease_expires_at = new Date(nowMs() + (body.leaseMs || FREE_TIER_LIMITS.DEFAULT_LEASE_MS)).toISOString();
        rec.recovery_attempts = (Number(rec.recovery_attempts) || 0) + 1;
        rec.updated_at = isoNow();
        this._writeRow(rec);
        this._logEvent(body.requestId, "recovery_claimed", { owner: body.ownerWorkerId, fencing_token: nextToken, provider_status: rec.provider_status });
        return Response.json({ ok: true, fencingToken: nextToken, record: rec });
      }

      if (path === "/request/finalize") {
        const rec = this._readRow(body.requestId);
        if (!rec) return Response.json({ ok: false, reason: "not_found" });
        // Idempotent finalization: repeated finalize calls never overwrite or re-execute.
        if (
          rec.provider_status === PROVIDER_STATUS.COMPLETED &&
          [PERSISTENCE_STATUS.PERSISTED_DO, PERSISTENCE_STATUS.PERSISTED_KV, PERSISTENCE_STATUS.PERSISTED_SUPABASE].includes(rec.persistence_status)
        ) {
          return Response.json({ ok: true, idempotent: true, record: rec });
        }
        if (body.fencingToken != null && Number(rec.fencing_token) !== Number(body.fencingToken)) {
          return Response.json({ ok: false, reason: "stale_fencing_token", currentFencingToken: rec.fencing_token });
        }
        const fin = body.finalization || {};
        const resultText = fin.result_text != null ? String(fin.result_text) : rec.result_text;
        const capped = resultText && byteLength(resultText) > FREE_TIER_LIMITS.MAX_INLINE_RESULT_BYTES
          ? null
          : resultText;
        const updated = {
          ...rec,
          provider_status: fin.provider_status || PROVIDER_STATUS.COMPLETED,
          persistence_status: fin.persistence_status || (capped != null || fin.result_ref ? PERSISTENCE_STATUS.PERSISTED_DO : PERSISTENCE_STATUS.PARTIAL),
          delivery_status: fin.delivery_status || rec.delivery_status || DELIVERY_STATUS.PENDING,
          result_text: capped,
          result_json: fin.result_json ?? rec.result_json ?? null,
          result_ref: fin.result_ref || rec.result_ref || null,
          finish_reason: fin.finish_reason ?? rec.finish_reason ?? null,
          prompt_tokens: fin.prompt_tokens ?? rec.prompt_tokens ?? 0,
          completion_tokens: fin.completion_tokens ?? rec.completion_tokens ?? 0,
          total_tokens: fin.total_tokens ?? rec.total_tokens ?? 0,
          ttft_ms: fin.ttft_ms ?? rec.ttft_ms ?? null,
          total_ms: fin.total_ms ?? rec.total_ms ?? null,
          last_seq: fin.last_seq != null ? Math.max(rec.last_seq || 0, fin.last_seq) : (rec.last_seq || 0),
          disconnect_reason: fin.disconnect_reason ?? rec.disconnect_reason ?? null,
          error_code: fin.error_code ?? rec.error_code ?? null,
          error_message: fin.error_message ?? rec.error_message ?? null,
          provider_completed_at: rec.provider_completed_at || isoNow(),
          persisted_at: isoNow(),
          updated_at: isoNow(),
        };
        this._writeRow(updated);
        this._logEvent(body.requestId, "finalized", {
          provider_status: updated.provider_status,
          persistence_status: updated.persistence_status,
          delivery_status: updated.delivery_status,
          total_tokens: updated.total_tokens,
        });
        return Response.json({ ok: true, idempotent: false, record: updated });
      }

      if (path === "/request/event") {
        this._logEvent(body.requestId, body.eventType || "event", body.details || {});
        return Response.json({ ok: true });
      }

      if (path === "/request/events") {
        const rows = this.sql.exec(
          "SELECT event_type, details_json, created_at FROM events WHERE request_id = ? ORDER BY id ASC LIMIT 100",
          body.requestId,
        ).toArray();
        return Response.json(rows.map((r) => ({ type: r.event_type, details: JSON.parse(r.details_json), created_at: r.created_at })));
      }

      return Response.json({ error: `Unknown supervisor path: ${path}` }, { status: 404 });
    } catch (err) {
      return Response.json({ error: String(err?.message || err) }, { status: 500 });
    }
  }
}
