"""Universal, multi-protocol AI gateway.

This is the platform's own front door: external applications point any AI
client, SDK, or CLI (OpenAI SDK, Codex CLI, Claude Code, OpenCode, native
Gemini clients) at ``{platform base URL}`` and use OpenAI Chat Completions,
OpenAI Responses, Anthropic Messages, or Gemini Native protocols. The gateway
translates the request and routes it to the best available upstream provider
account — choosing among the provider's keys by their configured per-model
RPM/RPD quota, so one exhausted account never blocks another.

Design notes:

* **Universal protocol support.** Incoming routes are accepted with or without
  a ``/v1`` prefix. Path normalization collapses duplicate ``/v1/v1/`` segments
  and strips trailing slashes before routing.
* **The platform imposes no artificial RPM/RPD limits.** The only quota
  enforced here is the administrator's own per-(account, model) configuration;
  everything else is unlimited. Security comes from the platform API key.
* **Model-centric routing.** Unlike the MCP instances (which are endpoint
  scoped), a gateway request names a model directly. The gateway resolves it to
  catalog model(s), then selects an account with quota and calls the provider,
  reusing the same credential-selection, quota-reservation and health machinery
  the MCP routing uses.
* **Golden rule.** If the real provider accepts a valid request, AgentMesh
  must not reject, restrict, or unnecessarily rewrite it. Unknown fields ride
  in ``options`` and the upstream provider remains the source of truth.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, AsyncIterator, Callable
from datetime import timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi import Path as FastPath
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import anthropic_compat, catalog, context_lifecycle, conversation, limits, quota
from app.ai.adapters import (
    ChatStream,
    ProviderCallError,
    call_provider,
    call_raw_messages,
    iter_chat_sse,
    open_chat_stream,
    open_raw_messages_stream,
)
from app.ai.context_lifecycle import (
    build_context_from_history,
    persist_activity,
    persist_prompt,
    retrieve_history_segment,
)
from app.ai.models import AIGatewayAffinity, AIModel
from app.ai.protocols import (
    gemini_native_from_internal,
    gemini_native_to_internal,
    openai_responses_from_internal,
    openai_responses_sse_events,
    openai_responses_to_internal,
)
from app.ai.routing import (
    CREDENTIAL_ROTATIONS,
    RoutingError,
    apply_quota_state,
    is_credential_available,
    mark_success,
    select_credential,
)
from app.database import get_db
from app.models import as_utc, utcnow
from app.project_context import get_project_id
from app.security import decrypt_secret, require_api_scope

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["AI Gateway"], dependencies=[Depends(require_api_scope("ai_gateway"))])
profile_router = APIRouter(tags=["AI Gateway"])
DbDep = Annotated[AsyncSession, Depends(get_db)]

GATEWAY_TIMEOUT = 90.0
MAX_KEYS_PER_MODEL = 10
CREDENTIAL_ROTATION = "round_robin"

# TTL cache for model lists (5 minutes). Reduces database hits on the hot
# /v1/models and /p/{project}/{slug}/v1/models endpoints.
_model_list_cache: dict[str, tuple[float, Any]] = {}
_MODEL_LIST_TTL = 300.0


def _cache_get(key: str) -> Any | None:
    entry = _model_list_cache.get(key)
    if entry is None:
        return None
    expiry, value = entry
    if time.monotonic() > expiry:
        _model_list_cache.pop(key, None)
        return None
    return value


def _cache_set(key: str, value: Any) -> None:
    _model_list_cache[key] = (time.monotonic() + _MODEL_LIST_TTL, value)


def clear_model_cache() -> None:
    """Clear all cached model lists. Call after model create/update/delete."""
    _model_list_cache.clear()


class GatewayError(Exception):
    """An error rendered in the OpenAI error envelope."""

    def __init__(
        self,
        status: int,
        message: str,
        type_: str,
        code: str = "",
        *,
        retry_after_ms: int | float | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.type = type_
        self.code = code or type_
        self.retry_after_ms = (
            max(0, int(retry_after_ms)) if retry_after_ms is not None else None
        )


def _error_response(exc: GatewayError) -> JSONResponse:
    headers: dict[str, str] = {}
    if exc.retry_after_ms is not None:
        headers["Retry-After"] = str(max(1, (exc.retry_after_ms + 999) // 1000))
    return JSONResponse(
        status_code=exc.status,
        content={"error": {"message": exc.message, "type": exc.type, "code": exc.code}},
        headers=headers or None,
    )


def _map_usage(usage: Any) -> dict[str, int]:
    """Best-effort mapping of provider usage onto OpenAI's token counts."""
    if not isinstance(usage, dict):
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    prompt = (
        usage.get("prompt_tokens")
        or usage.get("input_tokens")
        or usage.get("promptTokenCount")
        or 0
    )
    completion = (
        usage.get("completion_tokens")
        or usage.get("output_tokens")
        or usage.get("candidatesTokenCount")
        or 0
    )
    total = usage.get("total_tokens") or usage.get("totalTokenCount") or (int(prompt) + int(completion))
    return {
        "prompt_tokens": int(prompt or 0),
        "completion_tokens": int(completion or 0),
        "total_tokens": int(total or 0),
    }


async def _resolve_models(db: AsyncSession, model_id: str) -> list[AIModel]:
    """Resolve a requested model id to catalog model(s).

    Matches the provider model id first (what the model card shows), then the
    display name. Enabled models are preferred; a model that exists only in a
    disabled state raises a clear error rather than a silent 404.
    """

    wanted = (model_id or "").strip()
    if not wanted:
        raise GatewayError(400, "The 'model' field is required.", "invalid_request_error", "missing_model")
    all_models = await catalog.list_models(db)
    exact = [m for m in all_models if m.provider_model_id == wanted]
    matches = exact or [m for m in all_models if (m.display_name or "").strip() == wanted]
    if not matches:
        raise GatewayError(404, f"The model '{wanted}' does not exist.", "invalid_request_error", "model_not_found")
    enabled = [m for m in matches if m.enabled]
    if not enabled:
        raise GatewayError(400, f"The model '{wanted}' is disabled.", "invalid_request_error", "model_disabled")
    return enabled


_GATEWAY_STRUCTURAL_KEYS: frozenset[str] = frozenset(
    {"messages", "model", "stream", "tools", "extra_body"}
)


def _build_payload(body: dict[str, Any]) -> dict[str, Any]:
    """Translate an OpenAI chat request into the internal provider payload.

    Every non-structural request field (including unknown or future provider
    fields) is forwarded as an option so the provider decides validity;
    ``extra_body`` is merged over the top-level fields. None values are skipped.
    Discovery metadata and serving config are informational only and never
    validate or restrict request fields.
    """
    options: dict[str, Any] = {
        key: value
        for key, value in body.items()
        if key not in _GATEWAY_STRUCTURAL_KEYS and value is not None
    }
    extra = body.get("extra_body")
    if isinstance(extra, dict):
        for key, value in extra.items():
            if value is not None:
                options[key] = value
    return {
        "messages": body.get("messages") or [],
        "prompt": "",
        "options": options,
        "stream": False,
        "tools": body.get("tools") or [],
    }


def _completion_payload(body: dict[str, Any]) -> dict[str, Any]:
    """Translate an OpenAI completions request into the internal provider payload.

    Mirrors :func:`_build_payload`, but the user ``prompt`` (a string or token
    array) is carried as the payload ``prompt`` instead of ``messages`` so
    plain text-completion models are served unchanged.
    """
    options: dict[str, Any] = {
        key: value
        for key, value in body.items()
        if key not in _GATEWAY_STRUCTURAL_KEYS and key != "prompt" and value is not None
    }
    extra = body.get("extra_body")
    if isinstance(extra, dict):
        for key, value in extra.items():
            if key != "prompt" and value is not None:
                options[key] = value
    return {
        "messages": [],
        "prompt": str(body.get("prompt") or ""),
        "options": options,
        "stream": False,
        "tools": [],
    }


_Invoke = Callable[..., Awaitable[Any]]


def _log_event(event: str, **fields: Any) -> None:
    """One structured JSON log line (mirrors the Worker gateway_* events).

    Fields are operational metadata only — never secrets, signatures, or
    prompt contents. Logging must never break or slow the request path.
    """
    try:
        logger.info(json.dumps({"event": event, **fields}, default=str))
    except Exception:
        pass


def _cred_ref(credential: Any) -> str:
    return str(getattr(credential, "id", "") or "")[:8]


def _session_header(request: Any) -> str:
    """Stable per-conversation session identity sent by coding clients
    (OpenCode sends x-opencode-session on inference requests)."""
    try:
        headers = request.headers
    except Exception:
        return ""
    for name in ("x-opencode-session", "x-session-id", "x-session-affinity"):
        value = str(headers.get(name) or "").strip()
        if value:
            return value[:256]
    return ""


async def _earliest_quota_recovery_seconds(
    db: AsyncSession,
    candidates: list[AIModel],
    est_tokens: int,
) -> float | None:
    """Seconds until the earliest eligible key regains headroom on every limit.

    Fail-fast companion to the Gateway Worker: this never sleeps. Each quota
    row is checked across RPM, RPD and TPM together; a key only counts as
    available when all its configured windows have headroom. Otherwise the
    row's recovery time is the maximum wait across its blocked windows, and
    the caller receives the minimum across rows.

    Returns None when no calculable quota window exists.
    """
    if not candidates:
        return None

    now = utcnow()
    earliest: float | None = None
    minute = timedelta(seconds=limits.MINUTE_SECONDS)
    day = timedelta(days=1)

    for model in candidates:
        spec = await catalog.resolve_provider(db, model.provider_key)
        if spec is None:
            continue
        try:
            rows = await limits.list_quota_rows(db, model.provider_key, model.id)
        except Exception:
            continue
        for row in rows:
            if row.advisory or not row.enabled:
                continue
            row_wait = 0.0

            rpm_limit = limits.effective_rpm_limit(row)
            if rpm_limit is not None and not limits.minute_window_expired(row, now):
                if (row.rpm_usage or 0) >= rpm_limit:
                    start = limits._as_utc(row.rpm_window_start)
                    wait = (
                        (start + minute - now).total_seconds()
                        if start is not None
                        else float(limits.MINUTE_SECONDS)
                    )
                    row_wait = max(row_wait, wait)

            if row.rpd_limit is not None and not limits.day_window_expired(row, now):
                if (row.rpd_usage or 0) >= row.rpd_limit:
                    start = limits._as_utc(row.rpd_window_start)
                    wait = (
                        (start + day - now).total_seconds()
                        if start is not None
                        else float(24 * 3600)
                    )
                    row_wait = max(row_wait, wait)

            eff_tpm = limits.effective_tpm_limit(row)
            if eff_tpm is not None and not limits.tpm_window_expired(row, now):
                remaining = eff_tpm - (row.tpm_usage or 0) - (row.tpm_reserved or 0)
                if remaining < est_tokens:
                    start = limits._as_utc(row.tpm_window_start)
                    wait = (
                        (start + minute - now).total_seconds()
                        if start is not None
                        else float(limits.MINUTE_SECONDS)
                    )
                    row_wait = max(row_wait, wait)

            if row_wait <= 0:
                return 0.0
            if earliest is None or row_wait < earliest:
                earliest = row_wait
    return earliest

