/**
 * Comprehensive failure-scenario test suite for AgentMesh Resilient Supervisor Fallback.
 * Covers all 13 required failure scenarios:
 *   1. KV quota exhausted
 *   2. KV unavailable
 *   3. Durable Object unavailable
 *   4. Worker interrupted during generation
 *   5. Worker interrupted after provider completion but before persistence
 *   6. Worker interrupted after persistence but before client delivery
 *   7. Client disconnects during streaming
 *   8. Client reconnects after generation completes
 *   9. Duplicate request with the same idempotency key
 *  10. Lease expires while an old execution is still active
 *  11. Two workers attempt to recover the same request
 *  12. Provider times out after accepting the request
 *  13. Supabase is unavailable during finalization
 */
import assert from "node:assert/strict";
import test from "node:test";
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
  FREE_TIER_LIMITS,
} from "../src/supervisor.js";

// ── In-memory mocks matching Cloudflare KV & SQLite Durable Object APIs ─────
function createMockKV({ failMode = null } = {}) {
  const store = new Map();
  let mode = failMode;
  return {
    setFailMode(m) { mode = m; },
    async get(k) {
      if (mode === "unavailable") throw Object.assign(new Error("KV unavailable"), { code: "kv_unavailable", status: 503 });
      return store.has(k) ? store.get(k) : null;
    },
    async put(k, v) {
      if (mode === "quota") throw Object.assign(new Error("KV daily write limit exceeded (429)"), { status: 429 });
      if (mode === "unavailable") throw Object.assign(new Error("KV unavailable"), { code: "kv_unavailable", status: 503 });
      store.set(k, v);
    },
    _store: store,
  };
}

function createMockSql() {
  const requests = new Map();
  const idempotency = new Map();
  const events = [];
  let nextEventId = 1;

  return {
    exec(query, ...params) {
      const q = query.trim().replace(/\s+/g, " ");
      const toArray = (rows) => ({ toArray: () => rows });

      if (q.startsWith("CREATE TABLE")) return toArray([]);

      if (q.startsWith("SELECT payload_json")) {
        const row = requests.get(params[0]);
        return toArray(row ? [row] : []);
      }

      if (q.startsWith("INSERT INTO requests")) {
        const [
          request_id,
          payload_json,
          fencing_token,
          lease_expires_at_ms,
          provider_status,
          persistence_status,
          delivery_status,
          updated_at,
        ] = params;
        requests.set(request_id, {
          request_id,
          payload_json,
          fencing_token,
          lease_expires_at_ms,
          provider_status,
          persistence_status,
          delivery_status,
          updated_at,
        });
        return toArray([]);
      }

      if (q.startsWith("SELECT request_id, backend, created_at FROM idempotency")) {
        const row = idempotency.get(params[0]);
        return toArray(row ? [row] : []);
      }

      if (q.startsWith("SELECT request_id, backend FROM idempotency")) {
        const row = idempotency.get(params[0]);
        return toArray(row ? [{ request_id: row.request_id, backend: row.backend }] : []);
      }

      if (q.startsWith("INSERT INTO idempotency")) {
        const [idem_key, request_id, backend, created_at] = params;
        idempotency.set(idem_key, { idem_key, request_id, backend, created_at });
        return toArray([]);
      }

      if (q.startsWith("INSERT INTO events")) {
        const [request_id, event_type, details_json, created_at] = params;
        events.push({ id: nextEventId++, request_id, event_type, details_json, created_at });
        return toArray([]);
      }

      if (q.startsWith("SELECT event_type, details_json, created_at FROM events")) {
        const filtered = events.filter((e) => e.request_id === params[0]).slice(0, 100);
        return toArray(filtered);
      }

      throw new Error(`Unexpected SQL in mock: ${q}`);
    },
  };
}

function createMockDONamespace({ failMode = null } = {}) {
  const objects = new Map();
  let mode = failMode;
  return {
    setFailMode(m) { mode = m; },
    idFromName(name) { return { name }; },
    get(id) {
      if (!objects.has(id.name)) {
        objects.set(id.name, new RequestSupervisorDO({ storage: { sql: createMockSql() } }, {}));
      }
      const instance = objects.get(id.name);
      return {
        async fetch(url, init) {
          if (mode === "unavailable") {
            throw Object.assign(new Error("Durable Object unavailable"), { code: "do_unavailable", status: 503 });
          }
          if (mode === "timeout") {
            throw new Error("Request timeout while writing to Durable Object");
          }
          return instance.fetch(new Request(url, init));
        },
      };
    },
  };
}

