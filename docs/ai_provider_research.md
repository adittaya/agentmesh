# AI Provider Model-Discovery & Capability Research

**Purpose:** Implementation-ready research for upgrading AgentMesh's custom-provider experience: auto-managed provider configuration (protocol adapter, auth header/scheme, model-list path, operations, streaming) and per-model re-scan that surfaces provider-supplied variants and context windows, falling back to "flexible"/unknown when a provider does not expose them.

**Date of research:** 2026-12-22.
**Method:** Live fetch of `https://openrouter.ai/api/v1/models` (public, no auth — quoted verbatim below) plus official API references / OpenAPI specs for every other provider. Every field name quoted here was read from a primary source; items that could not be verified from a primary source are explicitly labeled **[unverified]**.

**Confidence legend**
- ✅ **Live-verified** — fetched from the provider's API during this research.
- 📄 **Docs-verified** — quoted from the provider's official API reference / OpenAPI spec.
- ⚠️ **Third-party / inferred** — from a non-primary source or an inference; treat with caution.

---

## 1. Executive summary (key findings)

1. **OpenRouter is by far the richest metadata source** and is the only list endpoint that is fully public (no auth). One call returns context length, per-upstream max output tokens, input/output modality tokens, a `supported_parameters` allow-list, a `reasoning` object (effort tiers, mandatory/default flags), per-API endpoint paths, string-priced USD-per-token pricing with tiered overrides, and catalog variants (`:free`, `:batch`) as separate entries. **Caveat:** the default listing only includes models that output text; embeddings/rerank/pure-image models require `?output_modalities=all` (verified live: 488 default vs 48 embeddings + 14 rerank models on separate filtered queries).
2. **OpenAI's `/v1/models` exposes no capability metadata at all** — only `id`, `created`, `object`, `owned_by`, and a new `shutdown_date`. Context windows, modalities, pricing, and reasoning support are *not* machine-readable from the API; they live on the human docs pages. For OpenAI, AgentMesh must default to "flexible/unknown" and use admin overrides.
3. **Anthropic's `/v1/models` now returns a structured `capabilities` object** whose keys are *always present* (`image_input`, `pdf_input`, `effort.{low,medium,high,xhigh,max}`, `thinking.types.{adaptive,between_tools,disabled,enabled}`, `server_tools.*`, `structured_outputs`, `batch`, `citations`, `async_tools`, `context_management.*`). An explicit `{"supported": false}` is a true *unsupported* signal — the perfect input for the four-state engine. `max_input_tokens`/`max_tokens` may be `0`/`null`, which means *unknown*, not zero.
4. **Gemini's list is lean but operational**: `inputTokenLimit`, `outputTokenLimit`, `supportedGenerationMethods` (PascalCase verbs), `temperature`/`topP`/`topK` defaults, `maxTemperature`, and a boolean `thinking`. Thinking *levels* (minimal…xhigh) are documented per model but **not** in the models API; call-time control is `generationConfig.thinkingConfig.thinkingBudget` (Gemini 2.5; deprecated on 3; HTTP 400 on Gemini 4) or `generationConfig.thinkingConfig.thinkingLevel` (Gemini 3+).
5. **Mistral ships an explicit boolean capability map** (`completion_chat`, `completion_fim`, `function_calling`, `vision`, `classification`, `moderation`, `ocr`, `reasoning`, `embedding`, `audio`, `audio_speech`, `audio_transcription`, `audio_transcription_realtime`, `fine_tuning`, `unified_resources`) plus rich `audio_speech_capabilities` / `audio_transcription_capabilities` sub-objects. No pricing, no max-output field.
6. **DeepSeek's `/models` is now metadata-rich**: `name`, `context_window`, `max_output_tokens`, `input_modalities` (`text`|`image`), `output_modalities` (`text`), `effort.supported_levels`/`default_level` (values for the `reasoning_effort` parameter), and `api_capabilities` declared per API protocol.
7. **xAI partitions models by type across endpoints** — `/v1/models` (all, minimal), `/v1/language-models` (adds `input_modalities`/`output_modalities`/`fingerprint`), `/v1/image-generation-models` (adds `max_prompt_length`, `image_price`, quality/resolution pricing tiers), `/v1/video-generation-models` (output modality `video`). Endpoint membership is itself the model-kind signal. Prices are integers in **USD cents per 100M tokens** (not per-token floats!). Note: AgentMesh's `XaiAdapter` tries a `result` envelope first; official docs/OpenAPI show `data` — keep both, docs say `data`.
8. **Together's `/v1/models` returns a top-level JSON array** (per its API reference preview and OpenAPI mirror), *not* `{data:[...]}`. AgentMesh's envelope lookup only inspects dict keys — it would find zero models. Must handle a bare array. A richer catalog exists at `GET /v2/supported-models` with enum `capabilities` (`CAPABILITY_CHAT`/`EMBEDDING`/`RERANKING`/`IMAGE_GENERATION`/`VIDEO_GENERATION`), `features` (`FEATURE_TOOL_CALLING`/`STRUCTURED_OUTPUT`/`REASONING`), modalities, and `displayType`.
9. **Fireworks has two catalogs**: the OpenAI-compatible inference API (`https://api.fireworks.ai/inference/v1`, minimal OpenAI-shaped list — not officially documented, third-party reports of intermittent 500s ⚠️) and the **control-plane catalog** `GET /v1/accounts/{account_id}/models` (official, rich: `kind` enum incl. `EMBEDDING_MODEL`/`FLUMINA_BASE_MODEL`, `contextLength`, `supportsImageInput`, `supportsTools`, `defaultSamplingParams`, `serverlessModes` with `usageIdentifier`/`serviceTier`/`useCases`/`aliases`, `state`, `deprecationDate`). The control plane is the right discovery source.
10. **Groq's list carries `context_window` and `active`** but no modality/type/capability fields; `GET /models/{model}` adds `max_completion_tokens`. Model kind (e.g. Whisper = STT) is only known from Groq's human docs — a gap requiring admin override or docs-sourced evidence.
11. **Reasoning parameter names at call time differ per provider**: OpenAI `reasoning_effort` (chat) / `reasoning.effort` (responses); Anthropic `output_config.effort` + `thinking.type` (`adaptive` on 4.7+; `enabled`+`budget_tokens` legacy); Gemini `thinkingConfig.thinkingLevel`/`thinkingBudget`; xAI `reasoning.effort`/`reasoning_effort`; DeepSeek `reasoning_effort`; Groq `reasoning_effort` (+`include_reasoning`, `reasoning_format`); Fireworks `reasoning_effort` (response carries `reasoning_content`).
12. **Pagination differs**: Gemini `pageToken`/`nextPageToken`; Anthropic `after_id`/`before_id`/`limit`/`has_more`; OpenAI `after`/`limit`/`order` + `first_id`/`last_id`/`has_more` (note: param is `after`, **not** `after_id` — the generic paginator should learn both keys); Fireworks `pageToken`/`nextPageToken`; Together v2 `after`/`next_cursor`; OpenRouter server-side filters; Groq/DeepSeek/Mistral/xAI/Together-v1 none.

---

## 2. Per-provider research

### 2.1 OpenRouter ✅ (live) + 📄 (docs)

**Model list endpoint**
- `GET https://openrouter.ai/api/v1/models` — **public, no auth** (verified: HTTP 200 without a key, 488 models returned). `GET /api/v1/models/user` requires a Bearer key and filters to models your key can access.
- Auth (optional): `Authorization: Bearer <key>`.
- Envelope: `{ "data": [Model], "total_count": <int>, "links": {...} }`.
- Pagination/filters (docs 📄): server-side query params, not cursor pagination:
  - `output_modalities` — default `text`; options `text,image,video,speech,transcription,audio,embeddings,rerank,decisions,all`. **The default listing excludes non-text-output models.** Verified live: `?output_modalities=embeddings` → 48 models; `?output_modalities=rerank` → 14 models; `GET /api/v1/models/count` → `{"data":{"count":482}}`.
  - `input_modalities` (`text,image,audio,file`), `endpoints` (comma-separated API paths), `supported_parameters`, `sort` (`pricing-low-to-high`, `latency-low-to-high`, `throughput-high-to-low`, `context-high-to-low`, `newest`, `most-popular`), `min_price`, `max_price` (USD/M tokens), `context` (min tokens), `limit`.
- Per-model detail (second call, optional auth):
  - `GET /api/v1/model/{author}/{slug}` — single record; resolves aliases and variant suffixes server-side.
  - `GET /api/v1/models/{author}/{slug}/endpoints` — per-upstream-provider endpoints (verified live, see JSON below).

**Per-model metadata fields (verified live, exact names)**

Top-level keys observed across the feed: `id`, `canonical_slug`, `hugging_face_id`, `is_open_weight`, `name`, `created`, `description`, `context_length`, `architecture`, `pricing`, `top_provider`, `per_request_limits`, `supported_parameters`, `default_parameters`, `supported_voices`, `knowledge_cutoff`, `expiration_date`, `links`, `endpoints`, `reasoning`, `benchmarks`, `alias_target`.

- `architecture`: `{ "modality": "text+image->text", "input_modalities": ["image","text"], "output_modalities": ["image","text"], "tokenizer": "Gemini", "instruct_type": null }`.
  - Observed modality tokens: `text`, `image`, `file`, `audio`, `video`, plus `embeddings` and `rerank` on dedicated models (e.g. `{"modality":"text->embeddings","output_modalities":["embeddings"]}`).
