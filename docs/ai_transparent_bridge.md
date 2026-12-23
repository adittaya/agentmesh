# AgentMesh Transparent Universal API Forwarding Bridge

AgentMesh is a **universal API forwarding bridge**, not an AI inference
abstraction layer. The original provider API is the source of truth. The bridge
carries supported HTTP requests to their actual destination without imposing
its own model, capability, parameter, or response-format restrictions.

## Independent systems

1. Provider management (`AIProviderConfig`, `AICustomProvider`, `app/ai/registry.py`)
2. API credential management (`AIProviderCredential`, encrypted secrets)
3. Base URL and endpoint management (`catalog.effective_urls`, provider config base URL overrides)
4. Model discovery and capability intelligence (`app/ai/scanner.py`, `app/ai/capabilities.py`, `app/ai/provider_docs.py`) — **informational only**
5. Model profiles (`AIModelProfile`, `app/ai/serving.py`) — optional convenience, never a gate
6. Universal routing (`app/ai/routing.py`)
7. Transparent API forwarding (`app/ai/bridge.py`, `app/routers/ai_bridge.py`)
8. MCP integration (`app/ai/mcp.py`)

## Endpoint

```
{platform_base}/v1/bridge/{provider_key}/{provider-relative-path}?{original-query}
```

Authenticate with a platform-issued API key (`Authorization: Bearer ...` or
`x-api-key`, scope `ai_gateway`). The bridge replaces the platform credential
with the target provider's own credential convention.

Examples:

```bash
curl -X POST "$BASE/v1/bridge/openai/chat/completions" \
  -H "Authorization: Bearer $PLATFORM_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"gpt-5","messages":[{"role":"user","content":"hi"}]}'

curl -X POST "$BASE/v1/bridge/gemini/models/gemini-helium:generateContent?alt=sse" \
  -H "Authorization: Bearer $PLATFORM_KEY" \
  -H "Content-Type: application/json" \
  -d '{"contents":[{"parts":[{"text":"hi"}]}],"generationConfig":{"thinkingConfig":{"thinkingLevel":"HIGH"}}}'

curl -X GET "$BASE/v1/bridge/openrouter/models?category=reasoning"
```

`{provider_key}` is any configured built-in provider (`openai`, `gemini`,
`openrouter`, `anthropic`, `groq`, `deepseek`, `xai`, `mistral`, `together`,
`fireworks`) or any custom provider id. Everything after it is appended to that
provider's configured base URL byte-for-byte (raw path, including colon action
segments and percent-encoding, plus the raw query string).

## What is preserved

- HTTP method: `GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `HEAD`, `OPTIONS`,
  `TRACE` and other supported methods.
- Request path, query parameter order and encoding, JSON fields (including
  unknown/future fields), multipart and binary payloads.
- Provider-specific and unknown request headers.
- Streaming responses (SSE and provider-specific protocols) via raw byte
  streaming (`aiter_raw`), never buffering the full response.
- Provider response status codes, `Content-Length`, `Content-Encoding`,
  `Content-Type`, `Cache-Control`, custom headers and exact error bodies.

## What is modified

Only what authentication, routing, security and HTTP forwarding require:

- Platform API key headers and platform/forwarding headers (`x-agentmesh-*`,
  `x-forwarded-*`, cookies, hop-by-hop headers) are stripped.
- The selected provider's credential is attached using its own auth header and
  scheme (`Authorization: Bearer ...`, `x-goog-api-key: ...`, custom headers).
- Inline key query parameters on Gemini-style key auth are removed so only the
  managed credential reaches the provider.
- Hop-by-hop response headers are removed; all other response headers pass through.

## Credentials, quotas and retries

- Multiple encrypted API keys per provider; `select_credential` handles
  least-recently-used rotation, priority and health-based selection.
- Optional `X-AgentMesh-Credential: <id>` pins one account (only if it belongs
  to the requested provider); `X-AgentMesh-Routing: round_robin | priority | health_based`
  selects rotation.
- Per-(API key + model) RPM/RPD quotas are reserved **only** when the request
  path/body identifies a catalog model. Unknown models have no quota row and
  are forwarded freely.
- A provider's 401/403/429 rejects before processing and may rotate to another
  account of the **same** provider. Transient 5xx or transport errors rotate
  only for idempotent methods (`GET`, `HEAD`, `OPTIONS`, `PUT`, `DELETE`,
  `TRACE`). Non-idempotent requests are never replayed.
- No retry is ever attempted after a response starts streaming.
- When all retries are exhausted, the last original provider HTTP error is
  returned verbatim; bridge-generated errors are used only when no provider
  response was received.

## Cross-provider fallback

Strict provider isolation is the default. Cross-provider fallback occurs only
when the administrator explicitly lists compatible fallback provider keys in
the provider's **Cross-provider fallback** setting (stored in
`AIProviderConfig.config_json.fallback_providers`). Each fallback uses its own
base URL and its own credentials; a provider's key is never sent to another
provider. Only compatible protocol families are considered (same adapter, or
OpenAI-compatible endpoints).

## Scanner independence

Discovery runs, model catalog rows, capability states, reasoning efforts and
model profiles are administrative and informational. A failed scan, an unknown
model, a new endpoint, or an unrecognised parameter or capability never blocks
a forwarding request.
