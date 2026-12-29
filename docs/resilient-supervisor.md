# AgentMesh Resilient Supervisor Fallback

This document describes the resilient supervisor architecture added to `cloudflare/workers/gateway`.

## Architecture Overview

Normal streaming stays directly on the fast path with **zero per-token writes** to Durable Objects, KV, or Supabase:

```text
Provider  -->  Cloudflare Worker (gateway)  -->  Client
                     |
                     +-- Coordination only (start / lease / finalize):
                         1. RequestSupervisorDO (SQLite-backed Durable Object) [primary]
                         2. KVSupervisor (Workers KV `SIGVAULT`)              [fallback / read-heavy]
                         3. Local in-isolate degraded mode                    [non-durable last resort]
                     |
                     +-- Long-term history / analytics (best-effort, off critical path):
                         Supabase (`public.ai_supervisor_requests`, `public.ai_supervisor_events`)
```

### Components (`cloudflare/workers/gateway/src/supervisor.js`)

| Component | Responsibility |
| --- | --- |
| `CircuitBreaker` | Per-backend (`durable_object`, `kv`) closed / open / half-open health tracking with cooldown probes. |
| `QuotaMonitor` | Daily free-tier budget tracking and soft-limit warnings (`KV_WRITE_SOFT_LIMIT = 800`, `DO_ROW_WRITE_SOFT_LIMIT = 85000`). |
| `DurableObjectSupervisor` | Strongly consistent request coordination, atomic idempotency claims, expiring leases, fencing tokens, and idempotent finalization backed by SQLite Durable Objects. |
| `KVSupervisor` | Read-heavy metadata, pins, caching, and best-effort non-atomic fallback when Durable Objects are unavailable before commit. |
| `FallbackController` | Explicit, observable backend selection (`supervisor_backend_transition` log events). Routes new requests away from unhealthy or near-quota backends. |
| `SupervisorRouter` | Unified facade with strict request pinning. **Never blindly retries a state-changing operation against another backend after an ambiguous failure.** |
| `RequestRecoveryManager` | Request IDs, idempotency checks, execution ownership, heartbeats, fencing enforcement, `UNKNOWN` outcome handling, and the 5-step idempotent finalization protocol. |
| `RequestSupervisorDO` | Exported SQLite-backed Durable Object class bound as `SUPERVISOR_DO`. |

## Separate Lifecycle Statuses

The gateway never conflates provider execution, persistence, and client delivery:

- `provider_status`: `pending` | `running` | `completed` | `failed` | `cancelled` | `timeout` | `unknown`
- `persistence_status`: `none` | `pending` | `persisted_do` | `persisted_kv` | `persisted_supabase` | `partial` | `failed`
- `delivery_status`: `pending` | `streaming` | `delivered` | `disconnected` | `failed` | `recoverable`

## Safe 5-Step Finalization Protocol

1. Record the provider's final completion state (`completed`, `cancelled`, `failed`, `timeout`, or `unknown`).
2. Record final usage (`prompt_tokens`, `completion_tokens`, `total_tokens`), `finish_reason`, `ttft_ms`, `total_ms`, and `last_seq`.
3. Persist the final output (capped at 512 KB inline; oversized results are marked `partial`) or `result_ref` to the pinned supervisor backend.
4. Mark the request completed separately from `delivery_status`. Repeated calls are idempotent and return `{ idempotent: true }` without overwriting or re-executing.
5. Mirror best-effort to Supabase (`ai_supervisor_requests`). A Supabase outage increments `supabaseErrors` and logs `supervisor_supabase_persist_failed` **without** reverting a persisted DO/KV result.

## Execution Modes & Client Disconnections

Select the mode with the `X-Execution-Mode` header:

- `live_stream` (default): Direct provider-to-client SSE. Passes `request.signal` into `fetchUpstream` so client disconnection cancels the upstream request when supported. Does not silently restart billable executions.
- `recoverable_job`: Decouples the upstream `AbortSignal` from client disconnects so completion can be persisted to the supervisor backend for later retrieval via `GET /v1/requests/:id`.

## New Gateway Endpoints

- `GET /v1/gateway/supervisor` — Circuit breaker states, free-tier quota telemetry, recent backend transitions, and active bindings.
- `GET /v1/requests/:id` — Retrieve request state, separate lifecycle statuses, usage, latency, and persisted result (reads pinned DO/KV first, falls back to Supabase).
- `POST /v1/requests/:id/recover` — Acquire an expired recovery lease with an incremented fencing token. Marks `running` requests as `unknown` and returns `safe_to_replay_provider: false`.

## Headers

- Request: `Idempotency-Key` (or `X-Idempotency-Key`), `X-Request-Id`, `X-Execution-Mode` (`live_stream` | `recoverable_job`)
- Response: `X-Request-Id`, `X-Supervisor-Backend`, `X-Execution-Mode`, `X-Idempotent-Replay`, `X-Provider-Status`, `X-Persistence-Status`, `X-Delivery-Status`

## Free-Tier Limits (Do Not Treat as Unlimited)

- **Cloudflare Workers Free**: 100,000 requests/day, 10 ms CPU time per invocation, 50 subrequests/invocation.
- **Cloudflare Workers KV Free**: 100,000 reads/day, 1,000 writes/day, 1,000 deletes/day, 1,000 list requests/day, 1 GB storage.
- **Cloudflare Durable Objects Free (SQLite)**: 100,000 requests/day, 13,000 GB-s/day, 5M row reads/day, 100,000 row writes/day, 5 GB storage.
- **Supabase Free**: Used strictly outside the per-token critical path for long-term records, usage history, and analytics.

## Remaining Limitations

- **Standard provider SSE cannot be resumed mid-token**: Once an upstream provider SSE stream drops mid-generation without a completion event, ordinary OpenAI/Anthropic/Gemini APIs do not support resuming from byte offset.
- **Cloudflare Worker HTTP lifetime**: Even in `recoverable_job` mode, an ordinary HTTP Worker isolate is not a durable background job runner like Workflows/Queues; if Cloudflare evicts the isolate mid-stream, the request is recovered as `unknown` instead of silently re-billed.
- **Non-OpenAI chat handlers**: Full supervisor request wrapping is wired into `handleOpenAIChat` first (where OpenCode/Codex traffic flows). `handleAnthropicMessages`, `handleResponses`, and `handleGeminiNative` still preserve existing behavior and can opt into the same `createSupervisorForEnv` helper incrementally.
- **Isolate-local circuit breaker & quota counters**: `CircuitBreaker` and `QuotaMonitor` track state per isolate; they are lightweight fast-path guards rather than globally synchronized counters.
- **Deployment & database state**: Deployed live (`06df7f87-9f1d-40d2-ad9c-fc4ffae02621`) with SQLite Durable Object migration `v1`, and `supabase/migrations/20261229000000_resilient_supervisor.sql` is applied to Supabase (`reogjjrpbqpxiggohtgs`).