- `context_length` (int) — model context window. `top_provider.max_completion_tokens` (int) — max output of the top endpoint. `top_provider.is_moderated` (bool).
- `endpoints` — observed values: `/api/v1/chat/completions`, `/api/v1/completions`, `/api/v1/messages`, `/api/v1/responses`, `/api/v1/batches`, `/api/v1/images`, `/api/v1/videos`, `/api/v1/embeddings`, `/api/v1/rerank`, `/api/alpha/extractions`.
- `supported_parameters` — observed union: `frequency_penalty, include_reasoning, logit_bias, logprobs, max_completion_tokens, max_tokens, min_p, parallel_tool_calls, prediction, presence_penalty, reasoning, reasoning_effort, repetition_penalty, response_format, seed, stop, strict_tool_schemas, structured_outputs, temperature, tool_choice, tools, top_a, top_k, top_logprobs, top_p, verbosity, web_search_options`. Names only — **no per-parameter schema/allowed-values**.
- `default_parameters` — e.g. `{"temperature": null, "top_p": null, "top_k": null, "frequency_penalty": null, "presence_penalty": null, "repetition_penalty": null}` or `{"temperature": 1, "top_p": 0.95, "top_k": 64}`.
- `reasoning` — `{ "mandatory": true|false, "supported_efforts": ["xhigh","high","medium","low","minimal"], "default_effort": "medium", "default_enabled": true, "persistent": ..., "supports_max_tokens": ... }`. Observed effort values: `minimal, low, medium, high, xhigh, max, none`.
- `pricing` — **strings, USD per token** (e.g. `"prompt": "0.00004"` = $40/M input tokens). Observed keys: `prompt`, `completion`, `request`, `image`, `image_output`, `image_token`, `audio`, `input_audio_cache`, `input_cache_read`, `input_cache_write`, `web_search`, `internal_reasoning`, and `overrides: [{ "min_prompt_tokens": 272000, "prompt": "0.00008", ... }]`. Sentinels (docs 📄): `"-1"` = dynamic router (no fixed price), `"0"` = free.
- `benchmarks` — e.g. `{"design_arena": [], "artificial_analysis": {"intelligence_index": 37, ...}}`.
- `supported_voices` — observed `null` in sample; field exists for voice-capable models.

**Real JSON (trimmed, verbatim from live fetch)**

```json
{
  "id": "openai/gpt-6.2-cyber",
  "canonical_slug": "openai/gpt-6.2-cyber-20261221",
  "name": "OpenAI: GPT-6.2 Cyber",
  "created": 1797888342,
  "context_length": 1050000,
  "architecture": {
    "modality": "text->text",
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "tokenizer": "GPT",
    "instruct_type": null
  },
  "pricing": {
    "prompt": "0.00004",
    "completion": "0.0002",
    "input_cache_read": "0.000002",
    "input_cache_write": "0.00005",
    "overrides": [
      {"min_prompt_tokens": 272000, "prompt": "0.00008", "completion": "0.0003"}
    ]
  },
  "top_provider": {
    "context_length": 1050000,
    "max_completion_tokens": 128000,
    "is_moderated": true
  },
  "supported_parameters": [
    "include_reasoning", "max_tokens", "reasoning",
    "response_format", "seed", "structured_outputs"
  ],
  "endpoints": [
    "/api/v1/chat/completions", "/api/v1/completions",
    "/api/v1/messages", "/api/v1/responses"
  ],
  "reasoning": {"mandatory": false}
}
```

Reasoning-mandatory variant (same fetch):

```json
{
  "id": "subquadratic/subq-savant-1.5",
  "context_length": 4194304,
  "architecture": {
    "modality": "text+image+file->text",
    "input_modalities": ["text", "image", "file"],
    "output_modalities": ["text"]
  },
  "supported_parameters": ["frequency_penalty","include_reasoning","max_tokens",
    "parallel_tool_calls","presence_penalty","reasoning","reasoning_effort",
    "response_format","seed","stop","structured_outputs","tool_choice","tools","top_p"],
  "reasoning": {
    "mandatory": true,
    "supported_efforts": ["max","xhigh","high","medium","low","minimal"],
    "default_effort": "high"
  }
}
```

Image-output + batch variant (same fetch):

```json
{
  "id": "google/gemini-nano-banana-3",
  "architecture": {
    "modality": "text+image->text+image",
    "input_modalities": ["image", "text"],
    "output_modalities": ["image", "text"]
  },
  "endpoints": ["/api/v1/chat/completions", "/api/v1/completions",
    "/api/v1/messages", "/api/v1/responses", "/api/v1/images"],
  "pricing": {"prompt": "0.0000015", "completion": "0.0000075",
    "image_output": "0.00003", "web_search": "0.014"},
  "reasoning": {"mandatory": false, "default_enabled": true,
    "supported_efforts": ["high","minimal","none"], "default_effort": "minimal"}
}
```

```json
{
  "id": "google/gemini-nano-banana-2.1:batch",
  "endpoints": ["/api/v1/batches"],
  "pricing": {"prompt": "0.00000075", "completion": "0.00000375", ...}
}
```

Embedding / rerank entries (verified via `?output_modalities=embeddings|rerank`):

```json
{
  "id": "cohere/embed-multilingual-v3.0",
  "architecture": {"modality": "text->embeddings",
    "input_modalities": ["text"], "output_modalities": ["embeddings"]},
  "endpoints": ["/api/v1/embeddings"],
  "context_length": 512,
  "pricing": {"prompt": "0.0000001", "completion": "0"}
}
```

```json
{
  "id": "amazon/rerank-v1",
  "architecture": {"modality": "text->rerank",
    "input_modalities": ["text"], "output_modalities": ["rerank"]},
  "endpoints": ["/api/v1/rerank"],
  "pricing": {"prompt": "0", "completion": "0", "request": "0.001"}
}
```

**Per-model endpoints detail — `GET /api/v1/models/{author}/{slug}/endpoints` ✅ (live)**

Returns `{ "data": { ...model record..., "endpoints": [ <per-upstream-provider> ] } }`. Each endpoint object (verbatim field names):

```json
{
  "name": "Google AI Studio | google/gemini-helium-20261218",
  "model_id": "google/gemini-helium",
  "model_name": "Google: Gemini Helium",
  "context_length": 1048576,
  "pricing": {"prompt": "0.00000075", "completion": "0.00000375", "image": "0.00000075",
    "audio": "0.00000075", "input_audio_cache": "0.0000000375", "web_search": "0.014",
    "internal_reasoning": "0.00000375", "input_cache_read": "0.0000000375", "discount": 0},
  "provider_name": "Google AI Studio",
  "tag": "google-ai-studio/flex",
  "service_tier": "flex",
  "quantization": "unknown",
  "max_completion_tokens": 65536,
  "max_prompt_tokens": null,
  "supported_parameters": ["reasoning","include_reasoning","max_tokens","temperature",
    "top_p","seed","response_format","tools","tool_choice","structured_outputs","reasoning_effort"],
  "supports_tool_choice": {"none": false, "auto": true, "required": true, "function": true},
  "status": 0,
  "uptime_last_30m": 100, "uptime_last_5m": 100, "uptime_last_1d": 100,
  "supports_implicit_caching": true,
  "native_tools": {"openrouter:web_search": {"type": "google_search"}},
  "supports_voice_cloning": false,
  "supports_multiple_audio_references": false,
  "supports_image_reference": false,
  "supports_diarization": false,
  "latency_last_30m": null,
  "throughput_last_30m": null
}
```

