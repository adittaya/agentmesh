# Fortune 500 Enterprise AI Providers — Model Discovery & Serving Settings

**Purpose:** Ground AgentMesh's wizard Step 5 ("Serving configuration") in what major enterprise
AI companies and model API providers *actually return* from their model catalog APIs. The profile
must serve every declared capability, modality, operation, parameter, variant and native limit —
and must explicitly say "not reported" for anything the provider does not declare instead of
inventing a value.

**Date of research:** 2026-12-23.
**Method:** Primary-source API references / OpenAPI specifications plus live unauthenticated
catalog responses where available. Confidence legend:
- ✅ **Live-verified** — fetched from the provider's API during this research.
- 📄 **Docs-verified** — quoted from the provider's official API reference / OpenAPI spec.
- ⚠️ **Third-party** — corroborating secondary source, not used as sole evidence for code.

> Key finding across all of these providers: **there is no universal model-metadata schema.**
> OpenRouter and IBM publish rich per-model records; Google Gemini and Anthropic publish a
> mid-tier record; OpenAI, NVIDIA NIM and Azure's data-plane `/openai/models` publish only an
> identifier plus a few administrative fields. A correct Step 5 must therefore be *provider
> evidence driven*, not a fixed form with guessed defaults.

---

## 1. Fortune 500 enterprise AI platforms

### 1.1 Microsoft — Azure AI Foundry / Azure OpenAI

| Item | Verified detail |
|---|---|
| Control-plane model catalog (📄) | `GET https://management.azure.com/subscriptions/{subscriptionId}/resourceGroups/{resourceGroupName}/providers/Microsoft.CognitiveServices/accounts/{accountName}/models?api-version=2025-06-01` → `AccountModelListResult.value[]` (pagination via `nextLink`). |
| Per-model fields (📄 `AccountModel`) | `name`, `format`, `version`, `publisher`, `baseModel` (`name`, `format`, `version`, `publisher`), `capabilities` (object of string flags, e.g. `{"fineTune":"true"}`), `finetuneCapabilities`, `lifecycleStatus` (`Stable`, `Preview`, `GenerallyAvailable`, `Deprecating`, `Deprecated`), `deprecation` (`inference`, `fineTune` dates), `maxCapacity`, `isDefaultVersion`, `skus[]` (`name`, `capacity`, `cost[]`, `rateLimits[]`, `deprecationDate`), `callRateLimit`. |
| Data-plane model list | `GET {endpoint}/openai/models?api-version=...` returns deployment/model identifiers; Foundry Local `GET /openai/models` returns an array of model name strings. **No per-model context window, modality or parameter declaration in the data-plane catalog.** |
| Serving parameters (📄) | `max_completion_tokens`, `max_tokens`, `temperature`, `top_p`, `reasoning_effort`, `verbosity`, `response_format`, `tools`, `parallel_tool_calls`, `stream`, `service_tier`; Responses API uses `max_output_tokens`. Feature support is documented per model in the Foundry Models capability tables, **not** returned by the model-list API. |
| **Not reported by catalog API** | Input/output token limits, modalities, capabilities beyond the `capabilities` flags, per-model sampling defaults. Do not infer them from the model name. |