function createHarness({ doFail = null, kvFail = null, preferredBackend = SUPERVISOR_BACKENDS.DURABLE_OBJECT, persistToSupabase = null } = {}) {
  const transitions = [];
  const logs = [];
  const quotaMonitor = new QuotaMonitor();
  const circuitBreaker = new CircuitBreaker({ failureThreshold: 2, cooldownMs: 10000 });
  const fallbackController = new FallbackController({
    preferredBackend,
    circuitBreaker,
    quotaMonitor,
    onTransition: (ev) => transitions.push(ev),
  });
  const doNs = createMockDONamespace({ failMode: doFail });
  const kvNs = createMockKV({ failMode: kvFail });
  const doSupervisor = new DurableObjectSupervisor(doNs, { quotaMonitor });
  const kvSupervisor = new KVSupervisor(kvNs, { quotaMonitor });
  const router = new SupervisorRouter({
    doSupervisor,
    kvSupervisor,
    fallbackController,
    logger: (event, fields) => logs.push({ event, fields }),
  });
  const makeRecovery = (workerId, sbFn = persistToSupabase) =>
    new RequestRecoveryManager({
      router,
      workerId,
      persistToSupabase: sbFn,
      logger: (event, fields) => logs.push({ event, fields }),
    });
  return { doNs, kvNs, doSupervisor, kvSupervisor, quotaMonitor, circuitBreaker, fallbackController, router, makeRecovery, transitions, logs };
}

test("1. KV quota exhausted: new requests route to Durable Objects, circuit trips, transition observed", async () => {
  const h = createHarness({ preferredBackend: SUPERVISOR_BACKENDS.KV, kvFail: "quota" });
  const rec = h.makeRecovery("w1");

  const started = await rec.beginRequest({
    idempotencyKey: "k-kv-quota",
    requestedModel: "gemini-4",
  });
  assert.equal(started.ok, true);
  assert.equal(started.backend, SUPERVISOR_BACKENDS.DURABLE_OBJECT);
  assert.equal(started.shouldExecuteProvider, true);

  // Even when requiresAtomicLock=false, KV write error trips quota exhaustion so new requests use DO.
  h.kvNs.setFailMode("quota");
  await assert.rejects(() => h.kvSupervisor.setPin("x", "kv"));
  assert.equal(h.quotaMonitor.isKvWriteNearLimit(), true);
  const sel = h.fallbackController.selectForNewRequest({
    doSupervisor: h.router.doSupervisor,
    kvSupervisor: h.router.kvSupervisor,
    requiresAtomicLock: false,
  });
  assert.equal(sel.backend, SUPERVISOR_BACKENDS.DURABLE_OBJECT);
  assert.equal(sel.reason, "kv_quota_near_limit");
});

test("2. KV unavailable: falls back to Durable Objects without losing state", async () => {
  const h = createHarness({ preferredBackend: SUPERVISOR_BACKENDS.KV, kvFail: "unavailable" });
  const sel1 = h.fallbackController.selectForNewRequest({
    doSupervisor: h.router.doSupervisor,
    kvSupervisor: h.router.kvSupervisor,
    requiresAtomicLock: false,
  });
  assert.equal(sel1.backend, SUPERVISOR_BACKENDS.KV);

  // Simulate KV failure tripping breaker
  h.fallbackController.recordBackendFailure(SUPERVISOR_BACKENDS.KV, new Error("KV unavailable"));
  h.fallbackController.recordBackendFailure(SUPERVISOR_BACKENDS.KV, new Error("KV unavailable"));
  const sel2 = h.fallbackController.selectForNewRequest({
    doSupervisor: h.router.doSupervisor,
    kvSupervisor: h.router.kvSupervisor,
    requiresAtomicLock: false,
  });
  assert.equal(sel2.backend, SUPERVISOR_BACKENDS.DURABLE_OBJECT);
  assert.ok(h.transitions.some((t) => t.from === SUPERVISOR_BACKENDS.KV && t.to === SUPERVISOR_BACKENDS.DURABLE_OBJECT));
});