async def _route_and_call(
    db: AsyncSession,
    candidates: list[AIModel],
    payload: dict[str, Any],
    *,
    allow_profile_fallback: bool = True,
    profile: dict[str, Any] | None = None,
    _invoke: _Invoke | None = None,
    extra_headers: dict[str, str] | None = None,
    preserve_upstream_status: bool = False,
    affinity_session: str | None = "",
    _compacted: bool = False,
    est_tokens: int | None = None,
) -> tuple[Any, AIModel]:
    """Pick an account with quota for each candidate model and call the provider.

    A profile's API credential, rotation mode and base URL override are honoured
    here so the control plane and the OpenAI-compatible gateway agree. A pinned
    credential is a preference, not a trap: if it is unavailable or the provider
    rejects it, rotation moves on to the provider's key pool.

    Returns the (response, model) that served the request. Raises a
    :class:`GatewayError` when every candidate is exhausted or unreachable.

    Context lifecycle: admission is context-aware. If all keys currently lack
    quota headroom but the request could fit within a fresh project's TPM
    ceiling, wait for rolling-window recovery instead of compacting history.
    Compact only when the request fundamentally cannot fit within any
    project's per-project TPM ceiling or the model context window.
    """

    if est_tokens is None:
        est_tokens = limits.estimate_tokens(payload)

    # ── Persistent generation tracking (disabled for now — generation_id
    # not yet wired into handlers) ──────────────────────────────────────
    _generation_row = None

    quota_blocked = False
    last_provider_error: GatewayError | None = None
    last_category: str | None = None
    overload_retries = 2
    fallback_loaded = False
    pinned_credential_id = str(profile.get("credential_id") or "") if profile else ""
    rotation = str(profile.get("credential_rotation") or CREDENTIAL_ROTATION) if profile else CREDENTIAL_ROTATION
    if rotation not in CREDENTIAL_ROTATIONS:
        rotation = CREDENTIAL_ROTATION
    profile_base_url = str(profile.get("base_url_override") or "").rstrip("/") if profile else ""
    _started_at = time.monotonic()
    _attempts_total = 0
    _quota_rejections = 0
    _quota_wait_ms = 0.0
    _last_quota_reason = ""
    _last_upstream_ms: int | None = None

    def _fail_event(outcome: str, code: str | None) -> None:
        _log_event(
            "gateway_request_failed",
            outcome=outcome, code=code,
            models=[m.provider_model_id for m in candidates],
            estimated_tokens=est_tokens,
            attempts_total=_attempts_total,
            quota_rejections=_quota_rejections,
            quota_rejection_reason=_last_quota_reason or None,
            quota_wait_ms=int(_quota_wait_ms),
            execute_ms=int((time.monotonic() - _started_at) * 1000),
        )

    # Context lifecycle: check budget BEFORE trying keys.
    if not _compacted and candidates:
        _tpm_hint = await limits.model_tpm_hint(db, candidates[0].provider_model_id)
        _ctx_headroom = None
        if candidates[0].context_window:
            _max_out = candidates[0].max_output_tokens or 0
            _ctx_headroom = (
                candidates[0].context_window - _max_out
                if candidates[0].context_window > _max_out
                else candidates[0].context_window
            )
        _budget_vals = [v for v in (_tpm_hint, _ctx_headroom) if v is not None]
        _budget = min(_budget_vals) if _budget_vals else None

        if _budget is not None and est_tokens > _budget:
            compacted, after, stats = context_lifecycle.compact_messages(
                payload.get("messages") or [], payload.get("tools"), _budget
            )
            if compacted is not None and after < est_tokens:
                logger.info(
                    "context compacted (preflight) model=%s before=%s after=%s dropped=%s",
                    candidates[0].provider_model_id if candidates else "unknown",
                    est_tokens, after, stats["dropped"],
                )
                await context_lifecycle.persist_checkpoint(
                    db,
                    conv_key=context_lifecycle.conversation_key(payload.get("messages") or []),
                    model=candidates[0],
                    tokens_before=est_tokens,
                    tokens_after=after,
                    digest=str(stats.get("digest") or ""),
                )
                return await _route_and_call(
                    db, candidates, {**payload, "messages": compacted},
                    allow_profile_fallback=allow_profile_fallback,
                    profile=profile, _invoke=_invoke, extra_headers=extra_headers,
                    preserve_upstream_status=preserve_upstream_status,
                    affinity_session=affinity_session,
                    _compacted=True,
                    est_tokens=after,
                )
            # Compaction refused (minimal form won't fit either) — no key
            # can serve an oversized request. Reject pre-flight with 413.
            _fail_event("oversized", "context_too_large_for_quota")
            raise GatewayError(
                413,
                f"Request input is approximately {est_tokens} tokens, exceeding the per-project TPM limit for this model. Start a new session or shrink the context.",
                "invalid_request_error",
                "context_too_large_for_quota",
            )

    saw_non_oversized = False
    for model in candidates:
        spec = await catalog.resolve_provider(db, model.provider_key)
        if spec is None:
            continue
        base_url = profile_base_url or (await catalog.effective_urls(db, model.provider_key))[0]
        eff_payload = payload
        model_est = est_tokens
        # Carry serving-model capabilities into the Gemini adapter so
        # thinking defaults (MEDIUM + thought summaries) are capability-
        # driven on every handler using this path (chat/anthropic/native),
        # matching routing.py. Internal key only; stripped before any
        # upstream body is built.
        if model.provider_key == "gemini":
            _caps = catalog.loads(getattr(model, "capabilities_json", "[]") or "[]", [])
            if _caps:
                eff_payload = {**eff_payload, "_gemini_capabilities": _caps}
        # Conversation affinity (preference, never a hard pin): resolve the
        # Postgres binding for this session+model. Presence of a row only
        # orders selection ahead of the pool; quota reservation still gates
        # it below, and any failure falls back + rebinds on success.
        affinity_key = ""
        affinity_row = None
        affinity_cred_id = ""
        if affinity_session:
            # Explicit session identity only: header-less clients keep the
            # legacy rotation semantics exactly (no fingerprint binding).
            _raw_session = affinity_session
            _scope = "|".join([
                catalog.get_project_id(db),
                str((profile or {}).get("id") or "shared"),
                str(model.provider_key or ""),
                str(model.id),
                _raw_session,
            ])
            affinity_key = hashlib.sha256(_scope.encode()).hexdigest()
            try:
                affinity_row = await db.scalar(
                    select(AIGatewayAffinity).where(
                        AIGatewayAffinity.project_id == catalog.get_project_id(db),
                        AIGatewayAffinity.session_key == affinity_key,
                    )
                )
                if affinity_row is not None and as_utc(affinity_row.expires_at) <= utcnow():
                    affinity_row = None
                elif affinity_row is not None:
                    affinity_cred_id = affinity_row.credential_id
            except Exception:
                await db.rollback()
                affinity_row = None
                affinity_cred_id = ""
        saw_non_oversized = True
        tried: set[str] = set()
        for _ in range(MAX_KEYS_PER_MODEL):
            credential = None
            affinity_hit = False
            _aff_outcome = None
            if pinned_credential_id and pinned_credential_id not in tried:
                pinned = await catalog.get_credential(db, pinned_credential_id)
                if pinned is not None and pinned.provider_key == model.provider_key and is_credential_available(pinned):
                    credential = pinned
                    credential.last_used_at = utcnow()
                    credential.request_count += 1
                    await db.commit()
                else:
                    # A pinned key that cannot serve this provider is skipped
                    # once; do not re-check it on every rotation round.
                    tried.add(pinned_credential_id)
            if credential is None and affinity_cred_id and affinity_cred_id not in tried:
                _aff_cred = await catalog.get_credential(db, affinity_cred_id)
                if (
                    _aff_cred is not None
                    and _aff_cred.provider_key == model.provider_key
                    and is_credential_available(_aff_cred)
                ):
                    credential = _aff_cred
                    affinity_hit = True
                    credential.last_used_at = utcnow()
                    credential.request_count += 1
                    await db.commit()
            if credential is None:
                try:
                    credential = await select_credential(
                        db,
                        model.provider_key,
                        rotation,
                        exclude=tried,
                        model_id=model.id,
                    )
                except RoutingError as exc:
                    _log_event(
                        "gateway_selection",
                        model=model.provider_model_id, provider=model.provider_key,
                        reason="no_eligible_credential", code=exc.code,
                        tried=len(tried), pinned=bool(pinned_credential_id),
                    )
                    # No eligible key for this provider — all keys are in
                    # cooldown, invalid, or already tried. Preserve the reason
                    # so the final error is diagnostic rather than generic.
                    last_provider_error = GatewayError(
                        503,
                        f"No eligible API key for provider '{model.provider_key}': {exc.message}",
                        "upstream_error",
                        "credential_unavailable",
                    )
                    break  # no more eligible keys for this provider
            tried.add(credential.id)
            _quota_started = time.monotonic()
            reserved = False
            reason = ""
            wait_rounds = 0
            wait_budget_seconds = 65.0
            while True:
                reserved, reason = await limits.reserve_quota(
                    db, credential.id, model.id, estimated_tokens=model_est
                )
                if reserved:
                    break
                quota_blocked = True
                _quota_rejections += 1
                _last_quota_reason = reason
                if reason not in ("rpm", "tpm", "concurrency"):
                    break
                wait_for = await limits.quota_retry_after_seconds(
                    db, credential.id, model.id, reason
                )
                wait_for = min(max(float(wait_for), 0.05), wait_budget_seconds)
                if wait_for > wait_budget_seconds:
                    break
                wait_rounds += 1
                if wait_rounds > 4:
                    break
                before_wait = time.monotonic()
                await asyncio.sleep(wait_for)
                _quota_wait_ms += (time.monotonic() - before_wait) * 1000
                if (
                    time.monotonic() - before_wait < min(wait_for, 0.05)
                    and wait_for > 0.05
                ):
                    # Sleep was stubbed (tests) or did not actually elapse.
                    break
            _quota_wait_ms += 0 if reserved else (time.monotonic() - _quota_started) * 1000
            if not reserved:
                if reason in ("rpd", "disabled"):
                    continue  # successful RPD budget exhausted -> rotate key
                # RPM/TPM/concurrency: never rotate; surface a retryable 429.
                _recovery_seconds = await _earliest_quota_recovery_seconds(
                    db, [model], model_est
                )
                _retry_after_ms = int(max(1.0, _recovery_seconds or wait_budget_seconds) * 1000)
                _log_event(
                    "gateway_quota_blocked",
                    models=[model.provider_model_id],
                    estimated_tokens=model_est,
                    quota_rejections=_quota_rejections,
                    quota_rejection_reason=_last_quota_reason or None,
                    retry_after_ms=_retry_after_ms,
                )
                raise GatewayError(
                    429,
                    f"API key reached its {reason.upper()} limit for this model; retry after the window resets.",
                    "rate_limit_error",
                    "quota_exhausted",
                    retry_after_ms=_retry_after_ms,
                )
            response = None
            next_model = False
            rotate_key = False
            # Transient traffic errors and provider RPM/TPM throttles retry on
            # the same key. Only provider RPD/daily exhaustion rotates keys.
            attempts_here = max(overload_retries + 1, 4)
            for attempt in range(attempts_here):
                _attempt_started = time.monotonic()
                _attempts_total += 1
                try:
                    invoke = _invoke or call_provider
                    kwargs: dict[str, Any] = {"base_url": base_url, "timeout": GATEWAY_TIMEOUT}
                    if _invoke is not None and extra_headers:
                        kwargs["extra_headers"] = extra_headers
                    response = await invoke(
                        spec,
                        decrypt_secret(credential.secret_encrypted),
                        model.provider_model_id,
                        "chat",
                        eff_payload,
                        **kwargs,
                    )
                    _last_upstream_ms = int((time.monotonic() - _attempt_started) * 1000)
                    _actual = limits.usage_total_tokens(getattr(response, "usage", None))
                    _log_event(
                        "gateway_attempt",
                        model=model.provider_model_id, provider=model.provider_key,
                        credential_ref=_cred_ref(credential), via="primary",
                        attempt=attempt + 1, outcome="success",
                        duration_ms=_last_upstream_ms,
                        actual_tokens=_actual,
                        tokens_source="provider" if _actual is not None else "estimate",
                    )
                    break
                except ProviderCallError as exc:
                    decision = quota.classify_error(exc)
                    await apply_quota_state(
                        db, credential, decision, exc,
                        instance_id=None, model_id=model.id,
                    )
                    status = exc.status_code if preserve_upstream_status and exc.status_code else 502
                    last_provider_error = GatewayError(status, exc.message, "upstream_error", exc.code)
                    last_category = decision.category
                    _log_event(
                        "gateway_attempt",
                        model=model.provider_model_id, provider=model.provider_key,
                        credential_ref=_cred_ref(credential), via="primary",
                        attempt=attempt + 1, outcome="failed",
                        category=str(decision.category), code=exc.code,
                        status=exc.status_code, rotate=bool(decision.rotate),
                        retryable=bool(decision.retryable),
                        duration_ms=int((time.monotonic() - _attempt_started) * 1000),
                    )
                    if decision.category == quota.PERMANENT:
                        await limits.reconcile_quota(
                            db, credential.id, model.id,
                            reserved_tokens=model_est, actual_tokens=None,
                            release_concurrency=True, succeeded=False,
                            rate_limited=False,
                        )
                        _fail_event("upstream_error", last_provider_error.code)
                        raise last_provider_error
                    if decision.scope == "account":
                        next_model = True
                        break
                    if decision.rotate:
                        # Explicit rotation trigger (provider daily/RPD
                        # exhaustion or invalid key): park and rotate key.
                        rotate_key = True
                        break
                    if not quota.is_safe_to_repeat("chat"):
                        next_model = True
                        break
                    # RPM/TPM throttles and temporary traffic/overload/server/
                    # timeout/network errors wait on the SAME key, never rotate.
                    if attempt + 1 >= attempts_here:
                        next_model = True
                        if decision.category == quota.OVERLOAD and allow_profile_fallback and not fallback_loaded:
                            fallback_loaded = True
                            present = {item.id for item in candidates}
                            profiles = await catalog.list_profiles(db)
                            initial_model_ids = {item.id for item in candidates}
                            roots = {
                                str(profile["id"])
                                for profile in profiles
                                if profile.get("model_id") in initial_model_ids
                            }
                            family_ids = await catalog.profile_family_ids(db, roots)
                            for profile in profiles:
                                alternative_id = str(profile.get("model_id") or "")
                                alternative = await catalog.get_model(db, alternative_id)
                                if (
                                    profile.get("enabled")
                                    and profile.get("id") in family_ids
                                    and alternative is not None
                                    and alternative.enabled
                                    and alternative.id not in present
                                    and "chat" in set(catalog.loads(alternative.capabilities_json, []))
                                ):
                                    candidates.append(alternative)
                                    present.add(alternative.id)
                        break
                    if decision.category in (quota.RPM, quota.TPM) and exc.retry_after:
                        delay = min(max(float(exc.retry_after), 0.05), 60.0)
                    else:
                        delay = min(0.2 * (attempt + 1), 5.0)
                    await asyncio.sleep(delay)
                    continue
            if next_model or rotate_key or response is None:
                await limits.reconcile_quota(
                    db, credential.id, model.id,
                    reserved_tokens=model_est, actual_tokens=None,
                    release_concurrency=True, succeeded=False,
                    rate_limited=last_category in (quota.RPM, quota.TPM, quota.DAILY, quota.MONTHLY),
                )
                if next_model:
                    break
                if rotate_key:
                    # Explicit rotation trigger (RPD/daily exhaustion or
                    # invalid key): select the next key in the pool.
                    continue
                # Same-key retries exhausted without rotation: surface error
                # rather than trying another key.
                if last_provider_error is not None:
                    _fail_event("upstream_error", last_provider_error.code)
                    raise last_provider_error
                continue
            await mark_success(db, credential)
            if affinity_key and _aff_outcome == "rebound":
                response.affinity_rebound = True
            _actual_tokens = limits.usage_total_tokens(getattr(response, "usage", None))
            _resp_headers = getattr(response, "response_headers", None)
            if not _resp_headers and getattr(response, "response", None) is not None:
                try:
                    _resp_headers = dict(response.response.headers)
                except Exception:
                    _resp_headers = None
            await limits.reconcile_quota(
                db, credential.id, model.id,
                reserved_tokens=model_est,
                actual_tokens=_actual_tokens,
                release_concurrency=True,
                response_headers=_resp_headers or None,
                succeeded=True,
                rate_limited=False,
                provider_key=model.provider_key,
            )
            if affinity_key:
                try:
                    _now = utcnow()
                    _expires = _now + timedelta(minutes=30)
                    if affinity_row is None:
                        db.add(AIGatewayAffinity(
                            project_id=catalog.get_project_id(db),
                            session_key=affinity_key,
                            provider_key=model.provider_key,
                            model_id=str(model.id),
                            credential_id=credential.id,
                            expires_at=_expires,
                            created_at=_now,
                            updated_at=_now,
                        ))
                        _aff_outcome = "bound"
                    elif affinity_row.credential_id != credential.id:
                        _aff_prev_ref = str(affinity_row.credential_id or "")[:8]
                        affinity_row.credential_id = credential.id
                        affinity_row.expires_at = _expires
                        affinity_row.updated_at = _now
                        _aff_outcome = "rebound"
                    else:
                        affinity_row.expires_at = _expires
                        affinity_row.updated_at = _now
                        _aff_outcome = "hit"
                    await db.commit()
                    if _aff_outcome != "hit":
                        _log_event(
                            "gateway_affinity",
                            outcome=_aff_outcome,
                            reason=(
                                "quota_fallback"
                                if _aff_outcome == "rebound" and (
                                    _quota_rejections > 0
                                    or last_category in (quota.RPM, quota.TPM, quota.DAILY, quota.MONTHLY, quota.CREDITS)
                                )
                                else "health_fallback" if _aff_outcome == "rebound" else "initial_binding"
                            ),
                            model=model.provider_model_id, provider=model.provider_key,
                            credential_ref=_cred_ref(credential),
                            previous_ref=_aff_prev_ref if _aff_outcome == "rebound" else None,
                            session_key_ref=affinity_key[:12],
                        )
                except Exception:
                    await db.rollback()
            _log_event(
                "gateway_timing",
                model=model.provider_model_id, provider=model.provider_key,
                estimated_tokens=model_est, actual_tokens=_actual_tokens,
                tokens_source="provider" if _actual_tokens is not None else "estimate",
                execute_ms=int((time.monotonic() - _started_at) * 1000),
                upstream_ms=_last_upstream_ms,
                quota_wait_ms=int(_quota_wait_ms),
                quota_rejections=_quota_rejections,
                quota_rejection_reason=_last_quota_reason or None,
                attempts_total=_attempts_total,
                affinity_hit=affinity_hit,
                hedged=False, outcome="success",
            )
            return response, model

    # All candidates exhausted without a successful response.
    # Fail-fast (parity with the Gateway Worker): never sleep server-side.
    # When quota is the blocker, return 429 immediately with Retry-After
    # computed from the earliest TPM window reset so the client controls
    # retry timing.
    if candidates and quota_blocked:
        _recovery_seconds = await _earliest_quota_recovery_seconds(
            db, candidates, est_tokens
        )
        _retry_after_ms = int(max(1.0, _recovery_seconds or 30.0) * 1000)
        _log_event(
            "gateway_quota_blocked",
            models=[m.provider_model_id for m in candidates],
            estimated_tokens=est_tokens,
            quota_rejections=_quota_rejections,
            quota_rejection_reason=_last_quota_reason or None,
            retry_after_ms=_retry_after_ms,
            fail_fast=True,
        )
        raise GatewayError(
            429,
            "All available accounts have reached their quota for this model. "
            f"Retry in {max(1, (_retry_after_ms + 999) // 1000)}s.",
            "rate_limit_error",
            "quota_exhausted",
            retry_after_ms=_retry_after_ms,
        )

    if candidates and not saw_non_oversized:
        _fail_event("oversized", "context_too_large_for_quota")
        raise GatewayError(
            413,
            f"Request input is approximately {est_tokens} tokens, exceeding the per-project TPM limit for this model. Start a new session or shrink the context.",
            "invalid_request_error",
            "context_too_large_for_quota",
        )
    if quota_blocked:
        _fail_event("quota_exhausted", "quota_exhausted")
        raise GatewayError(
            429,
            "All available accounts have reached their configured RPM/RPD limit for this model.",
            "rate_limit_error",
            "quota_exhausted",
        )
    if last_category in (quota.RPM, quota.TPM, quota.DAILY, quota.MONTHLY, quota.CREDITS):
        _fail_event("quota_exhausted", "quota_exhausted")
        raise GatewayError(
            429,
            f"All available accounts have reached their {last_category} limit for this model. Please retry shortly.",
            "rate_limit_error",
            "quota_exhausted",
        )
    if last_provider_error is not None:
        _fail_event("upstream_error", last_provider_error.code)
        raise last_provider_error
    _fail_event("no_capacity", "no_capacity")
    raise GatewayError(
        503,
        "No upstream account is available for this model: no eligible credentials "
        "(all keys in cooldown, invalid, or exhausted).",
        "server_error",
        "no_capacity",
    )