**Variants (docs 📄 + live)**
- **Catalog variants** are separate `/models` entries with their own metadata: `:free`, `:batch` (active); `:thinking`, `:extended` (deprecated). A `:free` entry can have a shorter context and zero pricing.
- **Routing variants** are accepted on any model id at request time and are *not* listed: `:nitro`, `:floor`, `:exacto` (active); `:online` (deprecated).
- Resolution rule (docs): split on `:`, keep at most one catalog suffix, drop routing suffixes. `GET /api/v1/model/{id}` and `.../endpoints` apply this rule server-side (404 / empty `endpoints` when the catalog entry doesn't exist).
- `alias_target` field marks alias entries.

**"What kind of model is this?" — field rules**
- `endpoints` contains `/api/v1/embeddings` → embedding model; `/api/v1/rerank` → reranker; `/api/v1/images` + `output_modalities` ∋ `image` → image generation; `/api/v1/videos` + `output_modalities` ∋ `video` → video generation; `output_modalities` ∋ `audio` → audio generation (TTS/music); `input_modalities` ∋ `audio` + `output_modalities` = [text] → audio understanding.
- `reasoning.mandatory == true` → reasoning-always; `supported_efforts` non-empty & not mandatory → conditional reasoning.
- `supported_parameters` ∋ `tools`/`tool_choice` → tool calling; ∋ `structured_outputs`/`response_format` → structured output.
- `pricing.request` present & `prompt`/`completion` = "0" → per-request-priced reranker.
- **Must query with `output_modalities=all`** to see embeddings/rerank/image-only models at all.

**Gaps / fallbacks**
- No per-parameter schema or allowed values (names only).
- No streaming flag per model (all chat endpoints stream; not declared).
- No variants object — variants are suffixed sibling ids; a model with no suffixes exposes no variants beyond `reasoning.supported_efforts`.
- Dynamic routers (`pricing == "-1"`) and `:free` sentinels need special handling in any cost sort.

---

### 2.2 OpenAI 📄

**Model list endpoint**
- `GET https://api.openai.com/v1/models` — `Authorization: Bearer $OPENAI_API_KEY`.
- Envelope: `{ "object": "list", "data": [Model], "first_id": ..., "last_id": ..., "has_more": ... }`.
- Pagination (newer than cursor-only docs of old): `after` (previous page's `last_id`), `limit` (default **10000**, max 10000), `order` (`asc`|`desc`, default `desc`). When pagination is disabled the full list is returned with only `object` and `data`, and valid paging parameters are ignored. **Note the param name is `after`, not `after_id`.**

**Per-model metadata fields — that's all there is** 📄

```json
{
  "object": "list",
  "first_id": "gpt-6.3-astra",
  "last_id": "gpt-6.3-astra",
  "has_more": false,
  "data": [
    {"id": "gpt-6.3-astra", "object": "model", "created": 1686935002,
     "owned_by": "openai", "shutdown_date": null}
  ]
}
```

Fields: `id`, `created` (unix seconds), `object` (`"model"`), `owned_by`, `shutdown_date` (date string or null — newer field). **No context window, no modalities, no pricing, no capability flags, no endpoints, no reasoning info.**

**Reasoning configuration (docs guide 📄, call-time)**
- Chat Completions: `reasoning_effort` — model-dependent subset of `none, minimal, low, medium, high, xhigh, max`. Example from docs: for `gpt-6.3-astra` set `low|medium|high|xhigh` in Chat Completions; the Responses API additionally accepts `max`. Omitted → default `medium`. Some models reject `none`/`minimal` with HTTP 400.
- Responses API: `reasoning: {"effort": "...", "mode": "standard"|"pro", "summary": "...", "context": "auto"|"current_turn"|"all_turns"}`; `max_output_tokens` caps visible+reasoning tokens; `usage.output_tokens_details.reasoning_tokens` reports reasoning spend.
- Context windows are published on the human model-reference pages (developers.openai.com/api/docs/models), **not** via the API.

**Model-kind signals:** none from the API. Chat vs embeddings vs image vs TTS vs transcription cannot be distinguished from `/v1/models`. (Id conventions like `whisper-*`, `text-embedding-*`, `dall-e-*`, `tts-*` exist but name-based inference is exactly what AgentMesh's design forbids — treat as admin-override territory, or source from docs with `provider_docs` evidence.)

**Gaps / fallbacks:** everything above. OpenAI is the largest metadata gap in the fleet: scan yields ids only; context/output limits must default to "flexible" or admin config.

---

### 2.3 Google Gemini 📄

**Model list endpoint**
- `GET https://generativelanguage.googleapis.com/v1beta/models` — auth via `?key=$GEMINI_API_KEY` query param **or** `x-goog-api-key: <key>` header (registry uses the header).
- Envelope: `{ "models": [Model], "nextPageToken": "..." }`.
- Pagination: `pageSize` (default 50; **max 1000 per page** even if larger passed), `pageToken` (echo `nextPageToken`; all other params must match).

**Per-model metadata fields (Model resource 📄, exact names)**
- `name` — required, resource name `models/{model}` (e.g. `models/gemini-1.5-flash-001`).
- `baseModelId` — required (e.g. `gemini-1.5-flash`); pass this to generation requests.
- `version` — required (major version, e.g. `1.0`/`1.5`).
- `displayName`, `description`.
- `inputTokenLimit` (int) — max input tokens.
- `outputTokenLimit` (int) — max output tokens.
- `supportedGenerationMethods` (string array) — PascalCase verbs; docs cite `generateMessage` and `generateContent`; the Python SDK samples filter on `generateContent` and `embedContent` (also `countTokens` historically).
- `temperature` (default used by backend), `maxTemperature`, `topP` (default), `topK` (empty ⇒ top-k not allowed).
- `thinking` (boolean) — whether the model supports thinking.

**No** pricing, no modality lists, no tool-support flags, no variants object (versions are the `name`/`baseModelId`/`version` fields).

**Reasoning at call time (📄 thinking docs + generateContent reference)**
- `generationConfig.thinkingConfig.thinkingBudget` (int): Gemini 2.5 — `0` disables (Flash/Flash-Lite), `-1` automatic; per-model min/max/default documented (e.g. 2.5 Flash 1–24576, default auto ≤8192). **Deprecated for Gemini 3; setting it on Gemini 4 returns 400 INVALID_ARGUMENT.**
- `generationConfig.thinkingConfig.thinkingLevel` (enum `THINKING_LEVEL_UNSPECIFIED|MINIMAL|LOW|MEDIUM|HIGH|XHIGH`): recommended for Gemini 3+; model-dependent support; mutually exclusive with `thinkingBudget` in one request. Per-model supported levels are published in a docs table (e.g. gemini-helium: minimal/low/medium/high/xhigh, default high) — **not** in the models API.
- Interactions API (`POST /v1beta/interactions`): `generation_config.thinking_level` (lowercase strings), `thinking_summaries`.
- `max_output_tokens` caps thinking+output jointly; hitting it yields `finish_reason: MAX_TOKENS`.

**Model-kind signals:** `supportedGenerationMethods` ∋ `embedContent` → embedding; ∋ `generateContent`/`generateMessage` → chat/completion; `thinking == true` → reasoning-capable. Image-generation Gemini models (Nano Banana family) appear in the same list; the API gives no dedicated flag for them beyond methods/thinking — **[unverified]** whether any field distinguishes them in `/models`.

**Gaps / fallbacks:** no pricing; no modality declarations; thinking levels not exposed (docs table = `provider_docs` evidence, medium confidence); variants = versioned names only.

---

### 2.4 Anthropic 📄

**Model list endpoint**
- `GET https://api.anthropic.com/v1/models` — auth `x-api-key: <key>` (docs examples also show `Authorization: Bearer`); header `anthropic-version` (current example value `2026-10-21`; AgentMesh sends `2023-06-01`, still valid). Optional `anthropic-workspace-id`.
- Envelope: `{ "data": [ModelInfo], "first_id": ..., "last_id": ..., "has_more": bool }`.
- Pagination/query: `after_id`, `before_id` (cursors), `limit` (default 20, **max 1000**), `lifecycle[]` filter (`active|deprecated|retired`, up to 3; default returns active+deprecated).

**Per-model metadata fields (ModelInfo 📄, exact names)**
- `type` (`"model"`), `id`, `display_name`, `created_at` (RFC3339), `lifecycle` (`active|deprecated|retired`), `line` (`haiku|sonnet|opus|fable|mythos` or null — "do not infer a line from the id"), `deprecated_at`, `retires_at`.
- `max_input_tokens` (number|null) — **docs example shows `0`; treat 0/null as unknown** (AgentMesh already does).
- `max_tokens` (number|null) — max accepted `max_tokens` value; example shows `0` ⇒ unknown.
- `capabilities` — object where **keys are always present for all known capabilities**; each entry is `{"supported": bool}` (or nested):
  - `image_input`, `pdf_input` — content-block acceptance.
  - `effort: {supported, low, medium, high, xhigh, max}` — reasoning-effort levels.
  - `thinking: {supported, types: {adaptive, between_tools, disabled, enabled}}` — thinking configurations.
  - `server_tools: {supported, web_search, code_execution}`.
  - `structured_outputs`, `batch`, `citations`, `async_tools`.
  - `context_management: {supported, clear_thinking_20251015, clear_tool_uses_20250919, compact_20260112}`.

**Real JSON (docs example, trimmed):**

```json
{
  "data": [
    {
      "id": "claude-opus-5-5",
      "type": "model",
      "display_name": "Claude Opus 5.5",
      "created_at": "2026-09-21T00:00:00Z",
      "lifecycle": "active",
      "line": "opus",
      "max_input_tokens": 0,
      "max_tokens": 0,
      "capabilities": {
        "async_tools": {"supported": true},
        "batch": {"supported": true},
        "citations": {"supported": true},
        "code_execution": {"supported": true},
        "context_management": {"supported": true,
          "clear_thinking_20251015": {"supported": true},
          "clear_tool_uses_20250919": {"supported": true},
          "compact_20260112": {"supported": true}},
        "effort": {"supported": true, "high": {"supported": true},
          "low": {"supported": true}, "max": {"supported": true},
          "medium": {"supported": true}, "xhigh": {"supported": true}},
        "image_input": {"supported": true},
        "pdf_input": {"supported": true},
        "server_tools": {"supported": true,
          "code_execution": {"supported": true},
          "web_search": {"supported": true}},
        "structured_outputs": {"supported": true},
        "thinking": {"supported": true, "types": {
          "adaptive": {"supported": true},
          "between_tools": {"supported": true},
          "disabled": {"supported": true},
          "enabled": {"supported": true}}}
      }
    }
  ],
  "first_id": "first_id", "has_more": true, "last_id": "last_id"
}
```

**Reasoning at call time (📄 effort + thinking docs)**
- `output_config: {"effort": "low"|"medium"|"high"|"xhigh"|"max"}` — the effort knob; defaults vary (Opus 5.6/5.5, Sonnet 5.6, Haiku 5.5 default `medium`; others `high`).
- `thinking: {"type": "adaptive"}` — model decides (default on Claude 4.7+/Sonnet 5.5 when omitted). `thinking: {"type": "enabled", "budget_tokens": N}` — legacy manual budget (≥1024); **Claude 4.7+ rejects `enabled` with 400**. `{"type": "disabled"}` / `{"type": "between_tools"}` — off variants (model-dependent). `display: "summarized"|"omitted"`.
- Structured outputs: `output_config.format: {"type": "json_schema", "schema": {...}}`.
- Per-message effort: system message with `output_config.effort` + beta header `mid-conversation-output-config-2026-07-01`.

**Model-kind signals:** all Anthropic models are chat/reasoning text models; `image_input` → vision understanding; `pdf_input` → document understanding; `effort.supported`/`thinking.supported` → reasoning. No embeddings/image-gen/TTS models exist on this API.

**Gaps / fallbacks:** no pricing in the models API; `max_input_tokens`/`max_tokens` frequently 0/null ⇒ unknown ⇒ flexible; no per-model endpoint list (single `/v1/messages` surface); no explicit tool-support flag (tools are universal on the Messages API — treat as protocol default, not per-model metadata).

---

### 2.5 Groq 📄

**Model list endpoint**
- `GET https://api.groq.com/openai/v1/models` — `Authorization: Bearer $GROQ_API_KEY`.
- Envelope: `{ "object": "list", "data": [...] }`. **No pagination.**

**Per-model metadata fields (list entry 📄, exact names)**

```json
{
  "object": "list",
  "data": [
    {"id": "gemma2-9b-it", "object": "model", "created": 1693721698,
     "owned_by": "Google", "active": true, "context_window": 8192, "public_apps": null},
    {"id": "whisper-large-v3-turbo", "object": "model", "created": 1728413088,
     "owned_by": "OpenAI", "active": true, "context_window": 448, "public_apps": null},
    {"id": "llama-3.1-8b-instant", "object": "model", "created": 1693721698,
     "owned_by": "Meta", "active": true, "context_window": 131072, "public_apps": null}
  ]
}
```

- `GET /openai/v1/models/{model}` (retrieve) adds `max_completion_tokens` (docs example shows `8192`).
- Fields: `id`, `object`, `created`, `owned_by`, `active` (bool), `context_window` (int), `public_apps`. **No modality, type, capability, or parameter fields.** (Note whisper entries show `context_window: 448` — an audio-input limit, not a text-token window.)

**Reasoning at call time (📄 chat reference)**
- `reasoning_effort` — allowed values `none, default, minimal, low, medium, high, xhigh, max`, but per-model subsets; docs: qwen3 models support `none` + `default`; `openai/gpt-oss-20b`/`120b` support `low|medium|high` (default `medium`); out-of-set values → 400.
- `include_reasoning` (bool) and `reasoning_format` (`hidden|raw|parsed`, mutually exclusive).
- Responses API (beta): `reasoning: {effort, summary}`, `max_output_tokens`.

**Model-kind signals:** none in the API. Whisper = STT, `llama-guard` = moderation, etc. are only documented on the human models page. AgentMesh should keep these unknown (four-state) and offer admin override, or ingest Groq's docs table as `provider_docs` evidence.

**Operations available (📄):** `chat/completions`, `responses`, `audio/transcriptions`, `audio/translations`, `audio/speech`, `batches`, `files`, fine-tunings — but the models list doesn't say which model serves which.

**Gaps / fallbacks:** no modalities/types/params/pricing; `active` is the only availability signal; context window present (good); max output only via retrieve call.

---

### 2.6 DeepSeek 📄

**Model list endpoint**
- `GET /models` on base `https://api.deepseek.com` (docs: "Lists the currently available models, and provides metadata about each one, such as its display name, context window, output limit, supported input/output modalities, supported effort levels, and per-protocol API capabilities"). `Authorization: Bearer <key>`.
- Envelope: `{ "object": "list", "data": [...] }`. **No pagination.**

**Per-model metadata fields (schema 📄, exact names)**
- `id`, `object` (`"model"`), `owned_by` — required.
- `name` — display name "for use in model pickers and model discovery tools".
- `context_window` (int) — "total token capacity … counting both input and output tokens".
- `max_output_tokens` (int) — max accepted `max_tokens`.
- `input_modalities` (string[]) — possible values `text`, `image`.
- `output_modalities` (string[]) — possible values `text`.
- `effort` — `{ "supported_levels": string[] (required, recommended display order; values accepted by the `reasoning_effort` parameter; `none` excluded), "default_level": string (only when defined) }`.
- `api_capabilities` — per-protocol behavior. Verified block: `anthropic_messages: { "system_prompt_update": "leading-only"|"in-history", "tool_update": "leading-only"|"addition-only" }`. **The docs page's Example tab would not render; additional per-protocol blocks may exist — [unverified].**
- "a metadata field may be omitted when the information is not available for that model" — omission ⇒ unknown.

**Reasoning at call time:** `reasoning_effort` parameter takes the `effort.supported_levels` values; `none` turns thinking mode off (not listed in `supported_levels`). DeepSeek also exposes a Messages API (Anthropic-compatible), Responses API, FIM completion (beta), and Tools: Search, Fetch, OCR, Text-to-Speech, Speech-to-Text (docs nav 📄).

**Model-kind signals:** `input_modalities` ∋ `image` → vision; `effort` present → thinking/reasoning model; `output_modalities` = [text] → text generator. No embedding/rerank/image models on this API.

**Gaps / fallbacks:** no pricing in the models API (separate pricing page); no tool/structured-output/parameter declarations; no max-context-per-variant info; example JSON unavailable (see above).

---

### 2.7 Mistral AI 📄

**Model list endpoint**
- `GET https://api.mistral.ai/v1/models` — `Authorization: Bearer <key>`. Query params: `provider`, `model`.
- Envelope: `{ "data": [BaseModelCard | FTModelCard] }`. **No pagination** (returns all).

**Per-model metadata fields (BaseModelCard schema 📄, exact names)**
- `id` (required), `object` (`"model"`), `owned_by` (default `"mistralai"`), `name`, `description`, `type` (default `"base"`; fine-tuned cards use `"fine-tuned"`), `created`, `released_at` (date|null), `internal` (bool, default false), `billing_model_name`.
- `max_context_length` (int, default 32768) — **no max-output field anywhere**.
- `default_model_temperature` (number|null).
- `deprecation` (date-time|null), `deprecation_replacement_model` (string|null).
- `aliases` (string[]).
- `capabilities` (required, all booleans, default false): `audio`, `audio_speech`, `audio_transcription`, `audio_transcription_realtime`, `classification`, `completion_chat`, `completion_fim`, `embedding`, `fine_tuning`, `function_calling`, `moderation`, `ocr`, `reasoning`, `unified_resources`, `vision`.
- `audio_speech_capabilities` (nullable): `{expressiveness, instruction, phoneme_hints (bools), modes: ["offline"|"realtime"], response_formats: string[]}`.
- `audio_transcription_capabilities` (nullable): `{context_bias, diarization, multi_language, turn_detection (bools), languages: string[] (ISO 639-1), modes: ["offline"|"realtime"], timestamp_granularities: ["segment"|"word"], streaming_delays_ms: [{min, max}]}`.
- FTModelCard adds: `archived`, `job`, `root`, `root_version`, `workspace_id`, `classifier_targets`.

**No pricing, no per-model endpoint list, no parameter schemas.**

**Model-kind signals (best boolean map in the fleet):** `completion_chat` → chat; `completion_fim` → fill-in-the-middle; `function_calling` → tools; `vision` → image understanding; `embedding` → embeddings; `classification` → classifier; `moderation` → moderator; `ocr` → document OCR; `reasoning` → reasoning; `audio` → audio understanding; `audio_speech` → TTS; `audio_transcription`(_realtime) → STT. `type` separates base vs fine-tuned. (Legacy `type` values `embedder`/`classifier`/`moderator` that AgentMesh maps are not in the current schema's documented default — keep the mapping, it's harmless.)

**Gaps / fallbacks:** no max output tokens; no pricing; no reasoning *level* exposure (only a boolean `reasoning`); call-time reasoning parameter names not documented on this page — **[unverified]**.

---

### 2.8 xAI (Grok) 📄

**Model list endpoints**
- `GET /v1/models` — Bearer. Base: docs examples now use `https://api.grok.com/v1`; `https://api.x.ai/v1` also appears in the wild (AgentMesh registry uses api.x.ai). Both are xAI-operated — **treat either as valid; note the rebrand.**
- Envelope: `{ "object": "list", "data": [Model] }`. **No pagination.** ⚠️ AgentMesh's `XaiAdapter` tries `result` first ("verified live" per code comment); the official OpenAPI shows `data` + `object:"list"`. Keeping both envelopes is correct.
- **Type-partitioned catalogs (the model-kind signal):**
  - `GET /v1/language-models` → envelope `{ "models": [...] }` — "chat and image understanding models … full information. Additional information compared to /v1/models includes modalities, fingerprint and alias(es)".
  - `GET /v1/image-generation-models` → `{ "models": [...] }`.
  - `GET /v1/video-generation-models` → `{ "models": [...] }`.
  - Per-item: `GET /v1/models/{model_id}`, `/v1/language-models/{model_id}`, etc.

**Per-model metadata fields (📄, exact names)**
- Common: `id`, `aliases` (string[] — "Alias ID(s) … user can use in a request's model field"), `created`, `object` (`"model"`), `owned_by`, `context_length` (int|null), `fingerprint` (language-models only), `version` (language-models only).
- Pricing (integers, **USD cents per 100 million tokens**): `prompt_text_token_price`, `cached_prompt_text_token_price`, `prompt_image_token_price`, `completion_text_token_price`, plus `*_long_context` variants and `long_context_threshold` (0 ⇒ no long-context tier). `search_price` on language-models.
- `capabilities`: `{ "reasoning_effort": string[] (values accepted for `reasoning_effort` or `reasoning.effort`), "default_reasoning_effort": string|null }`.
- Image models: `image_price` (USD cents, default tier = medium quality @ 1k), `pricing: [{ "quality": "low"|"medium"|"high", "resolution": "1k"|"1.5k"|"2k", "price_per_image": int }]` (1/100,000,000ths of a USD cent), `max_prompt_length` (image-generation-models).
- Modalities (language/image/video catalogs): `input_modalities` (e.g. `["text","image"]`; `"audio"` = reference audio), `output_modalities` (e.g. `["text"]`, `["image"]`, `["video"]`).

**Real JSON (docs example, trimmed):**

```json
{
  "data": [
    {"id": "latest", "aliases": [], "context_length": 131072, "created": 1776556800,
     "object": "model", "owned_by": "xai",
     "prompt_text_token_price": 12500, "cached_prompt_text_token_price": 2000,
     "prompt_image_token_price": 12500, "completion_text_token_price": 25000},
    {"id": "grok-420-reasoning", "aliases": [], "context_length": 256000,
     "created": 1768003200, "object": "model", "owned_by": "xai",
     "prompt_text_token_price": 20000, "cached_prompt_text_token_price": 2000,
     "prompt_image_token_price": 0, "completion_text_token_price": 80000,
     "prompt_text_token_price_long_context": 40000,
     "completion_text_token_price_long_context": 160000,
     "long_context_threshold": 128000,
     "capabilities": {"reasoning_effort": ["low","medium","high","xhigh"],
       "default_reasoning_effort": "high"}},
    {"id": "grok-imagine-image", "aliases": [], "context_length": 1024,
     "created": 1769472000, "object": "model", "owned_by": "xai",
     "image_price": 200000000}
  ],
  "object": "list"
}
```

`/v1/language-models` entry adds:

```json
{"id": "latest", "fingerprint": "fp_777a9f8466", "version": "1.0",
 "input_modalities": ["text", "image"], "output_modalities": ["text"],
 "search_price": 0, "long_context_threshold": 0, "aliases": ["grok-4.3-latest"], ...}
```

**Reasoning at call time (📄 responses reference):** `reasoning: {"effort": ...}` or top-level `reasoning_effort` (same values; model-dependent, e.g. grok-420-reasoning low/medium/high/xhigh default high); `max_output_tokens` (default 128000 when unset); `search_parameters: {mode: off|on|auto, sources[], from_date, to_date, max_search_results, return_citations}`; `stream` (SSE, `data: [DONE]`). Primary surface is `POST /v1/responses` (OpenAI-compatible shape); `/v1/chat/completions` also exists.

**Model-kind signals:** membership in `/v1/language-models` vs `/v1/image-generation-models` vs `/v1/video-generation-models` is definitive; `output_modalities` confirms; `capabilities.reasoning_effort` ⇒ reasoning; `image_price`/`pricing` tiers ⇒ image generation.

**Gaps / fallbacks:** `/v1/models` alone has no modalities (must call language-models for those); no streaming flag; no tool-support flag (tools are universal on the API); no max-output field; price units are unusual (cents/100M tokens — conversion: `value * 100 / 1e8` = USD per token ⇒ `value` = USD per 100M... precisely: 12500 cents/100M tokens = $125/100M = $1.25/M).

---

### 2.9 Together AI 📄 (+ ⚠️ OpenAPI mirror)

**Model list endpoint**
- `GET /v1/models` — Bearer. Base: docs now use `https://api.together.ai/v1`; legacy `https://api.together.xyz/v1` still seen (AgentMesh registry uses .xyz).
- **Envelope: top-level JSON array** — Together's API-reference preview and its OpenAPI both show the 200 body as a bare `[ModelInfo, ...]`, not `{data:[...]}`. Together's own docs note "`/v1/models` returns Together's own response format, so the Anthropic SDKs raise an error or return an empty list." ⚠️ Not live-verified (auth required); older Together responses used `{object:"list",data:[...]}` — **handle both shapes**.
- Query: `dedicated` (bool). **No pagination.**

**Per-model metadata fields (ModelInfo 📄/⚠️, exact names)**

```json
[
  {
    "id": "Austism/chronos-hermes-13b",
    "object": "model",
    "created": 1692896905,
    "type": "chat",
    "display_name": "Chronos Hermes (13B)",
    "organization": "Austism",
    "link": "<string>",
    "license": "other",
    "context_length": 2048,
    "pricing": {"hourly": 0, "input": 0.3, "output": 0.3, "base": 0, "finetune": 0}
  }
]
```

- `type` enum: `chat`, `language`, `code`, `image`, `embedding`, `moderation`, `rerank` — **the model-kind signal**.
- `pricing` — USD **per 1M tokens** (`input`, `output`, `cached_input`; dedicated-oriented `hourly`, `base`, `finetune`).
- No max-output, no modalities detail, no reasoning config, no variants in v1.

**Richer catalog — `GET /v2/supported-models` (DMI API 📄)**
- Envelope `{ "data": [...], "object": "list", "next_cursor": ... }`; query `modality` (`MODALITY_TEXT|IMAGE|AUDIO|VIDEO`), `product` (`PRODUCT_SERVERLESS|DEDICATED|FINE_TUNING`), `search`, `adapterMode`, `limit`, `after`.
- Entry fields: `id`, `name`, `displayName`, `inputModalities[]`/`outputModalities[]` (MODALITY_* enums), `products[]`, `capabilities[]` — `CAPABILITY_CHAT`, `CAPABILITY_EMBEDDING`, `CAPABILITY_RERANKING`, `CAPABILITY_IMAGE_GENERATION`, `CAPABILITY_VIDEO_GENERATION`; `features[]` — `FEATURE_TOOL_CALLING`, `FEATURE_STRUCTURED_OUTPUT`, `FEATURE_REASONING`; `displayType` (`chat|language|code|image|embedding|rerank|moderation|audio|video|transcribe`); `status` (`SUPPORTED_MODEL_STATUS_RECOMMENDED|SUPPORTED|DEPRECATED|HIDDEN`); `publisher`; `contextLength` (string); `serverlessEndpoint`; `pricing: {input, output, cachedInput}` (USD/1M); `unitPrices: [{unit: PRICING_UNIT_AUDIO_MINUTE|PRICING_UNIT_MILLION_CHARACTERS, tier: PRICING_TIER_STANDARD|BATCH|REALTIME, priceUsd}]`; `familyId`; `deploymentProfiles[]` (dedicated).
- Also `GET /v1/voices` → `data: [{model, voices: [{id, name}]}]` (audio model voices).
- Passthrough models require `stream: true` (400 `streaming_required` otherwise).

**Model-kind signals:** v1 `type` enum; v2 `capabilities` + `displayType` + modalities enums.

**Gaps / fallbacks:** no reasoning levels; no per-model endpoint list; array envelope breaks naive `{data}` parsers; pricing for TTS/STT is per-char/per-minute (see unitPrices).

---

### 2.10 Fireworks AI 📄

**Two catalogs:**

**(a) Control-plane catalog (official, recommended for discovery) 📄**
- `GET https://api.fireworks.ai/v1/accounts/{account_id}/models` — `Authorization: Bearer <key>`.
- Envelope: `{ "models": [...], "nextPageToken": "...", "totalSize": int }`.
- Pagination: `pageSize` (default 50, **max 200**), `pageToken`; `filter` (AIP-160 grammar, e.g. `supports_serverless=true`), `orderBy`, `readMask`.
- Model fields (exact names): `name` (e.g. `accounts/fireworks/models/<id>`), `displayName`, `description`, `createTime`, `createdBy`, `state` (`UPLOADING|VALIDATING|READY|FAILED`), `status{code,message}`, **`kind`** (`KIND_UNSPECIFIED|HF_BASE_MODEL|HF_PEFT_ADDON|HF_TEFT_ADDON|FLUMINA_BASE_MODEL|FLUMINA_ADDON|DRAFT_ADDON|LIVE_MERGE|CUSTOM_MODEL|EMBEDDING_MODEL|SNAPSHOT_MODEL`), `githubUrl`, `huggingFaceUrl`, `baseModelDetails{worldSize, checkpointFormat, parameterCount, moe, modelType, defaultPrecision, ...}`, `peftDetails`, `public`, `conversationConfig{style, system, template}`, **`contextLength`**, **`supportsImageInput`**, **`supportsTools`**, `importedFrom`, `fineTuningJob`, `deprecationDate{year,month,day}`, `supportsLora`, `defaultSamplingParams` (map of floats), `supportsServerless`, **`serverlessModes[]`**: `{name, usageIdentifier, serviceTier, useCases: string[], aliases: string[], inferenceGeo, skuInfos: [{sku, amount{currencyCode,units,nanos}, unit, skuId}], modelTier}`, `rewardModelDetails`, `uploadValidation`.
- Serverless-only listing: `GET /v1/serverless/models?use_cases=coding` — entries carry `aliases` pointing at routers (e.g. `accounts/fireworks/routers/glm-latest`).

**(b) OpenAI-compatible inference API 📄/⚠️**
- Base `https://api.fireworks.ai/inference/v1` — Bearer. `chat/completions`, `completions`, `decisions`, plus Anthropic-compatible `messages` at `https://api.fireworks.ai/inference` (docs 📄).
- `GET /inference/v1/models` **exists in practice** (third-party tools use it for discovery; OpenAI-shaped list) but is **not documented** in the official compatibility page; one GitHub issue ⚠️ reports intermittent `500 Error listing deployed models` for some accounts (a tool switched to the control-plane catalog for key validation). A third-party source notes the OpenAI-compatible listing's `owned_by` is always `"fireworks"` ⚠️.
- Model ids are resource names: `accounts/fireworks/models/<model>` or routers `accounts/fireworks/routers/<model>`; LoRA routing via `model#deployment`.

**Variants:** `serverlessModes` are provider-declared variants — Standard (no flag), Priority (`service_tier: "priority"`), Fast / Ultra-fast / Flex (alternate `usageIdentifier` router ids), Spot (`service_tier: "spot"` or `-spot` id suffix); `useCases` tags (e.g. `"coding"`); `aliases`.

**Reasoning at call time (📄):** `reasoning_effort` (e.g. `"medium"`) on chat/completions; responses carry `reasoning_content`; Anthropic-compatible `thinking: {"type": "enabled", "budget_tokens": N}`; NIM-style `chat_template_kwargs: {"enable_thinking": false}`.

**Model-kind signals:** `kind == EMBEDDING_MODEL` → embeddings; `supportsImageInput` → vision; `supportsTools` → tool calling; `kind FLUMINA_*` → Flumina family (Fireworks' image-model family — the image-gen association is product knowledge, ⚠️ not stated in the schema); `serverlessModes.useCases` → tags. No max-output field; pricing only via `skuInfos` on the serverless read path (google.type.Money, unit "1M tokens").

**Gaps / fallbacks:** account id required for the control plane (`fireworks` for the public catalog); inference `/models` unofficial; no per-model max-output; no streaming flag.

---

### 2.11 Generic / custom OpenAI-compatible endpoints 📄 (standard) + ⚠️ (heuristics)

**Standard shape**
- `GET {base_url}/models` (or `{base_url}` if base already ends in `/v1`) — most use `Authorization: Bearer <key>`; local servers (Ollama `http://localhost:11434/v1`, vLLM, LM Studio `http://localhost:1234/v1`, LocalAI) commonly accept any/no key ⚠️.
- Envelope: OpenAI-style `{object:"list", data:[{id, object, created, owned_by}]}` is the norm; exceptions seen in the wild: Together's top-level array, xAI/Gemini `models` key.
- Entries carry **no capability metadata** on vLLM/Ollama-class servers.

**What can and cannot be auto-inferred from a bare base URL**
- ✅ Can infer (host table, §4.2): known providers' adapter/auth/path.
- ✅ Can probe: `GET {base}/models` with Bearer → if 200 + JSON list with string `id` fields ⇒ OpenAI-compatible; envelope discovered by shape (`data` key / `models` key / top-level array); `models_path` discovered by trying `/models` then `/v1/models`.
- ✅ Can heuristically classify entry shape ⚠️: entries with `capabilities`/`display_name`/`lifecycle` ⇒ Anthropic-style; `supportedGenerationMethods`/`inputTokenLimit` ⇒ Gemini-style; plain `created`/`owned_by` ⇒ OpenAI-style.
- ❌ Cannot infer: the API key itself; non-Bearer auth on unknown hosts (some use `x-api-key`, `api-key`, `Ocp-Apim-Subscription-Key` for Azure); whether a deployment is Anthropic-protocol (`/v1/messages`) vs OpenAI-protocol; streaming support (needs a runtime call, which AgentMesh reserves for explicit verification); capabilities of metadata-poor servers. **These must be asked of the user.**
- Azure OpenAI is a notable non-match: path `/openai/deployments/{deployment}/chat/completions?api-version=...` with `api-key` header — detect by hostname `*.openai.azure.com` and ask for deployment-scoped config.

---

## 3. Cross-provider matrix

| Provider | List path (on base) | Auth | Envelope | Pagination | Context field | Output-limit field | Modality fields | Reasoning / variants exposure | Parameter exposure | Pricing | Model-kind signals |
|---|---|---|---|---|---|---|---|---|---|---|---|
| **OpenRouter** | `/api/v1/models` (public) | Bearer (optional) | `data` (+`total_count`,`links`) | server-side filters (`output_modalities=all` needed for non-text) | `context_length`, `top_provider.context_length` | `top_provider.max_completion_tokens` | `architecture.input_modalities`/`output_modalities` (+`modality` string) | `reasoning.{mandatory,supported_efforts,default_effort,default_enabled}`; catalog variants = suffixed sibling ids (`:free`,`:batch`) | `supported_parameters` (names only), `default_parameters` | `pricing` strings USD/token + `overrides`, sentinels `-1`/`0` | `endpoints` paths + modality tokens (`embeddings`,`rerank`,`image`,`video`,`audio`) |
| **OpenAI** | `/v1/models` | Bearer | `data` (+`first_id`,`last_id`,`has_more`) | `after`+`limit`(≤10000)+`order` | — | — | — | — (docs only) | — | — (docs only) | — (none) |
| **Gemini** | `/v1beta/models` | `x-goog-api-key` (or `?key=`) | `models` (+`nextPageToken`) | `pageSize`(≤1000)+`pageToken` | `inputTokenLimit` | `outputTokenLimit` | — (methods only) | `thinking` (bool); levels docs-only | defaults: `temperature`,`maxTemperature`,`topP`,`topK` | — | `supportedGenerationMethods` (`generateContent`/`embedContent`/…) |
| **Anthropic** | `/v1/models` | `x-api-key` (+`anthropic-version`) | `data` (+`first_id`,`last_id`,`has_more`) | `after_id`/`before_id`/`limit`(≤1000)/`lifecycle[]` | `max_input_tokens` (0/null=unknown) | `max_tokens` (0/null=unknown) | via `capabilities.image_input`/`pdf_input` | `capabilities.effort.{low..max}`, `capabilities.thinking.types.{adaptive,between_tools,disabled,enabled}` | — | — | capabilities object (chat-only provider) |
| **Groq** | `/openai/v1/models` | Bearer | `data` | none | `context_window` | `max_completion_tokens` (retrieve only) | — | — (docs only) | — | — | — (none in API) |
| **DeepSeek** | `/models` | Bearer | `data` | none | `context_window` (in+out) | `max_output_tokens` | `input_modalities` (text,image), `output_modalities` (text) | `effort.{supported_levels,default_level}` → `reasoning_effort` values | `api_capabilities` (per protocol) | — | modalities + `effort` presence |
| **Mistral** | `/v1/models` | Bearer | `data` | none | `max_context_length` | — | `capabilities.vision`/`audio`/`ocr` booleans | `capabilities.reasoning` (bool only) | — | — | `capabilities.*` booleans (15), `type` (base/fine-tuned) |
| **xAI** | `/v1/models` (+`/v1/language-models`, `/v1/image-generation-models`, `/v1/video-generation-models`) | Bearer | `data` (models: `models`) ⚠️ code tries `result` first | none | `context_length` | — | `input_modalities`/`output_modalities` (type catalogs) | `capabilities.{reasoning_effort[],default_reasoning_effort}`; `aliases` | — | ints, **USD cents per 100M tokens**; `image_price`, `pricing[{quality,resolution,price_per_image}]` | endpoint membership + `output_modalities` |
| **Together** | `/v1/models` (rich: `/v2/supported-models`) | Bearer | **top-level array** (v2: `data`+`next_cursor`) | none (v1); `limit`/`after` (v2) | `context_length` | — | v1 `type`; v2 `inputModalities`/`outputModalities` | — (v1); v2 `features` ∋ `FEATURE_REASONING` | — | v1 `pricing{input,output,cached_input,...}` USD/1M; v2 `pricing`+`unitPrices` | v1 `type` enum (chat/language/code/image/embedding/moderation/rerank); v2 `capabilities`+`displayType` |
| **Fireworks** | control plane `/v1/accounts/{id}/models` (inference `/inference/v1/models` ⚠️) | Bearer | `models` (+`nextPageToken`,`totalSize`) | `pageSize`(≤200)+`pageToken`+`filter` | `contextLength` | — | `supportsImageInput` (bool) | `serverlessModes` (usageIdentifier/serviceTier/useCases/aliases) | `defaultSamplingParams` | `skuInfos` (serverless read path) | `kind` enum (incl. `EMBEDDING_MODEL`), `supportsTools` |

---

## 4. Auto-configuration inference

### 4.1 From a known provider name
The existing `app/ai/registry.py` already encodes this; the research confirms/corrects it:

| key | adapter | base_url | models_path | auth | extra headers | operations (confirmed) | streaming |
|---|---|---|---|---|---|---|---|
| openrouter | openai_compatible | `https://openrouter.ai/api/v1` | `/models` | Bearer (optional) | — | chat, complete, embed, tool_call, images, videos, rerank | yes (SSE) |
| openai | openai_compatible | `https://api.openai.com/v1` | `/models` | Bearer | — | chat, complete, responses, embed, image, speech, transcribe, tool_call | yes |
| gemini | gemini | `https://generativelanguage.googleapis.com/v1beta` | `/models` | `x-goog-api-key` (no scheme) | — | chat, complete, embed, tool_call | yes (`streamGenerateContent?alt=sse`) |
| anthropic | anthropic | `https://api.anthropic.com/v1` | `/models` | `x-api-key` **or** Bearer | `anthropic-version` | chat, complete, tool_call, vision, messages | yes (SSE events) |
| groq | openai_compatible | `https://api.groq.com/openai/v1` | `/models` | Bearer | — | chat, complete, responses, transcribe, translate, speech, tool_call | yes |
| deepseek | openai_compatible | `https://api.deepseek.com` | `/models` | Bearer | — | chat, complete, responses, messages, fim, tools (search/fetch/ocr/tts/asr) | yes |
| xai | openai_compatible | `https://api.x.ai/v1` (alias `https://api.grok.com/v1`) | `/models` | Bearer | — | responses, chat, complete, tool_call, image/video gen | yes |
| mistral | openai_compatible | `https://api.mistral.ai/v1` | `/models` | Bearer | — | chat, complete, embed, fim, ocr, classifiers, audio speech/transcriptions, tool_call | yes |
| together | openai_compatible | `https://api.together.ai/v1` (legacy `.xyz`) | `/models` | Bearer | — | chat, complete, embed, rerank, audio speech/transcriptions, tool_call | yes (passthrough: required) |
| fireworks | openai_compatible | `https://api.fireworks.ai/inference/v1` | `/models` ⚠️ prefer control plane `/v1/accounts/fireworks/models` | Bearer | — | chat, complete, decisions, messages (anthropic-compat) | yes |

### 4.2 Base-URL → configuration mapping (for "Add provider" auto-fill)

Match the hostname (case-insensitive, ignore trailing `/v1` and path):

| Hostname pattern | Adapter | Auth header | Scheme | Models path | Pagination | Notes |
|---|---|---|---|---|---|---|
| `openrouter.ai` | openrouter | `Authorization` | Bearer (optional) | `/api/v1/models` | filters | append `?output_modalities=all` for full catalog |
| `api.openai.com` | openai_compatible | `Authorization` | Bearer | `/v1/models` | `after`/`limit`/`order` | no metadata |
| `generativelanguage.googleapis.com` | gemini | `x-goog-api-key` | (none) | `/v1beta/models` | `pageToken` | |
| `api.anthropic.com` | anthropic | `x-api-key` | (none) | `/v1/models` | `after_id`/`limit` | add `anthropic-version` |
| `api.groq.com` | openai_compatible | `Authorization` | Bearer | `/openai/v1/models` | none | |
| `api.deepseek.com` | openai_compatible | `Authorization` | Bearer | `/models` | none | |
| `api.mistral.ai` | openai_compatible | `Authorization` | Bearer | `/v1/models` | none | rich capabilities |
| `api.x.ai`, `api.grok.com` | openai_compatible | `Authorization` | Bearer | `/v1/models` | none | also type catalogs |
| `api.together.ai`, `api.together.xyz` | openai_compatible | `Authorization` | Bearer | `/v1/models` | none | **array envelope** |
| `api.fireworks.ai` | openai_compatible | `Authorization` | Bearer | `/inference/v1/models` (inference) or `/v1/accounts/{id}/models` (control plane) | `pageToken` (control) | |
| `*.openai.azure.com` | azure_openai (ask) | `api-key` | (none) | deployment-scoped | — | ask for deployment name + api-version |
| `localhost`, `127.0.0.1`, `*.local` | openai_compatible (probe) | optional | Bearer (any) | probe `/v1/models` | none | Ollama/vLLM/LM Studio |

### 4.3 Probe algorithm for unknown base URLs (proposed, encode as detection rules)

1. Normalize base URL; try `GET {base}/models`, then `GET {base}/v1/models`, with the supplied key as `Authorization: Bearer`.
2. On 200 + JSON: locate the list by shape — top-level array, `data[]`, `models[]`, or `result[]`. Entries with a string `id` ⇒ **OpenAI-compatible**; record the working path as `models_path`.
3. Classify entry shape (evidence source `inferred`, low confidence):
   - `capabilities` + `display_name` + `lifecycle` ⇒ Anthropic-style protocol.
   - `supportedGenerationMethods` + `inputTokenLimit` ⇒ Gemini-style.
   - plain `created`/`owned_by` ⇒ OpenAI-style.
4. On 401: optionally retry with `x-api-key` (Anthropic) and `x-goog-api-key` (Gemini) — each success is an `inferred`-confidence hint; if all fail, **ask the user** for the auth scheme.
5. Streaming: default `true` for OpenAI-compatible chat; never claim without a runtime test (AgentMesh's verification stage is explicit-only).
6. What must be asked: API key; custom headers; non-standard paths; Azure deployments; any provider whose protocol isn't discoverable by probe.

---

## 5. Auto-detection rules the implementation can encode

### 5.1 Provider-reported signals (high confidence — `provider_api` evidence)

**Context / limits**
- OpenRouter: `context_length`; `top_provider.max_completion_tokens`; per-endpoint `context_length`/`max_completion_tokens`/`max_prompt_tokens` from the endpoints detail call.
- Gemini: `inputTokenLimit`, `outputTokenLimit`.
- Anthropic: `max_input_tokens`, `max_tokens` — **only when > 0**; 0/null ⇒ unknown ⇒ flexible.
- DeepSeek: `context_window`, `max_output_tokens`.
- Mistral: `max_context_length`.
- xAI: `context_length` (null ⇒ unknown); `long_context_threshold` marks tiered pricing.
- Together: `context_length` (v1), `contextLength` (v2, string).
- Fireworks: `contextLength`.
- Groq: `context_window` (list), `max_completion_tokens` (retrieve).
- OpenAI: none ⇒ flexible default + admin override.

**Modalities → capabilities** (input = understand, output = produce)
- OpenRouter: `architecture.input_modalities`/`output_modalities` tokens `text|image|file|audio|video|embeddings|rerank`.
- DeepSeek: `input_modalities` (`text|image`), `output_modalities` (`text`).
- xAI: `input_modalities`/`output_modalities` on type catalogs.
- Together v2: `inputModalities`/`outputModalities` MODALITY_* enums.
- Anthropic: `capabilities.image_input` → vision.understanding; `capabilities.pdf_input` → documents.pdf_understanding.
- Mistral: `capabilities.vision` → vision; `capabilities.audio` → audio understanding; `capabilities.ocr` → documents.
- Fireworks: `supportsImageInput` → vision.

**Operations / endpoints**
- OpenRouter: `endpoints[]` paths map 1:1 to operations (see AgentMesh `_ENDPOINT_TYPE_MAP`, already aligned).
- Gemini: `supportedGenerationMethods` (`generateContent`/`generateMessage` → chat; `embedContent` → embed; `countTokens` → utility).
- Fireworks: `kind`, `supportsTools`, `conversationConfig` (chat enabled), `serverlessModes`.
- Together v2: `capabilities` CAPABILITY_* enums.

**Capabilities / parameters**
- Anthropic `capabilities.*` — keys always present ⇒ `{"supported": false}` is a genuine *unsupported* state (four-state engine already handles).
- Mistral `capabilities.*` booleans — same.
- OpenRouter `supported_parameters` ∩ {`tools`,`tool_choice`} → tool_calling.function; ∩ {`structured_outputs`,`response_format`,`strict_tool_schemas`} → language.structured_output; ∩ {`reasoning`,`reasoning_effort`,`include_reasoning`} → text.reasoning; ∩ {`web_search_options`} → agent.web_search.
- OpenRouter endpoint detail: `supports_tool_choice.{none,auto,required,function}` per upstream; `native_tools`; `supports_voice_cloning`/`supports_diarization`/`supports_image_reference`.
- Fireworks `supportsTools` → tool_calling.function.
- Together v2 `features` ∩ {FEATURE_TOOL_CALLING, FEATURE_STRUCTURED_OUTPUT, FEATURE_REASONING}.

**Reasoning configuration**
- OpenRouter: `reasoning.{mandatory, supported_efforts, default_effort, default_enabled}` — efforts are variants with patch `{reasoning_effort: <effort>}`.
- Anthropic: `capabilities.effort.<level>.supported` → effort variants; `capabilities.thinking.types.*` → thinking-type variants; call-time params `output_config.effort`, `thinking.type`(+`budget_tokens` legacy).
- DeepSeek: `effort.supported_levels` (values for `reasoning_effort`), `effort.default_level`.
- xAI: `capabilities.reasoning_effort[]`, `capabilities.default_reasoning_effort`; call-time `reasoning.effort`/`reasoning_effort`.
- Gemini: `thinking == true` ⇒ reasoning supported (mode budget/level); levels are docs-only ⇒ mark `provider_docs` medium-confidence or unknown.
- Groq: nothing in API; call-time `reasoning_effort` subsets documented per model family.
- Fireworks: nothing in list metadata; call-time `reasoning_effort`.

**Variants (provider-supplied)**
- OpenRouter: suffixed sibling catalog entries (`:free`, `:batch`) — kind routing/serving; `reasoning.supported_efforts` — kind reasoning; `alias_target`.
- Anthropic: effort levels + thinking types.
- xAI: `aliases[]`; (type catalogs partition kinds).
- Fireworks: `serverlessModes[]` (usageIdentifier/serviceTier/useCases/aliases) — serving variants.
- Together: dedicated/fast/spot id variants exist in the catalog as separate ids (docs tables), no structured variant field in v1.
- DeepSeek/Mistral/Gemini/Groq/OpenAI: no structured variants ⇒ reasoning-effort tiers only where exposed (DeepSeek), else "flexible".

**Model kind (field → type rules)**
- OpenRouter: endpoints + modality tokens (see §2.1).
- Together v1: `type` enum; v2: `displayType`/`capabilities`.
- xAI: catalog membership (language/image-generation/video-generation) + `output_modalities`.
- Fireworks: `kind` enum (`EMBEDDING_MODEL` → embeddings; `FLUMINA_*` → image family ⚠️ product knowledge).
- Mistral: `capabilities` booleans (`embedding`, `moderation`, `classification`, `audio_speech`, `audio_transcription`, `completion_fim`, `ocr`).
- Anthropic: always chat/reasoning; `image_input`/`pdf_input` refine.
- Gemini: methods (`embedContent` → embeddings).
- DeepSeek: modalities + effort.
- Groq / OpenAI: **no API signal** ⇒ unknown; require admin override or docs-sourced evidence (`whisper-*`=STT etc. is name-based and must not be auto-asserted).

### 5.2 Must default to flexible/unknown (never guess)

| Provider | Unknown at scan time | Fallback |
|---|---|---|
| OpenAI | context, max output, modalities, pricing, reasoning, kind | flexible limits; admin override; docs page as `provider_docs` evidence |
| Groq | kind, modalities, tools, params, pricing, max output (list) | unknown capabilities; retrieve call for `max_completion_tokens` |
| Mistral | max output, pricing, reasoning levels, params | unknown |
| Gemini | pricing, modalities, tool flags, thinking levels | unknown / docs table |
| Anthropic | context/output when 0/null, pricing | flexible |
| DeepSeek | pricing, params, extra protocol blocks [unverified] | unknown |
| xAI | modalities on `/v1/models` (use type catalogs), max output, streaming flag | second call to type catalog |
| Together | max output, reasoning, variants (v1) | unknown; v2 catalog enriches |
| Fireworks | max output, pricing (list), streaming flag | control-plane read path |
| Generic | everything but id | flexible + admin override |
| All | streaming support (not declared anywhere) | adapter default; runtime verification is explicit-only |

---

## 6. Gaps and surprising findings

1. **OpenAI's list is metadata-free** — contradicts the assumption that every major provider exposes capabilities. The new `shutdown_date` field is the only addition beyond the classic quartet.
2. **OpenRouter's default listing hides non-text-output models.** A plain `GET /models` misses all embeddings/rerank models (verified: 48 + 14 models only via `output_modalities=` filters). AgentMesh's `OpenRouterAdapter` currently fetches the bare URL — it should append `?output_modalities=all`.
3. **Together returns a top-level array**, which dict-only envelope parsers silently drop (would scan to zero models).
4. **xAI price units are USD cents per 100M tokens as integers** — multiplying by 1e6/1e8 like OpenRouter would be off by orders of magnitude. Also `price_per_image` is in 1/100,000,000ths of a USD cent.
5. **xAI envelope discrepancy:** AgentMesh code says `result` was "verified live"; official OpenAPI says `data`. Both are handled; keep both, prefer `data`.
6. **Anthropic `max_input_tokens: 0`** in the official example — zero means unknown, not "no context".
7. **OpenAI pagination uses `after`, Anthropic uses `after_id`** — the generic paginator should accept both cursor keys (currently sends only `after_id`; OpenAI would ignore it and the seen-token guard would stop pagination at page 1, which is fine up to 10,000 models but silently wrong beyond).
8. **Gemini thinking budgets are version-locked:** `thinkingBudget` 400-errors on Gemini 4; `thinkingLevel` errors on ≤2.5. Level tables live in docs, not the API.
9. **Anthropic 4.7+ rejects `thinking:{type:"enabled"}`** — effort (`output_config.effort`) replaced budgets; variant patches must be model-aware.
10. **Fireworks' inference `/models` is undocumented** and reported flaky by third parties ⚠️; the control-plane catalog is the reliable source but needs an account id (`fireworks` for the public catalog) and uses a different envelope (`models` + `nextPageToken` + `totalSize`).
11. **Groq whisper `context_window: 448`** is an audio-input figure, not comparable to text-token windows — don't aggregate it with text context lengths.
12. **DeepSeek's docs Example tab would not render**; the schema shows `api_capabilities.anthropic_messages` and the phrase "per API protocol" implies more blocks exist — [unverified].
13. **Mistral has no max-output field and no pricing** in `/v1/models`, despite having the best boolean capability map.
14. **OpenRouter routing variants (`:nitro` etc.) are valid request model ids but absent from the catalog** — a model picker built from `/models` alone under-represents valid ids.

---

## 7. Recommendations for the "Add and Scan" + "pick model → re-scan" flow

### 7.1 Add and Scan
1. **Auto-fill from name/base URL** using §4.1/§4.2 tables: adapter, auth header+scheme, extra headers (`anthropic-version`, `x-goog-api-key`), models_path, operations, streaming default. Show the inferred config to the user as editable, pre-filled — never a blank form.
2. **Unknown host ⇒ probe** (§4.3). Record every probe result as evidence (`inferred` confidence) so the UI can explain the choice.
3. **Provider-specific scan enhancements:**
   - OpenRouter: fetch with `?output_modalities=all`; optionally follow `links.details` per model for endpoint-level detail (expensive — do it at pick-model time instead).
   - xAI: fetch `/v1/models` **and** the three type catalogs; merge on `id` (type catalogs add modalities/fingerprint).
   - Fireworks: use the control-plane catalog (`/v1/accounts/fireworks/models?pageSize=200`, follow `nextPageToken`) instead of inference `/models`.
   - Together: parse top-level array (and `data` envelope for safety).
   - OpenAI/Groq/generic: scan yields ids; immediately mark capabilities unknown and surface the "configure per model" affordance.
4. **Persist raw payloads** (already done in AgentMesh) so new fields (e.g. DeepSeek's extra `api_capabilities` blocks) can be re-extracted without re-coding.

### 7.2 Pick model → re-scan details → choose variant/context
A second, per-model call is worth it exactly where the list is thin:

| Provider | Second call | What it adds |
|---|---|---|
| OpenRouter | `GET /api/v1/model/{author}/{slug}` + `GET /api/v1/models/{author}/{slug}/endpoints` | per-upstream context/output limits, per-endpoint `supported_parameters`, `supports_tool_choice`, quantization, service tiers, latency/uptime; sibling `:free`/`:batch` entries as variants; `reasoning.supported_efforts` as effort variants |
| xAI | `GET /v1/models/{id}` + `GET /v1/language-models/{id}` (or the type catalog) | modalities, fingerprint, version, aliases, effort list |
| Groq | `GET /openai/v1/models/{model}` | `max_completion_tokens` |
| Anthropic | re-list with `lifecycle[]=active` (or single page) | refreshed capabilities; limits when non-zero |
| Gemini | `GET /v1beta/models/{model}` | same resource fields, current values |
| Mistral | `GET /v1/models/{model_id}` | same card, current values |
| DeepSeek | re-list `/models` (no per-model route documented) | refreshed metadata |
| Fireworks | control-plane `GetModel` (`/v1/accounts/{id}/models/{name}`) | `serverlessModes` variants, state, deprecation |
| Together | match by `id` in `/v1/models`; optionally `/v2/supported-models?search=<name>` | kind, context, pricing; v2 modalities/capabilities/features |
| OpenAI | `GET /v1/models/{id}` — returns the same minimal object | **nothing**; context window must be admin-set |

**Variant presentation:** merge (a) reasoning-effort tiers (`reasoning_effort`/`output_config.effort`/`thinking_level` patches per adapter), (b) serving/routing variants (OpenRouter suffixes, Fireworks serverlessModes, Together id variants, xAI aliases), (c) provider-declared named variants if any appear in raw metadata. Each variant carries its param patch and the context window it implies (e.g. OpenRouter `:free` may have a smaller `context_length`).

**Context window fallback chain:** provider-reported value → per-endpoint value (OpenRouter) → "flexible" (no cap enforced by AgentMesh) → admin override. Never synthesize a number.

**Four-state mapping reminders:** Anthropic/Mistral explicit `false` ⇒ *unsupported*; OpenRouter absent `supported_parameters` entry ⇒ *unknown* (not unsupported); OpenRouter `reasoning.mandatory=false` with efforts ⇒ *conditional* (already implemented).

---

## 8. Sources

- OpenRouter live API: `https://openrouter.ai/api/v1/models` (fetched 2026-12-22, no auth), `?output_modalities=embeddings|rerank`, `/api/v1/models/count`, `/api/v1/models/google/gemini-helium-20261218/endpoints`, `/api/v1/models/openai/gpt-6.2-cyber-20261221/endpoints`; docs: openrouter.ai/docs API reference (Models API, Model Variants, Free Variant).
- OpenAI: platform.openai.com/docs/api-reference/models/list; platform.openai.com/docs/guides/reasoning.
- Google: ai.google.dev/api/models, ai.google.dev/api/models/list-models; ai.google.dev/gemini-api/docs/thinking; aistudio.google.com/api-reference/generate-content; docs.cloud.google.com Gemini thinking reference.
- Anthropic: platform.claude.com/docs/en/api/models/list; platform.claude.com/docs/en/build-with-claude/effort; platform.claude.com/docs/en/api/messages/create; platform.claude.com/docs/en/claude_api_primer; per-message effort docs.
- Groq: console.groq.com/docs/api-reference (chat, models list/retrieve).
- DeepSeek: api-docs.deepseek.com/api/list-models (EN + zh-cn).
- Mistral: docs.mistral.ai/api/endpoint/models (List Models / Retrieve Model schemas).
- xAI: docs.x.ai/developers/rest-api-reference/inference/models (list, get, language-models, image-generation-models, video-generation-models); docs.x.ai inference API (responses).
- Together: docs.together.ai (serverless models catalog, openai-compatibility, messages-api note); together-ai-preview.mintlify.app API reference (List all models); docs.together.ai/reference/dmi/supported-models-list (GET /v2/supported-models); apis.io mirror of Together OpenAPI ⚠️.
- Fireworks: docs.fireworks.ai/api-reference/list-models (GET /v1/accounts/{account_id}/models OpenAPI); docs.fireworks.ai FAQ (serverless models API); docs.fireworks.ai/tools-sdks/openai-compatibility; docs.fireworks.ai/nexus/open-models (`/v1/serverless/models`); third-party ⚠️: TanStack fireworks adapter source, terva probe.go, oh-my-pi issue #3219.