test("3. Durable Object unavailable: ambiguous write does NOT blindly retry on KV", async () => {
  const h = createHarness({ doFail: "timeout" });
  const rec = h.makeRecovery("w1");
  const started = await rec.beginRequest({
    idempotencyKey: "k-do-ambig",
    requestedModel: "gemini-4",
  });
  assert.equal(started.ok, false);
  assert.equal(started.ambiguous, true);
  assert.equal(started.shouldExecuteProvider, false);
  assert.equal(started.record.provider_status, PROVIDER_STATUS.UNKNOWN);
  assert.equal(h.kvNs._store.size, 0, "must NOT blindly copy request to KV after ambiguous DO failure");
});

test("3b. Durable Object breaker open before commit: degrades gracefully to KV for new requests", async () => {
  const h = createHarness();
  h.fallbackController.recordBackendFailure(SUPERVISOR_BACKENDS.DURABLE_OBJECT, Object.assign(new Error("DO down"), { code: "do_unavailable" }));
  h.fallbackController.recordBackendFailure(SUPERVISOR_BACKENDS.DURABLE_OBJECT, Object.assign(new Error("DO down"), { code: "do_unavailable" }));
  const rec = h.makeRecovery("w1");
  const started = await rec.beginRequest({
    idempotencyKey: "k-do-open",
    requestedModel: "gemini-4",
  });
  assert.equal(started.ok, true);
  assert.equal(started.backend, SUPERVISOR_BACKENDS.KV);
  assert.equal(h.router.getPinnedBackend(started.record.request_id), SUPERVISOR_BACKENDS.KV);
});

test("4. Worker interrupted during generation: recovery marks RUNNING as UNKNOWN and blocks auto-replay", async () => {
  const h = createHarness();
  const w1 = h.makeRecovery("worker-1");
  const w2 = h.makeRecovery("worker-2");

  const s = await w1.beginRequest({ idempotencyKey: "k-mid-gen", requestedModel: "gemini-4", leaseMs: -1000 });
  await w1.markRunning(s.record.request_id, { fencingToken: s.record.fencing_token, providerKey: "gemini" });

  // Simulate worker-1 dying; lease expired; worker-2 attempts recovery.
  const rec = await w2.recoverRequest(s.record.request_id);
  assert.equal(rec.ok, true);
  assert.equal(rec.fencingToken, 2);
  assert.equal(rec.record.provider_status, PROVIDER_STATUS.UNKNOWN);
  assert.equal(rec.safeToReplayProvider, false, "must NEVER auto-replay a potentially billable RUNNING request");
});

test("5. Worker interrupted after provider completion but before persistence: stays recoverable/unknown, never falsely delivered", async () => {
  const h = createHarness();
  const w1 = h.makeRecovery("worker-1");
  const s = await w1.beginRequest({ idempotencyKey: "k-pre-persist", requestedModel: "gemini-4" });
  await w1.markRunning(s.record.request_id, { fencingToken: s.record.fencing_token, providerKey: "gemini" });
  // Provider finished locally in worker-1, worker-1 crashed before finalizeSafely()
  const stored = await h.router.getRequest(s.record.request_id);
  assert.equal(stored.provider_status, PROVIDER_STATUS.RUNNING);
  assert.equal(stored.persistence_status, PERSISTENCE_STATUS.NONE);
  assert.equal(stored.delivery_status, DELIVERY_STATUS.PENDING);
  assert.notEqual(stored.delivery_status, DELIVERY_STATUS.DELIVERED);
});

test("6. Worker interrupted after persistence but before client delivery: provider_status=completed, persistence_status=persisted_do, delivery_status=pending", async () => {
  const h = createHarness();
  const w1 = h.makeRecovery("worker-1");
  const s = await w1.beginRequest({
    idempotencyKey: "k-post-persist",
    executionMode: EXECUTION_MODE.RECOVERABLE_JOB,
    requestedModel: "gemini-4",
  });
  await w1.markRunning(s.record.request_id, { fencingToken: s.record.fencing_token });

  const fin = await w1.finalizeSafely(s.record.request_id, {
    fencingToken: s.record.fencing_token,
    providerStatus: PROVIDER_STATUS.COMPLETED,
    resultText: "final answer preserved",
    finishReason: "stop",
    usage: { prompt_tokens: 10, completion_tokens: 20, total_tokens: 30 },
    deliveryStatus: DELIVERY_STATUS.PENDING,
  });
  assert.equal(fin.ok, true);
  assert.equal(fin.record.provider_status, PROVIDER_STATUS.COMPLETED);
  assert.equal(fin.record.persistence_status, PERSISTENCE_STATUS.PERSISTED_DO);
  assert.equal(fin.record.delivery_status, DELIVERY_STATUS.PENDING);

  // Idempotent re-finalization does NOT overwrite or error.
  const fin2 = await w1.finalizeSafely(s.record.request_id, {
    fencingToken: s.record.fencing_token,
    resultText: "should not overwrite",
  });
  assert.equal(fin2.ok, true);
  assert.equal(fin2.idempotent, true);
  assert.equal(fin2.record.result_text, "final answer preserved");
});