def _chat_completion_response(requested_model: str, response: Any, served: AIModel) -> dict[str, Any]:
    """Build a non-streaming OpenAI chat completion response from a provider response."""
    message: dict[str, Any] = {"role": "assistant", "content": response.text or ""}
    calls = getattr(response, "tool_calls", None) or []
    if calls:
        message["tool_calls"] = [
            {
                "id": str(call.get("id") or f"call_{uuid.uuid4().hex[:16]}"),
                "type": "function",
                "function": {
                    "name": str(fn.get("name") or ""),
                    "arguments": str(
                        fn.get("arguments")
                        if fn.get("arguments") is not None
                        else json.dumps(fn.get("args") or {})
                    ),
                },
                **(
                    {"thought_signature": call["thought_signature"]}
                    if call.get("thought_signature")
                    else {}
                ),
            }
            for call in calls
            if isinstance(call, dict)
            for fn in [call.get("function") if isinstance(call.get("function"), dict) else call]
        ]
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": requested_model or served.provider_model_id,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if calls else "stop",
            }
        ],
        "usage": _map_usage(getattr(response, "usage", None)),
    }


def _text_completion_response(requested_model: str, response: Any, served: AIModel) -> dict[str, Any]:
    """Build a non-streaming OpenAI text completion response from a provider response."""
    return {
        "id": f"cmpl-{uuid.uuid4().hex}",
        "object": "text_completion",
        "created": int(time.time()),
        "model": requested_model or served.provider_model_id,
        "choices": [
            {
                "index": 0,
                "text": response.text or "",
                "finish_reason": "stop",
            }
        ],
        "usage": _map_usage(getattr(response, "usage", None)),
    }