*Source:* [Accounts – List Models (Azure Microsoft Foundry)](https://learn.microsoft.com/en-us/rest/api/microsoftfoundry/accountmanagement/accounts/list-models?view=rest-microsoftfoundry-accountmanagement-2025-06-01), [Azure OpenAI REST API reference](https://learn.microsoft.com/en-us/azure/foundry/openai/reference), [Foundry Models sold by Azure](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure).

### 1.2 Amazon — AWS Bedrock

| Item | Verified detail |
|---|---|
| Catalog API (📄) | `ListFoundationModels` → `GET /foundation-models` → `modelSummaries[]`. |
| Per-model fields (📄 `FoundationModelSummary`) | `modelId`, `modelArn`, `modelName`, `providerName`, `inputModalities` (`TEXT`, `IMAGE`, `EMBEDDING`), `outputModalities` (`TEXT`, `IMAGE`, `EMBEDDING`), `responseStreamingSupported` (bool), `inferenceTypesSupported` (`ON_DEMAND`, `PROVISIONED`), `customizationsSupported` (`FINE_TUNING`, `CONTINUED_PRE_TRAINING`, `DISTILLATION`), `modelLifecycle` (`status`, `startOfLifeTime`, `legacyTime`, `endOfLifeTime`, `publicExtendedAccessTime`). |
| Serving parameters (📄) | `Converse` / `ConverseStream` use `inferenceConfig` (`maxTokens`, `temperature`, `topP`, `stopSequences`), `additionalModelRequestFields` (model-specific), `toolConfig`, `guardrailConfig`; `InvokeModel` uses provider-specific JSON bodies. Exact per-model parameter lists are published in the Bedrock "Inference request parameters" docs, not in `ListFoundationModels`. |
| **Not reported by catalog API** | Context window, max output tokens, pricing, per-model parameter list. |

*Source:* [ListFoundationModels](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_ListFoundationModels.html), [FoundationModelSummary](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_FoundationModelSummary.html), [Inference request parameters and response fields](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters.html).

### 1.3 Google — Gemini API / Google Cloud Vertex AI

| Item | Verified detail |
|---|---|
| Catalog API (📄) | `GET /v1beta/models` and `GET /v1beta/models/{model}` → `models[]` (`Model` resource), `nextPageToken` / `pageSize`. Vertex AI also exposes `publishers/google/models`. |
| Per-model fields (📄 `Model`) | `name` (`models/{model}`), `baseModelId`, `version`, `displayName`, `description`, `inputTokenLimit`, `outputTokenLimit`, `supportedGenerationMethods[]` (`generateContent`, `streamGenerateContent`, `embedContent`, `countTokens`, …), `temperature`, `maxTemperature`, `topP`, `topK`, `thinking` (bool). |
| Serving parameters (📄 `generationConfig`) | `temperature`, `topP`, `topK`, `candidateCount`, `maxOutputTokens`, `stopSequences`, `responseMimeType`, `responseSchema`, `responseModalities`, `thinkingConfig` (`includeThoughts`, `thinkingBudget`, `thinkingLevel`), `speechConfig`, `imageConfig`, `mediaResolution`, `responseLogprobs`, `logprobs`; top-level `tools`, `systemInstruction`, `safetySettings`, `cachedContent`. An error is returned if `thinkingConfig` is set on a model without thinking support. |
| **Not reported by catalog API** | Modality lists (`input_modalities`/`output_modalities` are not present on the `Model` resource; they are implied only by `supportedGenerationMethods` and documented separately), pricing, tool/structured-output flags. |

*Source:* [Gemini Models API reference](https://ai.google.dev/api/models), [Generate content](https://ai.google.dev/api/generate-content).

### 1.4 IBM — watsonx.ai

| Item | Verified detail |
|---|---|
| Catalog API (📄) | `GET /ml/v1/foundation_model_specs?version=YYYY-MM-DD` → `resources[]`, `total_count`, `limit`, `first`, `next.href`; filters `modelid_*`, `provider_*`, `task_*`, `lifecycle_*`, `function_*`. |
| Per-model fields (📄 `resources[]`) | `model_id`, `label`, `provider`, `source`, `tuned_by`, `short_description`, `long_description`, `supported_languages[]`, `tasks[]` (`id`, `ratings`, `benchmarks`, `tags`), `input_tier`, `output_tier`, `min_shot_size`, `number_params`, `model_limits.max_sequence_length`, `limits.{lite,standard,...}.max_input_tokens` / `max_output_tokens` / `call_time`, `lifecycle[]` (`id`: `available`/`deprecated`/`constricted`/`withdrawn`, `start_date`, `alternative_model_ids`, `url`), `training_parameters`, `versions[]`, `tech_preview`. |
| Serving parameters (📄 `/ml/v1/text/generation`) | `decoding_method` (`greedy`/`sample`), `max_new_tokens`, `min_new_tokens`, `temperature`, `top_p`, `top_k`, `typical_p`, `repetition_penalty`, `stop_sequences`, `truncate_input_tokens`, `random_seed`. These are API request parameters, **not** per-model declarations from `foundation_model_specs`. |
| **Not reported by catalog API** | Modalities, pricing, per-model sampling parameter list. |

*Source:* [IBM watsonx.ai API reference](https://cloud.ibm.com/apidocs/watsonx-ai), [Supported foundation models in watsonx.ai](https://www.ibm.com/docs/en/watsonx/saas?topic=solutions-supported-foundation-models).

### 1.5 NVIDIA — NIM / build.nvidia.com

| Item | Verified detail |
|---|---|
| Catalog API (✅ live) | `GET https://integrate.api.nvidia.com/v1/models` → 33 models; each object has **only** `id`, `object`, `created`, `owned_by`. OpenAI-compatible, no auth required for the list. |
| Serving parameters (📄 NIM / OpenAI-compatible) | `temperature`, `top_p`, `max_tokens`, `stream`, `tools`, `tool_choice`, `frequency_penalty`, `presence_penalty`, `stop`, plus `chat_template_kwargs` for some models. |
| **Not reported by catalog API** | Context length, max output, modalities, capabilities, variants, pricing. Third-party dashboards probe limits dynamically (⚠️), which is not provider-reported metadata. |

*Source:* live `https://integrate.api.nvidia.com/v1/models` (2026-12-23), [NVIDIA NIM API catalog](https://build.nvidia.com/models).

### 1.6 Other Fortune 500 platform providers

| Company | Model API reality relevant to Step 5 |
|---|---|
| **Meta** | Llama is distributed as open weights, not a first-party model API; per-model serving metadata comes from wherever it is hosted (Azure, Bedrock, Groq, Together, etc.). Meta does not publish a commercial `/models` catalog. |
| **Oracle (OCI Generative AI)** | `ListModels` returns `ModelSummary` with `capabilities` enum (`CHAT`, `TEXT_GENERATION`, `EMBEDDINGS`, `RERANK`, `IMAGE_GENERATION`, …), `supportedFeatures`, `displayName`, `lifecycleState`; OCI also offers OpenAI-compatible endpoints. (📄 [OCI Generative AI docs](https://docs.oracle.com/en-us/iaas/Content/generative-ai/home.htm), Terraform `oci_generative_ai_model_discoveries` data source.) |
| **Salesforce, ServiceNow, Adobe, SAP, Snowflake, Databricks, Cisco, Palo Alto** | Enterprise AI products/agents and hosted model gateways built on top of the foundation-model providers above; no universal public per-model metadata API that would change AgentMesh's discovery normalizer. Their serving settings are product-specific and cannot be inferred from a `/models` listing. |

---

## 2. Leading model API providers (built-in AgentMesh catalog)

### 2.1 OpenRouter — richest live metadata (✅ live 2026-12-23, 488 models)

`GET https://openrouter.ai/api/v1/models?output_modalities=all` returns `data[]` with:
`id`, `canonical_slug`, `hugging_face_id`, `is_open_weight`, `name`, `created`, `description`,
`context_length`, `architecture` (`modality`, `input_modalities`, `output_modalities`, `tokenizer`, `instruct_type`),
`pricing` (`prompt`, `completion`, `input_cache_read`, `input_cache_write`, `overrides[]`),
`top_provider` (`context_length`, `max_completion_tokens`, `is_moderated`), `per_request_limits`,
`supported_parameters[]`, `default_parameters`, `supported_voices`, `knowledge_cutoff`,
`expiration_date`, `links`, `endpoints[]` (API paths), `reasoning` (`mandatory`, `supported_efforts`, `default_effort`, `adaptive`), and output-specific arrays like `benchmarks`.
Suffix-routed catalog siblings (`:batch`, `:free`, `:nitro`, …) are separate model IDs.

### 2.2 Anthropic (📄)

`GET /v1/models` returns `data[]` with `id`, `display_name`, `created_at`, `type`, `lifecycle`
(`active`/`deprecated`/`retired`), `line`, `max_input_tokens`, `max_tokens`,
`deprecated_at`, `retires_at`, and a rich `capabilities` object whose keys are always present:
`async_tools`, `batch`, `citations`, `code_execution`, `context_management`, `effort`
(`low`/`medium`/`high`/`xhigh`/`max` each `{supported}`), `image_input`, `pdf_input`,
`server_tools` (`web_search`, `code_execution`), `structured_outputs`, `thinking`
(`supported`, `types`: `adaptive`/`between_tools`/`disabled`/`enabled`). An explicit `false` is a
real *unsupported* declaration; `0` for `max_input_tokens`/`max_tokens` means unknown.
Messages API parameters: `max_tokens`, `temperature`, `top_p`, `top_k`, `thinking`, `tools`,
`tool_choice`, `stream`, `output_config`.

### 2.3 OpenAI (📄)

`GET /v1/models` returns `data[]` with only `id`, `created`, `object`, `owned_by`, `shutdown_date`.
**No context window, modality, capability or parameter metadata is returned.** Chat Completions
and Responses API parameters are documented per API, not per model in the catalog.

### 2.4 Mistral, Cohere, Groq, xAI, DeepSeek, Together, Fireworks

- **Mistral** (📄): `GET /v1/models` returns `data[]` with `id`, `object`, `created`, `owned_by`,
  `max_context_length`, `type` (`base`/`embedder`/`classifier`/`moderator`), `capabilities`
  (`completion_chat`, `completion_fim`, `function_calling`, `vision`, `audio`, `audio_speech`,
  `audio_transcription`, `reasoning`, `classification`, `embedding`, `moderation`, `ocr`).
- **Cohere** (📄): `GET /v1/models` returns `models[]` with `name`, `is_deprecated`, `endpoints[]`
  (`chat`, `embed`, `classify`, `summarize`, `rerank`, `rate`, `generate`), `default_endpoints[]`,
  `finetuned`, `context_length`, `tokenizer_url`, `features[]`, `sampling_defaults`
  (`temperature`, `k`, `p`, `frequency_penalty`, `presence_penalty`, `max_tokens_per_doc`).
- **Groq** (📄): `GET /openai/v1/models` returns `data[]` with `id`, `context_window`,
  `max_completion_tokens`, `owned_by`, `active`.
- **xAI** (📄): `GET /v1/models` returns `data[]` (also observed `result[]`) with `id`, `name`,
  `created`, `owned_by`, `max_context_length`, `prompt_text_token_price`,
  `completion_text_token_price` (USD cents per 100M tokens), `capabilities`
  (`reasoning_effort`, `default_reasoning_effort`).
- **DeepSeek** (📄): `/models` returns `data[]` with `id`, `max_context_length`, `effort`
  (`supported_levels`, `default_level`).
- **Together** (📄): `/v1/models` returns a bare JSON array with `id`, `context_length`,
  `pricing`, `capabilities`.
- **Fireworks** (📄): `/inference/v1/models` returns `models[]` with `id`, `context_length`,
  `max_output_tokens` / deployment metadata where configured.

---

## 3. Implementation rules derived from this research

1. **Serve all declared fields by default** (`mode="provider_all"`): every capability (including
   `conditional` and explicit `unsupported` evidence), input/output modality, API operation,
   parameter (including sampling defaults), listed variant, reasoning setting, native context and
   output limit, pricing and lifecycle, plus a verbatim copy of the raw provider payload.
2. **Never invent unreported values.** For OpenAI/NVIDIA, Step 5 must state that context window,
   modalities, capabilities and parameters are *not reported by the provider*, while still serving
   all protocol-level operations the gateway supports for that adapter.
3. **Use case is a label, never a serving restriction.** A "General chat" tag must not disable
   vision, tools or image generation that the provider declared.
4. **RPM/RPD belong to the (credential, model) quota page**, not the profile. Provider-advertised
   `callRateLimit` / `rateLimits` are informational metadata only and are never copied into quota.
5. **Preserve unknown/future fields** from the provider payload verbatim so a new provider field
   appears automatically without a schema migration.

---

## 4. Official documentation enrichment (`app/ai/provider_docs.py`)

Live `/models` responses are authoritative and always preserved verbatim in
`AIModel.metadata_json`. Where an official provider documentation page publishes
details the API omits, curated specs keyed by `(provider_key, provider_model_id)`
fill only the missing fields with `provider_docs` evidence and source URLs; live
API declarations always outrank documentation on conflict, and administrator
overrides remain final.

Verified Gemini 4 specs (2026-12-23) include:

* **Thinking levels** from `https://ai.google.dev/gemini-api/docs/thinking`
  (16-model table): `gemini-helium` defaults to `high` with
  `minimal, low, medium, high, xhigh`; `gemini-4-hydrogen` and `gemini-4-neon`
  default to `high` with `low, medium, high, xhigh`; `gemini-4-carbon` defaults
  to `medium` with `low, medium, high`. Effort is **request configuration**
  (`generationConfig.thinkingConfig.thinkingLevel` uppercase enum on
  `generateContent`, `generation_config.thinking_level` on Interactions API),
  never a separate model ID or API key. Every level is exposed as a selectable
  variant whose parameter patch the Gemini adapter forwards natively.
* **Modalities & capabilities** from the official model pages: inputs Text,
  Image, Video, Audio and Documents (PDF, Office, OpenDocument); Text output;
  explicit `not-supported` entries for Audio generation, Image generation and
  Live API — stored as four-state `unsupported` with `provider_docs` evidence.
* **Limits**: unified 1,048,576-token context, 65,536 default synchronous
  output, long decode up to 1,048,576 tokens with `background=True` or SDK
  continuation.
* **Pricing tiers** (USD / 1M tokens) from `https://ai.google.dev/gemini-api/docs/pricing`:
  Standard $1.50 / $7.50 (cache $0.075), Batch & Flex $0.75 / $3.75
  (cache $0.0375), Priority $2.70 / $13.50 (cache $0.135) for Helium and
  Hydrogen; plus consumption options, lifecycle, model cards, guardrails and
  request constraints.