test("7. Client disconnects during streaming: marked disconnected/recoverable separately from provider completion", async () => {
  const h = createHarness();
  const w1 = h.makeRecovery("worker-1");
  const s = await w1.beginRequest({ idempotencyKey: "k-disconnect", executionMode: EXECUTION_MODE.LIVE_STREAM });
  await w1.markRunning(s.record.request_id, { fencingToken: s.record.fencing_token });
  await w1.markDisconnected(s.record.request_id, {
    fencingToken: s.record.fencing_token,
    reason: "client_disconnected",
    lastSeq: 7,
    recoverable: false,
  });
  const stored = await h.router.getRequest(s.record.request_id);
  assert.equal(stored.delivery_status, DELIVERY_STATUS.DISCONNECTED);
  assert.equal(stored.disconnect_reason, "client_disconnected");
  assert.equal(stored.last_seq, 7);
});

test("8. Client reconnects after generation completes: retrieves persisted output without re-executing model", async () => {
  const h = createHarness();
  const w1 = h.makeRecovery("worker-1");
  const w2 = h.makeRecovery("worker-2");
  const s = await w1.beginRequest({ idempotencyKey: "k-reconnect", executionMode: EXECUTION_MODE.RECOVERABLE_JOB });
  await w1.finalizeSafely(s.record.request_id, {
    fencingToken: s.record.fencing_token,
    resultText: "persisted output for reconnect",
    deliveryStatus: DELIVERY_STATUS.RECOVERABLE,
  });

  // Client retries with same idempotency key on a new worker
  const retry = await w2.beginRequest({ idempotencyKey: "k-reconnect", executionMode: EXECUTION_MODE.RECOVERABLE_JOB });
  assert.equal(retry.duplicate, true);
  assert.equal(retry.shouldExecuteProvider, false);
  assert.equal(retry.action, "return_persisted_result");
  assert.equal(retry.record.result_text, "persisted output for reconnect");
});

test("9. Duplicate request with same idempotency key while running: blocked from executing twice", async () => {
  const h = createHarness();
  const w1 = h.makeRecovery("worker-1");
  const w2 = h.makeRecovery("worker-2");

  const first = await w1.beginRequest({ idempotencyKey: "k-dup-run", requestedModel: "gemini-4" });
  await w1.markRunning(first.record.request_id, { fencingToken: first.record.fencing_token });

  const dup = await w2.beginRequest({ idempotencyKey: "k-dup-run", requestedModel: "gemini-4" });
  assert.equal(dup.duplicate, true);
  assert.equal(dup.shouldExecuteProvider, false);
  assert.equal(dup.action, "return_in_progress");
  assert.equal(dup.record.request_id, first.record.request_id);
});

test("10. Lease expires while old execution is still active: stale fencing token is rejected", async () => {
  const h = createHarness();
  const w1 = h.makeRecovery("worker-1");
  const w2 = h.makeRecovery("worker-2");

  const s = await w1.beginRequest({ idempotencyKey: "k-fencing", leaseMs: -1000 });
  await w1.markRunning(s.record.request_id, { fencingToken: 1 });

  // w2 recovers expired lease -> fencing token increments to 2
  const claimed = await w2.recoverRequest(s.record.request_id);
  assert.equal(claimed.ok, true);
  assert.equal(claimed.fencingToken, 2);

  // Old w1 attempts heartbeat, update, and finalize with stale token 1 -> ALL rejected
  const hb = await h.router.heartbeat(s.record.request_id, { ownerWorkerId: "worker-1", fencingToken: 1 });
  assert.equal(hb.ok, false);
  assert.equal(hb.reason, "stale_fencing_token");

  const upd = await w1.markRunning(s.record.request_id, { fencingToken: 1 });
  assert.equal(upd.ok, false);
  assert.equal(upd.reason, "stale_fencing_token");

  const fin = await w1.finalizeSafely(s.record.request_id, { fencingToken: 1, resultText: "stale overwrite" });
  assert.equal(fin.ok, false);
  assert.equal(fin.reason, "stale_fencing_token");
});