async def _completion_sse_frames(stream: ChatStream, model: str) -> AsyncIterator[bytes]:
    """Re-frame upstream chat SSE chunks as OpenAI text_completion chunks.

    Non-JSON frames (comments, ``[DONE]``) and error frames pass through
    unchanged; every content delta becomes a ``text_completion.chunk`` frame.
    """
    chunk_id = f"cmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    async for frame in iter_chat_sse(stream):
        stripped = frame.strip()
        if not stripped.startswith(b"data:") or stripped.endswith(b"[DONE]"):
            yield frame
            continue
        payload = stripped[len(b"data:"):].strip()
        try:
            data = json.loads(payload)
        except ValueError:
            yield frame
            continue
        if not isinstance(data, dict) or "choices" not in data:
            yield frame
            continue
        choice = (data.get("choices") or [{}])[0]
        delta = choice.get("delta") or {}
        yield (
            b"data: "
            + json.dumps(
                {
                    "id": chunk_id,
                    "object": "text_completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "text": delta.get("content") or "",
                            "finish_reason": choice.get("finish_reason"),
                        }
                    ],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
            + b"\n\n"
        )


async def _profile_token_model(
    db: AsyncSession, principal: dict[str, object]
) -> AIModel | None:
    """Resolve the single model a profile-scoped bearer token may serve.

    Returns ``None`` for ordinary platform API keys and the static token, which
    retain full gateway access. For a profile token, an unconfigured, disabled
    or deleted profile invalidates the token rather than widening its scope.
    """

    profile_id = principal.get("profile_id")
    if not profile_id:
        return None
    profile = await catalog.get_profile(db, str(profile_id))
    if (
        profile is None
        or not profile.enabled
        or not profile.model_id
        or not profile.provider_key
    ):
        raise GatewayError(
            403,
            "This bearer token is no longer valid for its model profile.",
            "invalid_request_error",
            "profile_unavailable",
        )
    model = await catalog.get_model(db, profile.model_id)
    if model is None or not model.enabled or model.provider_key != profile.provider_key:
        raise GatewayError(
            403,
            "The model for this profile is unavailable.",
            "invalid_request_error",
            "model_unavailable",
        )
    return model


async def _resolve_gateway_context(
    request: Request,
    db: AsyncSession,
    principal: dict[str, object],
    requested_model: str,
) -> tuple[list[AIModel], str, dict[str, Any] | None, AIModel | None]:
    """Resolve candidate models and profile settings for any gateway protocol.

    A profile-qualified URL (``/p/{project_id}/{profile_slug}/v1/...``) already
    selects the single model this token may use, so clients' own model labels
    (OpenCode's ``agentmesh/gemini-4-helium``, Claude Code's
    ``claude-sonnet-4-5``) are accepted there. Plain ``/v1`` still enforces
    the token's single-model scope strictly.
    """

    profile: dict[str, Any] | None = None
    scoped_model = await _profile_token_model(db, principal)
    if principal.get("profile_id"):
        profile = next(
            (
                item
                for item in await catalog.list_profiles(db)
                if item["id"] == str(principal["profile_id"])
            ),
            None,
        )
    profile_route = getattr(request.state, "profile_route", None)
    if profile_route:
        project_id, profile_slug = profile_route
        if project_id != get_project_id(db):
            raise GatewayError(404, "Profile not found.", "invalid_request_error", "profile_not_found")
        profile = next(
            (item for item in await catalog.list_profiles(db) if item.get("slug") == profile_slug),
            None,
        )
        if not profile or not profile.get("enabled") or not profile.get("model_id"):
            raise GatewayError(404, "Profile not found.", "invalid_request_error", "profile_not_found")
        if scoped_model is not None and str(principal.get("profile_id")) != str(profile["id"]):
            raise GatewayError(403, "This token is scoped to a different profile.", "invalid_request_error", "profile_not_allowed")
        scoped_model = await catalog.get_model(db, str(profile["model_id"]))
        if scoped_model is None or not scoped_model.enabled:
            raise GatewayError(404, "Profile model is unavailable.", "invalid_request_error", "model_unavailable")
    if scoped_model is not None:
        # OpenAI clients (including persisted OpenCode sessions) commonly send
        # the bare model ID without Gemini's "models/" prefix. Both forms name
        # the same single model this profile token is scoped to.
        provider_model_id = str(scoped_model.provider_model_id or "").strip()
        aliases = {
            value
            for value in (
                provider_model_id,
                provider_model_id.removeprefix("models/"),
                (scoped_model.display_name or "").strip(),
            )
            if value
        }
        # A profile-qualified URL already selects the one model this token may
        # use; clients (OpenCode, Claude Code) send their own labels there, so
        # ignore the requested model on that route. Plain /v1 still enforces the
        # token's single-model scope.
        if requested_model and requested_model not in aliases and not profile_route:
            raise GatewayError(
                403,
                "This bearer token is scoped to one model profile and cannot use other models.",
                "invalid_request_error",
                "model_not_allowed",
            )
        response_model = (
            scoped_model.provider_model_id
            if profile_route and requested_model not in aliases
            else requested_model or scoped_model.provider_model_id
        )
        return [scoped_model], response_model, profile, scoped_model
    return await _resolve_models(db, requested_model), requested_model, profile, None


def _open_stream_invoke(response_model: str) -> _Invoke:
    async def _open_stream(
        spec: Any,
        api_key: str,
        model: str,
        operation: str,
        request_body: dict[str, Any],
        *,
        base_url: str,
        timeout: float,
        extra_headers: dict[str, str] | None = None,
    ) -> ChatStream:
        return await open_chat_stream(
            spec,
            api_key,
            model,
            request_body,
            base_url=base_url,
            timeout=timeout,
            requested_model=response_model,
        )

    return _open_stream


@router.post("/chat/completions")
async def gateway_chat_completions(
    request: Request,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """OpenAI-compatible chat completions, routed through the quota engine."""
    try:
        body = await request.json()
    except Exception:
        return _error_response(GatewayError(400, "Request body must be valid JSON.", "invalid_request_error"))
    if not isinstance(body, dict):
        return _error_response(GatewayError(400, "Request body must be a JSON object.", "invalid_request_error"))
    streaming = bool(body.get("stream"))
    try:
        candidates, response_model, profile, scoped_model = await _resolve_gateway_context(
            request, db, principal, str(body.get("model") or "")
        )
        payload = body if streaming else _build_payload(body)

        # ── Persistent generation identity (ACR Phase 1) ──
        conversation_id = _session_header(request) or f"conv_{uuid.uuid4().hex}"
        turn_id = f"turn_{uuid.uuid4().hex}"
        generation_id = f"gen_{uuid.uuid4().hex}"

        # Persist every user prompt (exact original text, not summarized).
        for idx, msg in enumerate(payload.get("messages") or []):
            if isinstance(msg, dict) and msg.get("role") == "user":
                await context_lifecycle.persist_prompt(
                    db,
                    project_id=catalog.get_project_id(db),
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    prompt_text=str(msg.get("content") or ""),
                    sanitized_text=str(msg.get("content") or ""),
                    prompt_index=idx,
                )

        # Create the generation record (reserved state).
        gen = await conversation.create_generation(
            db,
            project_id=catalog.get_project_id(db),
            conversation_id=conversation_id,
            turn_id=turn_id,
            generation_id=generation_id,
            requested_model=str(body.get("model") or ""),
            provider_key=candidates[0].provider_key if candidates else "",
            operation="chat",
            estimated_tokens=limits.estimate_tokens(payload),
        )
        if streaming:
            chat_specs = [await catalog.resolve_provider(db, item.provider_key) for item in candidates]
            raw_possible = bool(candidates) and all(
                s is not None and s.adapter == "openai_compatible" for s in chat_specs
            )
            if not raw_possible:
                # Lazy open: emit the initial role chunk before opening the
                # upstream stream so slow-thinking providers (Gemini) don't
                # stall response headers and trip client stream watchdogs.
                async def _lazy_chat() -> Any:
                    chunk_id = f"chatcmpl-{uuid.uuid4().hex}"
                    created = int(time.time())
                    yield (
                        f"data: {json.dumps({'id': chunk_id, 'object': 'chat.completion.chunk', 'created': created, 'model': response_model, 'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': ''}, 'finish_reason': None}]}, ensure_ascii=False, separators=(',', ':'))}\n\n"
                    ).encode()
                    try:
                        stream, _served = await _route_and_call(
                            db,
                            candidates,
                            payload,
                            allow_profile_fallback=scoped_model is None,
                            profile=profile,
                            affinity_session=_session_header(request),
                            _invoke=_open_stream_invoke(response_model),
                        )
                    except GatewayError as exc:
                        yield (
                            f"data: {json.dumps({'error': {'message': exc.message, 'type': exc.type, 'code': exc.code}}, ensure_ascii=False, separators=(',', ':'))}\n\n"
                        ).encode()
                        yield b"data: [DONE]\n\n"
                        return
                    async for frame in iter_chat_sse(stream):
                        yield frame

                return StreamingResponse(
                    _lazy_chat(),
                    status_code=200,
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
        response, served = await _route_and_call(
            db,
            candidates,
            payload,
            allow_profile_fallback=scoped_model is None,
            profile=profile,
            affinity_session=_session_header(request),
            _invoke=_open_stream_invoke(response_model) if streaming else None,
        )
    except GatewayError as exc:
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("AI gateway error")
        return _error_response(GatewayError(500, f"Gateway error: {exc}", "server_error"))

    if streaming:
        return StreamingResponse(
            iter_chat_sse(response),
            status_code=200,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    content = _chat_completion_response(response_model, response, served)
    # Best-effort generation tracking: never break the client response.
    try:
        _project_id = catalog.get_project_id(db)
        for _call in (content["choices"][0]["message"].get("tool_calls") or []):
            await conversation.record_tool_call(
                db,
                project_id=_project_id,
                conversation_id=conversation_id,
                turn_id=turn_id,
                generation_id=generation_id,
                tool_call_id=str(_call.get("id") or ""),
                tool_name=str((_call.get("function") or {}).get("name") or ""),
            )
        _usage = content.get("usage") or {}
        await conversation.set_generation_state(
            db,
            _project_id,
            generation_id,
            state=conversation.GENERATION_COMPLETED,
            input_tokens=int(_usage.get("prompt_tokens") or 0) or None,
            output_tokens=int(_usage.get("completion_tokens") or 0) or None,
            tool_call_count=len(content["choices"][0]["message"].get("tool_calls") or []),
            completed=True,
        )
    except Exception:
        logger.debug("generation tracking failed", exc_info=True)
        try:
            await db.rollback()
        except Exception:
            pass
    return JSONResponse(status_code=200, content=content)


@router.post("/completions")
async def gateway_completions(
    request: Request,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """OpenAI-compatible text completions, routed through the quota engine."""
    try:
        body = await request.json()
    except Exception:
        return _error_response(GatewayError(400, "Request body must be valid JSON.", "invalid_request_error"))
    if not isinstance(body, dict):
        return _error_response(GatewayError(400, "Request body must be a JSON object.", "invalid_request_error"))
    streaming = bool(body.get("stream"))
    if body.get("prompt") is None:
        return _error_response(GatewayError(400, "The 'prompt' field is required.", "invalid_request_error", "missing_prompt"))
    try:
        candidates, response_model, profile, scoped_model = await _resolve_gateway_context(
            request, db, principal, str(body.get("model") or "")
        )
        payload = _completion_payload(body)

        # ── Persistent generation identity (ACR Phase 1) ──
        conversation_id = _session_header(request) or f"conv_{uuid.uuid4().hex}"
        turn_id = f"turn_{uuid.uuid4().hex}"
        generation_id = f"gen_{uuid.uuid4().hex}"

        # Persist the user prompt (exact original text, not summarized).
        prompt_text = str(body.get("prompt") or "")
        await context_lifecycle.persist_prompt(
            db,
            project_id=catalog.get_project_id(db),
            conversation_id=conversation_id,
            turn_id=turn_id,
            prompt_text=prompt_text,
            sanitized_text=prompt_text,
            prompt_index=0,
        )

        # Create the generation record (reserved state).
        gen = await conversation.create_generation(
            db,
            project_id=catalog.get_project_id(db),
            conversation_id=conversation_id,
            turn_id=turn_id,
            generation_id=generation_id,
            requested_model=str(body.get("model") or ""),
            provider_key=candidates[0].provider_key if candidates else "",
            operation="completion",
            estimated_tokens=limits.estimate_tokens(payload),
        )
        if streaming:
            chat_specs = [await catalog.resolve_provider(db, item.provider_key) for item in candidates]
            raw_possible = bool(candidates) and all(
                s is not None and s.adapter == "openai_compatible" for s in chat_specs
            )
            if not raw_possible:
                # Lazy open: emit the initial empty chunk before opening the
                # upstream stream so slow upstreams don't stall response headers.
                async def _lazy_completion() -> Any:
                    chunk_id = f"cmpl-{uuid.uuid4().hex}"
                    created = int(time.time())
                    yield (
                        f"data: {json.dumps({'id': chunk_id, 'object': 'text_completion.chunk', 'created': created, 'model': response_model, 'choices': [{'index': 0, 'text': '', 'finish_reason': None}]}, ensure_ascii=False, separators=(',', ':'))}\n\n"
                    ).encode()
                    try:
                        stream, _served = await _route_and_call(
                            db,
                            candidates,
                            payload,
                            allow_profile_fallback=scoped_model is None,
                            profile=profile,
                            affinity_session=_session_header(request),
                            _invoke=_open_stream_invoke(response_model),
                        )
                    except GatewayError as exc:
                        yield (
                            f"data: {json.dumps({'error': {'message': exc.message, 'type': exc.type, 'code': exc.code}}, ensure_ascii=False, separators=(',', ':'))}\n\n"
                        ).encode()
                        yield b"data: [DONE]\n\n"
                        return
                    async for frame in _completion_sse_frames(stream, response_model):
                        yield frame

                return StreamingResponse(
                    _lazy_completion(),
                    status_code=200,
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
        response, served = await _route_and_call(
            db,
            candidates,
            payload,
            allow_profile_fallback=scoped_model is None,
            profile=profile,
            affinity_session=_session_header(request),
            _invoke=_open_stream_invoke(response_model) if streaming else None,
        )
    except GatewayError as exc:
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("AI gateway error")
        return _error_response(GatewayError(500, f"Gateway error: {exc}", "server_error"))

    if streaming:
        return StreamingResponse(
            _completion_sse_frames(response, response_model),
            status_code=200,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    content = _text_completion_response(response_model, response, served)
    # Best-effort generation tracking: never break the client response.
    try:
        _project_id = catalog.get_project_id(db)
        _usage = content.get("usage") or {}
        await conversation.set_generation_state(
            db,
            _project_id,
            generation_id,
            state=conversation.GENERATION_COMPLETED,
            input_tokens=int(_usage.get("prompt_tokens") or 0) or None,
            output_tokens=int(_usage.get("completion_tokens") or 0) or None,
            tool_call_count=0,
            completed=True,
        )
    except Exception:
        logger.debug("generation tracking failed", exc_info=True)
        try:
            await db.rollback()
        except Exception:
            pass
    return JSONResponse(status_code=200, content=content)


@profile_router.post("/p/{project_id}/{profile_slug}/v1/chat/completions")
async def profile_gateway_chat_completions(
    project_id: str,
    profile_slug: str,
    request: Request,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """OpenAI-compatible chat endpoint bound to one project profile."""
    request.state.profile_route = (project_id, profile_slug)
    return await gateway_chat_completions(request, db, principal)


@profile_router.post("/p/{project_id}/{profile_slug}/v1/completions")
async def profile_gateway_completions(
    project_id: str,
    profile_slug: str,
    request: Request,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """OpenAI-compatible completions endpoint bound to one project profile."""
    request.state.profile_route = (project_id, profile_slug)
    return await gateway_completions(request, db, principal)


def _anthropic_forward_headers(request: Request) -> dict[str, str]:
    """Forward Claude Code's protocol headers without touching gateway auth."""

    headers: dict[str, str] = {}
    for key, value in request.headers.items():
        low = key.lower()
        if low in {"anthropic-version", "anthropic-beta", "anthropic-workspace-id"} or low.startswith(
            "x-claude-code-"
        ):
            headers[low] = value
    return headers


def _raw_messages_invoke(headers: dict[str, str]) -> _Invoke:
    async def _call(
        spec: Any,
        api_key: str,
        model: str,
        operation: str,
        request_body: dict[str, Any],
        *,
        base_url: str,
        timeout: float,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        merged = {**(extra_headers or {}), **headers}
        if request_body.get("stream"):
            return await open_raw_messages_stream(
                spec, api_key, model, request_body,
                base_url=base_url, timeout=timeout, extra_headers=merged,
            )
        return await call_raw_messages(
            spec, api_key, model, request_body,
            base_url=base_url, timeout=timeout, extra_headers=merged,
        )

    return _call


@router.post("/messages")
async def gateway_anthropic_messages(
    request: Request,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """Anthropic Messages API for Claude Code, OpenCode and Anthropic SDKs."""
    try:
        body = await request.json()
    except Exception:
        return anthropic_compat.anthropic_error_response(
            GatewayError(400, "Request body must be valid JSON.", "invalid_request_error")
        )
    if not isinstance(body, dict):
        return anthropic_compat.anthropic_error_response(
            GatewayError(400, "Request body must be a JSON object.", "invalid_request_error")
        )
    streaming = bool(body.get("stream"))
    forward_headers = _anthropic_forward_headers(request)
    try:
        candidates, response_model, profile, scoped_model = await _resolve_gateway_context(
            request, db, principal, str(body.get("model") or ""),
        )
        specs = [await catalog.resolve_provider(db, item.provider_key) for item in candidates]
        # An Anthropic upstream receives the client's Messages body, headers and
        # SSE stream verbatim — beta features, thinking signatures, tool-use IDs
        # and cache_control all survive untouched.
        raw_upstream = bool(candidates) and all(spec is not None and spec.adapter == "anthropic" for spec in specs)
        invoke: _Invoke | None = None
        if raw_upstream:
            invoke = _raw_messages_invoke(forward_headers)
        elif streaming:
            invoke = _open_stream_invoke(response_model)
        payload = body if raw_upstream else anthropic_compat.anthropic_payload(body)
        if streaming and not raw_upstream:
            # Lazy open after a manually emitted message_start (the
            # translator's own first frame is skipped) so slow upstreams
            # don't stall response headers.
            async def _lazy_anthropic() -> Any:
                yield anthropic_compat._event("message_start", {
                    "type": "message_start",
                    "message": {
                        "id": f"msg_{uuid.uuid4().hex[:24]}",
                        "type": "message",
                        "role": "assistant",
                        "model": response_model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 0, "output_tokens": 0},
                    },
                })
                try:
                    stream, _served = await _route_and_call(
                        db,
                        candidates,
                        payload,
                        allow_profile_fallback=scoped_model is None,
                        profile=profile,
                        affinity_session=_session_header(request),
                        _invoke=invoke,
                        extra_headers=forward_headers,
                        preserve_upstream_status=True,
                    )
                except GatewayError as exc:
                    yield anthropic_compat._event("error", {
                        "type": "error",
                        "error": {"type": "api_error", "message": exc.message},
                    })
                    return
                skipped_start = False
                async for frame in anthropic_compat.iter_anthropic_sse(
                    iter_chat_sse(stream), response_model
                ):
                    if not skipped_start:
                        skipped_start = True
                        continue
                    yield frame

            return StreamingResponse(
                _lazy_anthropic(),
                status_code=200,
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        response, served = await _route_and_call(
            db,
            candidates,
            payload,
            allow_profile_fallback=scoped_model is None,
            profile=profile,
            affinity_session=_session_header(request),
            _invoke=invoke,
            extra_headers=forward_headers,
            preserve_upstream_status=True,
        )
    except GatewayError as exc:
        return anthropic_compat.anthropic_error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("Anthropic Messages gateway error")
        return anthropic_compat.anthropic_error_response(
            GatewayError(500, f"Gateway error: {exc}", "server_error")
        )
    if streaming:
        sse = iter_chat_sse(response) if raw_upstream else anthropic_compat.iter_anthropic_sse(
            iter_chat_sse(response), response_model
        )
        return StreamingResponse(
            sse,
            status_code=200,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    if raw_upstream:
        passthrough_headers = {
            key: value
            for key, value in getattr(response, "response_headers", {}).items()
            if key.lower().startswith("anthropic-") or key.lower() in {"retry-after", "request-id"}
        }
        return JSONResponse(status_code=200, content=response.raw, headers=passthrough_headers)
    return JSONResponse(status_code=200, content=anthropic_compat.anthropic_response(response_model, response))


@profile_router.post("/p/{project_id}/{profile_slug}/v1/messages")
async def profile_gateway_anthropic_messages(
    project_id: str,
    profile_slug: str,
    request: Request,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """Anthropic Messages endpoint bound to one project profile."""
    request.state.profile_route = (project_id, profile_slug)
    return await gateway_anthropic_messages(request, db, principal)


@router.post("/messages/count_tokens")
async def gateway_count_tokens(
    request: Request,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> JSONResponse:
    """Estimated token count for Anthropic clients that pre-flight context."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        await _resolve_gateway_context(
            request, db, principal, str(body.get("model") or ""),
        )
    except GatewayError as exc:
        return anthropic_compat.anthropic_error_response(exc)
    payload = anthropic_compat.anthropic_payload(body)
    text = "\n".join(
        part.get("text", "")
        for message in payload["messages"]
        if isinstance(message, dict) and isinstance(message.get("content"), list)
        for part in message["content"]
        if isinstance(part, dict)
    )
    return JSONResponse(status_code=200, content={"input_tokens": max(1, len(text) // 4)})


@profile_router.post("/p/{project_id}/{profile_slug}/v1/messages/count_tokens")
async def profile_gateway_count_tokens(
    project_id: str,
    profile_slug: str,
    request: Request,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> JSONResponse:
    """Estimated token count bound to one project profile."""
    request.state.profile_route = (project_id, profile_slug)
    return await gateway_count_tokens(request, db, principal)


def _model_list_entry(row: AIModel) -> dict[str, Any]:
    ctx = row.context_window
    max_out = row.max_output_tokens
    if ctx is None or max_out is None:
        from app.ai.provider_docs import enrich_public_model

        enriched = enrich_public_model({
            "provider_key": row.provider_key,
            "provider_model_id": row.provider_model_id,
            "display_name": row.display_name,
            "context_window": ctx,
            "max_output_tokens": max_out,
        })
        if ctx is None:
            ctx = enriched.get("context_window")
        if max_out is None:
            max_out = enriched.get("max_output_tokens")
    entry: dict[str, Any] = {
        "id": row.provider_model_id,
        "object": "model",
        "created": int(row.discovered_at.timestamp()) if row.discovered_at else 0,
        "owned_by": row.provider_key,
        "display_name": row.display_name or row.provider_model_id,
    }
    if ctx is not None:
        entry["context_length"] = ctx
        entry["context_window"] = ctx
        entry["max_input_tokens"] = ctx
    if max_out is not None:
        entry["max_output_tokens"] = max_out
    if ctx is not None or max_out is not None:
        limits: dict[str, int] = {}
        if ctx is not None:
            limits["context"] = ctx
        if max_out is not None:
            limits["output"] = max_out
        entry["limit"] = limits
    return entry


@profile_router.get("/p/{project_id}/{profile_slug}/v1/models")
async def profile_gateway_models(
    project_id: str,
    profile_slug: str,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> JSONResponse:
    """Expose only the selected profile model on a profile-specific base URL."""
    cache_key = f"models:profile:{project_id}:{profile_slug}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return JSONResponse(status_code=200, content=cached)
    try:
        if project_id != get_project_id(db):
            raise GatewayError(404, "Profile not found.", "invalid_request_error", "profile_not_found")
        profile = next(
            (item for item in await catalog.list_profiles(db) if item.get("slug") == profile_slug),
            None,
        )
        if not profile or not profile.get("enabled") or not profile.get("model_id"):
            raise GatewayError(404, "Profile not found.", "invalid_request_error", "profile_not_found")
        if principal.get("profile_id") and str(principal["profile_id"]) != str(profile["id"]):
            raise GatewayError(403, "This token is scoped to a different profile.", "invalid_request_error", "profile_not_allowed")
        model = await catalog.get_model(db, str(profile["model_id"]))
        if model is None or not model.enabled:
            raise GatewayError(404, "Profile model is unavailable.", "invalid_request_error", "model_unavailable")
        payload = {"object": "list", "data": [_model_list_entry(model)]}
        _cache_set(cache_key, payload)
        return JSONResponse(status_code=200, content=payload)
    except GatewayError as exc:
        return _error_response(exc)


@router.get("/models")
async def gateway_models(
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> JSONResponse:
    """OpenAI-compatible model list: every enabled catalog model, or the profile's model."""
    profile_id = str(principal.get("profile_id") or "")
    cache_key = f"models:scoped:{profile_id}" if profile_id else "models:all"
    cached = _cache_get(cache_key)
    if cached is not None:
        return JSONResponse(status_code=200, content=cached)
    try:
        scoped_model = await _profile_token_model(db, principal)
    except GatewayError as exc:
        return _error_response(exc)
    if scoped_model is not None:
        records = [scoped_model]
    else:
        cached_all = _cache_get("models:all")
        if cached_all is not None:
            return JSONResponse(status_code=200, content=cached_all)
        records = await catalog.list_models(db, include_disabled=False)
    data = [_model_list_entry(row) for row in records]
    payload = {"object": "list", "data": data}
    if not profile_id:
        _cache_set("models:all", payload)
    else:
        _cache_set(cache_key, payload)
    return JSONResponse(status_code=200, content=payload)


# ── OpenAI Responses API ──────────────────────────────────────────────────

async def _responses_handler(
    request: Request,
    db: AsyncSession,
    principal: dict[str, object],
    project_id: str | None = None,
    profile_slug: str | None = None,
) -> Response:
    """OpenAI Responses API handler (shared by plain /v1 and profile routes)."""

    try:
        body = await request.json()
    except Exception:
        return _error_response(
            GatewayError(400, "Request body must be valid JSON.", "invalid_request_error")
        )
    if not isinstance(body, dict):
        return _error_response(
            GatewayError(400, "Request body must be a JSON object.", "invalid_request_error")
        )

    requested_model = str(body.get("model") or "")
    if project_id and profile_slug:
        request.state.profile_route = (project_id, profile_slug)

    streaming = bool(body.get("stream"))
    try:
        candidates, response_model, profile, scoped_model = await _resolve_gateway_context(
            request, db, principal, requested_model,
        )
        internal = openai_responses_to_internal(body)
        payload = {
            "messages": internal.get("messages") or [],
            "options": internal.get("options") or {},
            "stream": streaming,
            "tools": internal.get("tools") or [],
            "_protocol": "openai_responses",
        }
        if streaming:
            # Lazy open after response.created (see chat handler): slow
            # thinking upstreams must not stall response headers.
            async def _lazy_responses() -> Any:
                rid = f"resp_{uuid.uuid4().hex}"
                yield (
                    f"event: response.created\ndata: {json.dumps({'type': 'response.created', 'sequence_number': 0, 'response': {'id': rid, 'object': 'response', 'created_at': int(time.time()), 'model': response_model, 'status': 'in_progress', 'output': [], 'usage': {}}}, ensure_ascii=False)}\n\n"
                ).encode()
                try:
                    stream, _served = await _route_and_call(
                        db,
                        candidates,
                        payload,
                        allow_profile_fallback=scoped_model is None,
                        profile=profile,
                        affinity_session=_session_header(request),
                        _invoke=_open_stream_invoke(response_model),
                    )
                except GatewayError as exc:
                    yield (
                        f"event: response.failed\ndata: {json.dumps({'type': 'response.failed', 'sequence_number': 1, 'id': rid, 'response': {'id': rid, 'object': 'response', 'status': 'failed', 'model': response_model, 'error': {'code': exc.code, 'message': exc.message}}}, ensure_ascii=False)}\n\n"
                    ).encode()
                    yield b"data: [DONE]\n\n"
                    return
                skipped_created = False
                async for frame in openai_responses_sse_events(
                    stream, model=response_model, request_body=body, response_id=rid
                ):
                    if not skipped_created:
                        skipped_created = True
                        continue
                    yield frame

            return StreamingResponse(
                _lazy_responses(),
                status_code=200,
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        response, served = await _route_and_call(
            db,
            candidates,
            payload,
            allow_profile_fallback=scoped_model is None,
            profile=profile,
            affinity_session=_session_header(request),
            _invoke=_open_stream_invoke(response_model) if streaming else None,
        )
    except GatewayError as exc:
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("OpenAI Responses gateway error")
        return _error_response(GatewayError(500, f"Gateway error: {exc}", "server_error"))

    if streaming:
        return StreamingResponse(
            openai_responses_sse_events(response, model=response_model, request_body=body),
            status_code=200,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    return JSONResponse(
        status_code=200,
        content=openai_responses_from_internal(response, model=response_model, request_body=body),
    )


@router.post("/responses")
async def gateway_responses(
    request: Request,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """OpenAI Responses API for Codex CLI and modern OpenAI SDKs."""
    return await _responses_handler(request, db, principal)


@profile_router.post("/p/{project_id}/{profile_slug}/v1/responses")
async def profile_gateway_responses(
    project_id: str,
    profile_slug: str,
    request: Request,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """OpenAI Responses API bound to one project profile."""
    return await _responses_handler(request, db, principal, project_id, profile_slug)


# ── Gemini Native API ─────────────────────────────────────────────────────

async def _gemini_native_handler(
    request: Request,
    db: AsyncSession,
    principal: dict[str, object],
    model_id: str,
    operation: str,
    project_id: str | None = None,
    profile_slug: str | None = None,
) -> Response:
    """Gemini Native API handler (generateContent / streamGenerateContent)."""

    try:
        body = await request.json()
    except Exception:
        return _error_response(
            GatewayError(400, "Request body must be valid JSON.", "invalid_request_error")
        )
    if not isinstance(body, dict):
        return _error_response(
            GatewayError(400, "Request body must be a JSON object.", "invalid_request_error")
        )

    if project_id and profile_slug:
        request.state.profile_route = (project_id, profile_slug)

    streaming = operation == "streamGenerateContent"
    try:
        candidates, response_model, profile, scoped_model = await _resolve_gateway_context(
            request, db, principal, model_id,
        )
        internal = gemini_native_to_internal(body)
        internal["stream"] = streaming
        payload = {
            "messages": internal.get("messages") or [],
            "options": internal.get("options") or {},
            "stream": streaming,
            "tools": internal.get("tools") or [],
            "_protocol": "gemini_native",
        }
        if streaming:
            async def _lazy_gemini_stream() -> Any:
                yield b": keepalive\n\n"
                try:
                    stream, _served = await _route_and_call(
                        db,
                        candidates,
                        payload,
                        allow_profile_fallback=scoped_model is None,
                        profile=profile,
                        affinity_session=_session_header(request),
                        _invoke=_open_stream_invoke(response_model),
                    )
                except GatewayError as exc:
                    yield (
                        f"data: {json.dumps({'error': {'message': exc.message, 'type': exc.type, 'code': exc.code}}, ensure_ascii=False, separators=(',', ':'))}\n\n"
                    ).encode()
                    yield b"data: [DONE]\n\n"
                    return
                async for frame in iter_chat_sse(stream):
                    yield frame

            return StreamingResponse(
                _lazy_gemini_stream(),
                status_code=200,
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        response, served = await _route_and_call(
            db,
            candidates,
            payload,
            allow_profile_fallback=scoped_model is None,
            profile=profile,
            affinity_session=_session_header(request),
            _invoke=_open_stream_invoke(response_model) if streaming else None,
        )
    except GatewayError as exc:
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("Gemini Native gateway error")
        return _error_response(GatewayError(500, f"Gateway error: {exc}", "server_error"))

    if streaming:
        return StreamingResponse(
            iter_chat_sse(response),
            status_code=200,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    return JSONResponse(
        status_code=200,
        content=gemini_native_from_internal(response, model=response_model),
    )


@router.post("/v1/models/{model_id}:generateContent")
@router.post("/models/{model_id}:generateContent")
async def gateway_gemini_generate_content(
    request: Request,
    db: DbDep,
    model_id: str = FastPath(...),
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """Gemini Native ``generateContent`` endpoint."""
    return await _gemini_native_handler(request, db, principal, model_id, "generateContent")


@router.post("/v1/models/{model_id}:streamGenerateContent")
@router.post("/models/{model_id}:streamGenerateContent")
async def gateway_gemini_stream_generate_content(
    request: Request,
    db: DbDep,
    model_id: str = FastPath(...),
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """Gemini Native ``streamGenerateContent`` endpoint."""
    return await _gemini_native_handler(request, db, principal, model_id, "streamGenerateContent")


@profile_router.post("/p/{project_id}/{profile_slug}/v1/models/{model_id}:generateContent")
@profile_router.post("/p/{project_id}/{profile_slug}/models/{model_id}:generateContent")
async def profile_gateway_gemini_generate_content(
    project_id: str,
    profile_slug: str,
    request: Request,
    db: DbDep,
    model_id: str = FastPath(...),
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """Gemini Native ``generateContent`` bound to one project profile."""
    return await _gemini_native_handler(
        request, db, principal, model_id, "generateContent", project_id, profile_slug
    )


@profile_router.post("/p/{project_id}/{profile_slug}/v1/models/{model_id}:streamGenerateContent")
@profile_router.post("/p/{project_id}/{profile_slug}/models/{model_id}:streamGenerateContent")
async def profile_gateway_gemini_stream_generate_content(
    project_id: str,
    profile_slug: str,
    request: Request,
    db: DbDep,
    model_id: str = FastPath(...),
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """Gemini Native ``streamGenerateContent`` bound to one project profile."""
    return await _gemini_native_handler(
        request, db, principal, model_id, "streamGenerateContent", project_id, profile_slug
    )


# ── Root-level (no /v1 prefix) universal endpoints ────────────────────────

root_router = APIRouter(tags=["Universal AI Gateway"], dependencies=[Depends(require_api_scope("ai_gateway"))])


@root_router.post("/responses")
async def root_gateway_responses(
    request: Request,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """OpenAI Responses API at root level (no /v1 prefix)."""
    return await _responses_handler(request, db, principal)


@root_router.post("/models/{model_id}:generateContent")
@root_router.post("/models/{model_id}:streamGenerateContent")
async def root_gateway_gemini_native(
    request: Request,
    db: DbDep,
    model_id: str = FastPath(...),
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """Gemini Native generateContent/streamGenerateContent at root level."""
    operation = "streamGenerateContent" if request.url.path.endswith(":streamGenerateContent") else "generateContent"
    return await _gemini_native_handler(request, db, principal, model_id, operation)


@router.get("/gateway/health", include_in_schema=False)
async def gateway_health(
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> JSONResponse:
    """Dedicated health endpoint for the AI gateway.

    Checks database connectivity, credential pool health, and provider reachability.
    Returns 200 when the gateway can route requests, 503 otherwise.
    """
    from sqlalchemy import select

    from app.ai.models import AIProviderCredential
    from app.ai.routing import is_credential_available

    try:
        await db.execute(select(AIProviderCredential).limit(1))
        database_ok = True
    except Exception:
        database_ok = False

    # Count healthy credentials across all providers.
    healthy = 0
    total = 0
    if database_ok:
        result = await db.execute(select(AIProviderCredential))
        for cred in result.scalars():
            total += 1
            if cred.enabled and is_credential_available(cred):
                healthy += 1

    status_code = 200 if database_ok and (total == 0 or healthy > 0) else 503
    return JSONResponse(
        status_code=status_code,
        content={
            "status": "ok" if status_code == 200 else "degraded",
            "database": "ok" if database_ok else "error",
            "credentials": {"healthy": healthy, "total": total},
            "gateway": "universal",
            "protocols": ["openai_chat", "openai_responses", "anthropic_messages", "gemini_native"],
        },
    )


@router.get("/capabilities", include_in_schema=False)
async def gateway_capabilities(
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> JSONResponse:
    """Advertise gateway protocols/endpoints for coding-agent clients."""

    return JSONResponse(status_code=200, content={
        "gateway": "agentmesh",
        "version": 1,
        "protocols": {
            "openai_chat": {"endpoint": "/v1/chat/completions", "streaming": True, "tools": True, "finish_reasons": ["stop", "length", "tool_calls", "content_filter"]},
            "openai_completions": {"endpoint": "/v1/completions", "streaming": True},
            "openai_responses": {"endpoint": "/v1/responses", "streaming": True, "tools": True, "reasoning_items": True, "previous_response_id": "client-managed-history"},
            "anthropic_messages": {"endpoint": "/v1/messages", "streaming": True, "tools": True, "thinking_signatures": True},
            "gemini_native": {"endpoints": ["/v1/models/{model}:generateContent", "/v1/models/{model}:streamGenerateContent", "/v1beta/models/{model}:generateContent", "/v1beta/models/{model}:streamGenerateContent"], "streaming": True, "tools": True, "thought_signatures": "preserved"},
        },
        "endpoints": {
            "models": "/v1/models",
            "gemini_models": "/v1beta/models",
            "capabilities": "/v1/capabilities",
            "health": "/healthz",
            "gateway_health": "/v1/gateway/health",
            "diagnostics": "/v1/gateway/diagnostics",
            "bridge": "/v1/bridge/{provider}",
            "profile_base": "/p/{project_id}/{profile_slug}/v1",
        },
        "auth": {"bearer": True, "api_key_header": True, "profile_tokens": True},
    })


async def _diagnostics_handler(
    request: Request,
    db: AsyncSession,
    principal: dict[str, object],
) -> JSONResponse:
    """Compatibility diagnostics: auth, model resolution, credentials, and
    an optional live completion probe. Never returns secrets or key material."""
    import time as _time

    from sqlalchemy import select

    from app.ai.models import AIProviderCredential

    started = _time.time()
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    checks: list[dict[str, Any]] = [{
        "name": "authentication",
        "status": "pass",
        "detail": f"principal kind={principal.get('kind')}, scopes={','.join(principal.get('scopes') or [])}",
    }]
    model = None
    try:
        candidates, _response_model, profile, _scoped = await _resolve_gateway_context(
            request, db, principal, str(body.get("model") or "")
        )
        model = candidates[0] if candidates else None
        checks.append({
            "name": "model_resolution",
            "status": "pass" if model else "fail",
            "detail": model.provider_model_id if model else "no candidate model",
        })
        if model is not None:
            spec = await catalog.resolve_provider(db, model.provider_key)
            checks.append({
                "name": "provider_adapter",
                "status": "pass" if spec else "fail",
                "detail": f"{spec.key} ({spec.adapter})" if spec else "provider not configured",
            })
            base_url = ""
            if spec is not None:
                base_url = str(profile.get("base_url_override") or "") if profile else ""
                if not base_url:
                    base_url = (await catalog.effective_urls(db, model.provider_key))[0]
            checks.append({
                "name": "provider_base_url",
                "status": "pass" if base_url else "fail",
                "detail": "configured" if base_url else "missing",
            })
            rows = list((await db.scalars(
                select(AIProviderCredential).where(AIProviderCredential.provider_key == model.provider_key)
            )).all())
            available = sum(1 for c in rows if is_credential_available(c))
            checks.append({
                "name": "credentials_available",
                "status": "pass" if available else "warn",
                "detail": f"{available}/{len(rows)} available",
            })
            if body.get("live") and spec is not None:
                live_started = _time.time()
                try:
                    payload = {
                        "messages": [{"role": "user", "content": "Reply with exactly OK."}],
                        "prompt": "",
                        "options": {"max_tokens": 16},
                        "stream": False,
                        "tools": [],
                    }
                    probe_response, _served = await _route_and_call(
                        db, candidates, payload, profile=profile, affinity_session=None
                    )
                    finish = "tool_calls" if getattr(probe_response, "tool_calls", None) else "stop"
                    checks.append({
                        "name": "live_completion",
                        "status": "pass",
                        "detail": f"finish={finish} latency_ms={int((_time.time() - live_started) * 1000)}",
                    })
                except GatewayError as exc:
                    checks.append({"name": "live_completion", "status": "fail", "detail": exc.message[:300]})
            else:
                checks.append({
                    "name": "live_completion",
                    "status": "warn",
                    "detail": 'skipped (send {"live": true} to probe the provider)',
                })
    except GatewayError as exc:
        checks.append({"name": "model_resolution", "status": "fail", "detail": exc.message[:300]})
    ok = all(c["status"] != "fail" for c in checks)
    return JSONResponse(
        status_code=200 if ok else 503,
        content={
            "status": "ok" if ok else "degraded",
            "model": model.provider_model_id if model else None,
            "checks": checks,
            "latency_ms": int((_time.time() - started) * 1000),
        },
    )


@router.post("/gateway/diagnostics", include_in_schema=False)
async def gateway_diagnostics(
    request: Request,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> JSONResponse:
    """Dry-run (default) or live ({"live": true}) compatibility diagnostics."""
    return await _diagnostics_handler(request, db, principal)


@profile_router.post("/p/{project_id}/{profile_slug}/v1/gateway/diagnostics", include_in_schema=False)
async def profile_gateway_diagnostics(
    project_id: str,
    profile_slug: str,
    request: Request,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> JSONResponse:
    request.state.profile_route = (project_id, profile_slug)
    return await _diagnostics_handler(request, db, principal)


def _gemini_models_payload(records: list[AIModel]) -> dict[str, Any]:
    models = []
    for row in records:
        clean = row.provider_model_id.removeprefix("models/")
        entry: dict[str, Any] = {
            "name": f"models/{clean}",
            "baseModelId": clean,
            "displayName": row.display_name or row.provider_model_id,
            "supportedGenerationMethods": ["generateContent", "streamGenerateContent"],
        }
        if row.context_window is not None:
            entry["inputTokenLimit"] = row.context_window
        if row.max_output_tokens is not None:
            entry["outputTokenLimit"] = row.max_output_tokens
        models.append(entry)
    return {"models": models, "nextPageToken": None}


@root_router.get("/v1beta/models", include_in_schema=False)
async def root_gemini_models_list(
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> JSONResponse:
    """Gemini-style model listing for Google SDK clients (``/v1beta/models``)."""

    try:
        scoped_model = await _profile_token_model(db, principal)
    except GatewayError as exc:
        return _error_response(exc)
    if scoped_model is not None:
        records = [scoped_model]
    else:
        records = await catalog.list_models(db, include_disabled=False)
    return JSONResponse(status_code=200, content=_gemini_models_payload(records))


# ── Compaction endpoint (profile-agnostic) ──────────────────────────────────
# OpenCode compaction sends requests to /p/{project}/{profile}/v1/chat/completions
# using the session's API token. If the token is scoped to a different profile,
# the request gets 403. This endpoint accepts any valid ai_gateway token and
# routes to the default project's gemini model, with caching to avoid repeated
# Google API calls for identical compaction requests.
_compaction_cache: dict[str, tuple[float, bytes]] = {}
_COMPACTION_CACHE_TTL = 300  # 5 minutes


def _compaction_cache_key(body: dict[str, Any]) -> str:
    import hashlib
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


@root_router.post("/compaction/chat/completions", include_in_schema=False)
@root_router.post("/v1/compaction/chat/completions", include_in_schema=False)
async def gateway_compaction_chat_completions(
    request: Request,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    """Compaction endpoint that accepts any valid ai_gateway token.

    Routes to the default project's gemini model without profile scoping,
    so OpenCode compaction works regardless of which profile the token
    is scoped to. Caches identical requests for _COMPACTION_CACHE_TTL seconds.
    """
    try:
        body = await request.json()
    except Exception:
        return _error_response(GatewayError(400, "Request body must be valid JSON.", "invalid_request_error"))
    if not isinstance(body, dict):
        return _error_response(GatewayError(400, "Request body must be a JSON object.", "invalid_request_error"))

    # Check cache
    cache_key = _compaction_cache_key(body)
    now = time.time()
    cached = _compaction_cache.get(cache_key)
    if cached and now - cached[0] < _COMPACTION_CACHE_TTL:
        return Response(content=cached[1], media_type="application/json")

    # Find the default project's gemini model directly via SQLAlchemy
    from app.ai.models import AIModel, AIProviderCredential
    from sqlalchemy import select

    gemini_result = await db.execute(
        select(AIModel).where(
            AIModel.project_id == "default",
            AIModel.provider_model_id.ilike("%gemini%"),
            AIModel.enabled == True,
        )
    )
    gemini_model = gemini_result.scalars().first()
    if not gemini_model:
        return _error_response(GatewayError(404, "No gemini model found in default project.", "invalid_request_error", "model_not_found"))

    # Get credentials for this provider
    cred_result = await db.execute(
        select(AIProviderCredential).where(
            AIProviderCredential.provider_key == gemini_model.provider_key,
            AIProviderCredential.project_id == "default",
            AIProviderCredential.enabled == True,
            AIProviderCredential.status != "invalid",
        )
    )
    credentials = cred_result.scalars().all()
    if not credentials:
        return _error_response(GatewayError(404, "No API credentials configured for gemini.", "invalid_request_error", "credential_not_found"))

    cred = credentials[0]

    # Decrypt the API key
    from app.security import decrypt_secret
    api_key = decrypt_secret(cred.secret_encrypted)

    # Build the request to Google API
    import httpx
    gemini_model_id = gemini_model.provider_model_id
    # Strip "models/" prefix if present - URL already includes /models/
    if gemini_model_id.startswith("models/"):
        gemini_model_id = gemini_model_id[len("models/"):]

    is_streaming = body.get("stream", False)

    # Build the request payload for Gemini
    # Convert OpenAI messages format to Gemini contents format
    messages = body.get("messages", body.get("contents", []))
    contents = []
    for msg in messages:
        if isinstance(msg, dict):
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if isinstance(content, str):
                contents.append({"role": role, "parts": [{"text": content}]})
            elif isinstance(content, list):
                parts = []
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "text":
                        parts.append({"text": c.get("text", "")})
                    elif isinstance(c, str):
                        parts.append({"text": c})
                contents.append({"role": role, "parts": parts})
            else:
                contents.append({"role": role, "parts": [{"text": str(content)}]})
        else:
            contents.append(msg)
    
    gemini_payload = {
        "contents": contents,
        "generationConfig": {
            "temperature": body.get("temperature", 0.7),
            "topP": body.get("top_p", 0.95),
            "maxOutputTokens": body.get("max_tokens", 8192),
        },
    }

    # Add system instruction if present
    if body.get("systemInstruction"):
        gemini_payload["systemInstruction"] = body["systemInstruction"]

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model_id}:streamGenerateContent" if is_streaming else f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model_id}:generateContent"

    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }

    if is_streaming:
        async def stream_gemini():
            async with httpx.AsyncClient(timeout=120.0) as client:
                async with client.stream("POST", url, json=gemini_payload, headers=headers) as resp:
                    if resp.status_code != 200:
                        error_text = await resp.aread()
                        yield f"data: {json.dumps({'error': {'message': error_text.decode(), 'type': 'server_error', 'code': str(resp.status_code)}})}\n\n".encode()
                        yield b"data: [DONE]\n\n"
                        return
                    async for chunk in resp.aiter_text():
                        if chunk.strip():
                            yield chunk.encode()
                        if "[DONE]" in chunk:
                            break
        return StreamingResponse(
            stream_gemini(),
            status_code=200,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # Non-streaming
    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(url, json=gemini_payload, headers=headers)
        if resp.status_code != 200:
            error_text = resp.text
            logger.error(f"Google API error: status={resp.status_code}, body={error_text[:500]}, url={url}, model={gemini_model_id}, headers={dict(resp.headers)}")
            return _error_response(GatewayError(resp.status_code, f"Google API error: status={resp.status_code}, body={error_text[:200]}", "server_error"))

        result = resp.json()

    # Convert Gemini response to OpenAI chat completion format
    text_parts = []
    for candidate in result.get("candidates", []):
        for part in candidate.get("content", {}).get("parts", []):
            if "text" in part:
                text_parts.append(part["text"])
    full_text = "".join(text_parts)

    response_data = {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": gemini_model.provider_model_id,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": full_text,
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": result.get("usageMetadata", {}).get("promptTokenCount", 0),
            "completion_tokens": result.get("usageMetadata", {}).get("candidatesTokenCount", 0),
            "total_tokens": result.get("usageMetadata", {}).get("totalTokenCount", 0),
        },
    }

    response_json = JSONResponse(status_code=200, content=response_data)

    # Cache non-streaming responses
    _compaction_cache[cache_key] = (now, response_json.body)

    return response_json


@profile_router.get("/p/{project_id}/{profile_slug}/v1beta/models", include_in_schema=False)
async def profile_gemini_models_list(
    project_id: str,
    profile_slug: str,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> JSONResponse:
    if project_id != get_project_id(db):
        return _error_response(GatewayError(404, "Profile not found.", "invalid_request_error", "profile_not_found"))
    profile = next(
        (item for item in await catalog.list_profiles(db) if item.get("slug") == profile_slug),
        None,
    )
    if not profile or not profile.get("enabled") or not profile.get("model_id"):
        return _error_response(GatewayError(404, "Profile not found.", "invalid_request_error", "profile_not_found"))
    if principal.get("profile_id") and str(principal["profile_id"]) != str(profile["id"]):
        return _error_response(GatewayError(403, "This token is scoped to a different profile.", "invalid_request_error", "profile_not_allowed"))
    model = await catalog.get_model(db, str(profile["model_id"]))
    if model is None or not model.enabled:
        return _error_response(GatewayError(404, "Profile model is unavailable.", "invalid_request_error", "model_unavailable"))
    return JSONResponse(status_code=200, content=_gemini_models_payload([model]))


@root_router.post("/v1beta/models/{model_id}:generateContent", include_in_schema=False)
async def root_gemini_v1beta_generate(
    request: Request,
    db: DbDep,
    model_id: str = FastPath(...),
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    return await _gemini_native_handler(request, db, principal, model_id, "generateContent")


@root_router.post("/v1beta/models/{model_id}:streamGenerateContent", include_in_schema=False)
async def root_gemini_v1beta_stream(
    request: Request,
    db: DbDep,
    model_id: str = FastPath(...),
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    return await _gemini_native_handler(request, db, principal, model_id, "streamGenerateContent")


@profile_router.post("/p/{project_id}/{profile_slug}/v1beta/models/{model_id}:generateContent", include_in_schema=False)
async def profile_gemini_v1beta_generate(
    project_id: str,
    profile_slug: str,
    request: Request,
    db: DbDep,
    model_id: str = FastPath(...),
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    return await _gemini_native_handler(
        request, db, principal, model_id, "generateContent", project_id, profile_slug
    )


@profile_router.post("/p/{project_id}/{profile_slug}/v1beta/models/{model_id}:streamGenerateContent", include_in_schema=False)
async def profile_gemini_v1beta_stream(
    project_id: str,
    profile_slug: str,
    request: Request,
    db: DbDep,
    model_id: str = FastPath(...),
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> Response:
    return await _gemini_native_handler(
        request, db, principal, model_id, "streamGenerateContent", project_id, profile_slug
    )