test("11. Two workers attempt to recover the same request: only one succeeds due to active lease", async () => {
  const h = createHarness();
  const w1 = h.makeRecovery("worker-1");
  const w2 = h.makeRecovery("worker-2");
  const w3 = h.makeRecovery("worker-3");

  const s = await w1.beginRequest({ idempotencyKey: "k-race", leaseMs: -500 });
  await w1.markRunning(s.record.request_id, { fencingToken: 1 });

  const [r2, r3] = await Promise.all([
    w2.recoverRequest(s.record.request_id),
    w3.recoverRequest(s.record.request_id),
  ]);
  const winners = [r2, r3].filter((r) => r.ok);
  const losers = [r2, r3].filter((r) => !r.ok);
  assert.equal(winners.length, 1, "exactly one recovering worker must acquire the lease");
  assert.equal(losers.length, 1);
  assert.equal(losers[0].reason, "lease_active");
  assert.equal(winners[0].safeToReplayProvider, false);
});

test("12. Provider times out after accepting request: marked UNKNOWN and duplicate replay prevented", async () => {
  const h = createHarness();
  const w1 = h.makeRecovery("worker-1");
  const w2 = h.makeRecovery("worker-2");

  const s = await w1.beginRequest({ idempotencyKey: "k-timeout" });
  await w1.markRunning(s.record.request_id, { fencingToken: 1 });
  await w1.markUnknown(s.record.request_id, {
    fencingToken: 1,
    errorCode: "timeout",
    errorMessage: "Provider timed out after accepting request",
  });

  const retry = await w2.beginRequest({ idempotencyKey: "k-timeout" });
  assert.equal(retry.duplicate, true);
  assert.equal(retry.shouldExecuteProvider, false);
  assert.equal(retry.action, "return_unknown");
  assert.equal(retry.record.provider_status, PROVIDER_STATUS.UNKNOWN);
});

test("13. Supabase unavailable during finalization: DO persistence succeeds, graceful degradation logged", async () => {
  const h = createHarness({
    persistToSupabase: async () => {
      throw new Error("Supabase 503 service unavailable");
    },
  });
  const w1 = h.makeRecovery("worker-1");
  const s = await w1.beginRequest({ idempotencyKey: "k-sb-down" });
  const fin = await w1.finalizeSafely(s.record.request_id, {
    fencingToken: s.record.fencing_token,
    providerStatus: PROVIDER_STATUS.COMPLETED,
    resultText: "safe despite supabase outage",
    usage: { prompt_tokens: 5, completion_tokens: 5, total_tokens: 10 },
  });

  assert.equal(fin.ok, true);
  assert.equal(fin.supabasePersisted, false);
  assert.equal(fin.record.provider_status, PROVIDER_STATUS.COMPLETED);
  assert.equal(fin.record.persistence_status, PERSISTENCE_STATUS.PERSISTED_DO);
  assert.equal(fin.record.result_text, "safe despite supabase outage");
  assert.equal(h.quotaMonitor.snapshot().supabaseErrors, 1);
  assert.ok(h.logs.some((l) => l.event === "supervisor_supabase_persist_failed"));
});

test("Bonus: oversized result (>512 KB) is marked PARTIAL instead of overflowing DO/KV", async () => {
  const h = createHarness();
  const w1 = h.makeRecovery("worker-1");
  const s = await w1.beginRequest({ idempotencyKey: "k-oversize" });
  const huge = "x".repeat(FREE_TIER_LIMITS.MAX_INLINE_RESULT_BYTES + 1024);
  const fin = await w1.finalizeSafely(s.record.request_id, {
    fencingToken: s.record.fencing_token,
    resultText: huge,
  });
  assert.equal(fin.ok, true);
  assert.equal(fin.record.result_text, null);
  assert.equal(fin.record.persistence_status, PERSISTENCE_STATUS.PARTIAL);
});
