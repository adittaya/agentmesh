"""Per-(credential, model) RPM/RPD/TPM/Concurrency quota management with atomic reservation.

The quota architecture's backend. Limits belong to the **API key + model**
pair — not the key alone, the profile, or the model catalog. A key is the
credential used to reach the provider; the provider may impose different limits
per model, and the same model under a different account has different limits.

Design rules:

* **Opt-in.** A (credential, model) pair with no row — or a NULL limit — is
  unknown/unconfigured on that dimension (never invented as a hard cap).
* **Quota modes.** Supports ``manual`` (admin-configured values), ``automatic``
  (reads trustworthy provider rate-limit headers), and ``adaptive`` (conservatively
  backs off on 429s and recovers gradually after successes).
* **Quota scopes.** Supports ``key``, ``project``, ``organization``, ``model``,
  and ``account`` scopes so operators accurately reflect provider behavior.
* **Shared per pair.** Usage counters live on the (credential, model) row, so
  every profile referencing the same key+model shares one budget.
* **Atomic.** :func:`reserve_quota` locks the row (Postgres ``FOR UPDATE``),
  checks RPM, RPD, TPM (with token reservation), and concurrency before
  incrementing anything — concurrent requests cannot oversubscribe a configured
  limit. SQLite serializes writers, so the lock is a no-op there.
* **Windows.** RPM and TPM use a 60-second window; RPD uses a rolling 24-hour
  window.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.models import AICredentialModelQuota, AIModel, AIProjectModelQuota
from app.models import new_uuid, utcnow
from app.project_context import get_project_id

MINUTE_SECONDS = 60
QUOTA_MODES = ("manual", "automatic", "adaptive")
QUOTA_SCOPES = ("key", "project", "organization", "model", "account")

# In-process lock per (credential_id, model_id) so concurrent coroutines cannot
# oversubscribe on SQLite (which ignores FOR UPDATE). Postgres also uses row locks.
# Entries carry a last-used timestamp and are evicted after a TTL so the dict
# does not grow without bound as credential/model pairs come and go.
_RESERVATION_LOCKS: dict[tuple[str, str], tuple[asyncio.Lock, float]] = {}
_LOCK_TTL_SECONDS = 300.0
_LOCK_EVICT_INTERVAL_SECONDS = 60.0
_last_lock_eviction = 0.0


def _evict_stale_locks(now: float | None = None) -> None:
    """Drop unlocked locks that have not been used within the TTL."""
    now = time.monotonic() if now is None else now
    for key, (lock, last_used) in list(_RESERVATION_LOCKS.items()):
        if now - last_used > _LOCK_TTL_SECONDS and not lock.locked():
            _RESERVATION_LOCKS.pop(key, None)


def _reservation_lock(credential_id: str, model_id: str) -> asyncio.Lock:
    global _last_lock_eviction
    key = (credential_id, model_id)
    now = time.monotonic()
    entry = _RESERVATION_LOCKS.get(key)
    if entry is None:
        lock = asyncio.Lock()
        _RESERVATION_LOCKS[key] = (lock, now)
        if now - _last_lock_eviction > _LOCK_EVICT_INTERVAL_SECONDS:
            _last_lock_eviction = now
            _evict_stale_locks(now)
        return lock
    lock, _ = entry
    _RESERVATION_LOCKS[key] = (lock, now)
    return lock


def estimate_tokens(payload: dict[str, Any] | None) -> int:
    """Fast, conservative pre-dispatch input token estimate (~3.5 chars/token)."""
    if not isinstance(payload, dict):
        return 0
    chars = 0
    images = 0
    prompt = payload.get("prompt")
    if isinstance(prompt, str):
        chars += len(prompt)
    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    txt = part.get("text")
                    if isinstance(txt, str):
                        chars += len(txt)
                    kind = str(part.get("type") or "")
                    if kind in {"image", "image_url", "input_image"} or "inline_data" in part or "inlineData" in part:
                        images += 1
                    # Anthropic-style tool_result parts nest media one level down.
                    nested = part.get("content")
                    if isinstance(nested, list):
                        for sub in nested:
                            if isinstance(sub, dict) and (
                                str(sub.get("type") or "") in {"image", "image_url", "input_image"}
                                or "inline_data" in sub or "inlineData" in sub
                            ):
                                images += 1
                elif isinstance(part, str):
                    chars += len(part)
        for tc in msg.get("tool_calls") or []:
            if isinstance(tc, dict):
                fn = tc.get("function") or {}
                if isinstance(fn, dict):
                    chars += len(str(fn.get("name") or "")) + len(str(fn.get("arguments") or ""))
    tools = payload.get("tools")
    if tools:
        try:
            chars += len(json.dumps(tools, ensure_ascii=False))
        except Exception:
            pass
    msg_count = len(payload.get("messages") or [])
    # Images are not text: Gemini bills them per 768px tile (258 tokens/tile,
    # OpenCode screenshots capped at 2000px ≈ up to ~2300 tokens). A flat
    # mid-range allowance keeps pre-flight/compaction decisions from
    # treating image-heavy requests as free.
    base = math.ceil(chars / 3.5) + msg_count * 4 + images * 1200
    return max(0, base)


def usage_total_tokens(usage: dict[str, Any] | None) -> int | None:
    """Extract total billable tokens from OpenAI, Anthropic, or Gemini usage dicts."""
    if not isinstance(usage, dict) or not usage:
        return None
    for key in ("total_tokens", "totalTokenCount"):
        val = usage.get(key)
        if isinstance(val, (int, float)) and val >= 0:
            return int(val)
    in_tok = usage.get("prompt_tokens")
    if in_tok is None:
        in_tok = usage.get("input_tokens")
    if in_tok is None:
        in_tok = usage.get("promptTokenCount")
    out_tok = usage.get("completion_tokens")
    if out_tok is None:
        out_tok = usage.get("output_tokens")
    if out_tok is None:
        out_tok = usage.get("candidatesTokenCount")
    if in_tok is None and out_tok is None:
        return None
    return int(in_tok or 0) + int(out_tok or 0)


def parse_rate_limit_headers(
    headers: dict[str, str] | None, provider_key: str | None = None
) -> dict[str, int]:
    """Extract trustworthy RPM/RPD/TPM limits from standard provider headers.

    Provider quirks (official docs): Groq's ``x-ratelimit-limit-requests``
    always refers to requests-per-DAY; Mistral advertises
    ``x-ratelimit-limit-req-minute``; Fireworks advertises prompt-TPM via
    ``x-ratelimit-limit-tokens-prompt``; Anthropic additionally sends a
    separate input-token limit. Operator-configured limits always win —
    callers only fill NULL fields from these hints.
    """
    if not headers:
        return {}
    lower = {str(k).lower(): str(v).strip() for k, v in headers.items() if v is not None}
    out: dict[str, int] = {}
    requests_target = "rpd_limit" if str(provider_key or "").lower() == "groq" else "rpm_limit"
    for key in (
        "x-ratelimit-limit-requests",
        "anthropic-ratelimit-requests-limit",
        "x-ratelimit-limit-requests-per-minute",
        "x-ratelimit-limit-req-minute",
    ):
        val = _positive_int(lower.get(key))
        if val is not None:
            out[requests_target] = val
            break
    for key in (
        "x-ratelimit-limit-tokens",
        "anthropic-ratelimit-tokens-limit",
        "x-ratelimit-limit-tokens-per-minute",
        "anthropic-ratelimit-input-tokens-limit",
        "x-ratelimit-limit-tokens-prompt",
    ):
        val = _positive_int(lower.get(key))
        if val is not None:
            out["tpm_limit"] = val
            break
    if "rpd_limit" not in out:
        for key in ("x-ratelimit-limit-requests-day", "x-ratelimit-limit-rpd"):
            val = _positive_int(lower.get(key))
            if val is not None:
                out["rpd_limit"] = val
                break
    return out


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _positive_int(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


async def model_rate_hint(db: AsyncSession, model_id: str) -> tuple[int | None, int | None]:
    """Provider-advertised per-account RPM/RPD hints for one catalog model."""

    row = await db.scalar(
        select(AIModel).where(
            AIModel.project_id == get_project_id(db),
            AIModel.id == model_id,
        )
    )
    if row is None:
        return (None, None)
    return (_positive_int(row.rpm_limit), _positive_int(row.rpd_limit))


async def model_tpm_hint(db: AsyncSession, model_id: str) -> int | None:
    """Provider-advertised input tokens-per-minute hint for one catalog model."""

    row = await db.scalar(
        select(AIModel).where(
            AIModel.project_id == get_project_id(db),
            AIModel.provider_model_id == model_id,
        )
    )
    if row is None:
        return None
    hint = _positive_int(row.tpm_limit)
    if hint is not None:
        return hint
    # Observed free-tier limit from Google's own 429 quotaId for Hydrogen
    # (generate_content_free_tier_input_token_count = 250000/min/project).
    if "hydrogen" in str(row.provider_model_id or "").lower():
        return 250000
    return None


def minute_window_expired(row: AICredentialModelQuota, now: datetime) -> bool:
    start = _as_utc(row.rpm_window_start)
    return start is None or (now - start) >= timedelta(seconds=MINUTE_SECONDS)


def tpm_window_expired(row: AICredentialModelQuota, now: datetime) -> bool:
    start = _as_utc(row.tpm_window_start)
    return start is None or (now - start) >= timedelta(seconds=MINUTE_SECONDS)


def day_window_expired(row: AICredentialModelQuota, now: datetime) -> bool:
    start = _as_utc(row.rpd_window_start)
    return start is None or (now - start) >= timedelta(days=1)


def effective_rpm_limit(row: AICredentialModelQuota) -> int | None:
    if row.rpm_limit is not None:
        return row.rpm_limit
    if row.quota_mode == "adaptive" and row.adaptive_rpm_limit:
        return row.adaptive_rpm_limit
    return None


def effective_tpm_limit(row: AICredentialModelQuota) -> int | None:
    if row.tpm_limit is not None:
        return row.tpm_limit
    if row.quota_mode == "adaptive" and row.adaptive_tpm_limit:
        return row.adaptive_tpm_limit
    return None


async def get_quota(
    db: AsyncSession, credential_id: str, model_id: str, *, for_update: bool = False
) -> AICredentialModelQuota | None:
    stmt = select(AICredentialModelQuota).where(
        AICredentialModelQuota.project_id == get_project_id(db),
        AICredentialModelQuota.credential_id == credential_id,
        AICredentialModelQuota.model_id == model_id,
    )
    if for_update:
        try:
            dialect = db.get_bind().dialect.name
        except Exception:  # pragma: no cover - defensive
            dialect = ""
        if dialect in {"postgresql", "postgres"}:
            stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def set_quota(
    db: AsyncSession,
    *,
    provider_key: str,
    credential_id: str,
    model_id: str,
    rpm_limit: int | None = None,
    rpd_limit: int | None = None,
    tpm_limit: int | None = None,
    concurrency_limit: int | None = None,
    quota_mode: str = "manual",
    quota_scope: str = "key",
    enabled: bool = True,
) -> AICredentialModelQuota:
    """Create or update the *configured* limits for a (credential, model) pair.

    Editing limits never resets the live usage counters — a limit change takes
    effect against the current window. A non-positive limit is stored as NULL
    (unknown/unconfigured).
    """

    from app.ai import catalog

    row = await get_quota(db, credential_id, model_id)
    if row is None:
        row = AICredentialModelQuota(
            id=new_uuid(),
            project_id=get_project_id(db),
            provider_key=catalog.normalized_provider_key(provider_key),
            credential_id=credential_id,
            model_id=model_id,
            created_at=utcnow(),
        )
        db.add(row)
    row.provider_key = catalog.normalized_provider_key(provider_key)
    row.rpm_limit = _positive_int(rpm_limit)
    row.rpd_limit = _positive_int(rpd_limit)
    row.tpm_limit = _positive_int(tpm_limit)
    row.concurrency_limit = _positive_int(concurrency_limit)
    row.quota_mode = quota_mode if quota_mode in QUOTA_MODES else "manual"
    row.quota_scope = quota_scope if quota_scope in QUOTA_SCOPES else "key"
    row.enabled = bool(enabled)
    # Configuring a pair promotes any advisory hint-usage row in place, so live
    # usage counters are never lost when an administrator sets a real ceiling.
    row.advisory = False
    row.updated_at = utcnow()
    await db.commit()
    return row


async def delete_quota(db: AsyncSession, quota_id: str) -> bool:
    row = await db.get(AICredentialModelQuota, quota_id)
    if row is None or row.project_id != get_project_id(db):
        return False
    await db.delete(row)
    await db.commit()
    return True


async def list_quotas(
    db: AsyncSession,
    *,
    provider_key: str | None = None,
    credential_id: str | None = None,
    model_id: str | None = None,
    include_advisory: bool = False,
) -> list[dict[str, Any]]:
    from app.ai import catalog

    stmt = select(AICredentialModelQuota).where(
        AICredentialModelQuota.project_id == get_project_id(db)
    )
    if not include_advisory:
        stmt = stmt.where(AICredentialModelQuota.advisory.is_(False))
    if provider_key:
        stmt = stmt.where(AICredentialModelQuota.provider_key == catalog.normalized_provider_key(provider_key))
    if credential_id:
        stmt = stmt.where(AICredentialModelQuota.credential_id == credential_id)
    if model_id:
        stmt = stmt.where(AICredentialModelQuota.model_id == model_id)
    rows = list((await db.scalars(stmt.order_by(AICredentialModelQuota.provider_key))).all())
    return [quota_view(row) for row in rows]


def quota_view(row: AICredentialModelQuota, now: datetime | None = None) -> dict[str, Any]:
    """A row as a display dict: live usage, remaining, mode, scope and resets."""

    now = now or utcnow()
    rpm_usage = 0 if minute_window_expired(row, now) else row.rpm_usage
    rpd_usage = 0 if day_window_expired(row, now) else row.rpd_usage
    tpm_expired = tpm_window_expired(row, now)
    tpm_usage = 0 if tpm_expired else (row.tpm_usage or 0)
    tpm_reserved = 0 if tpm_expired else (row.tpm_reserved or 0)
    active_conc = max(0, row.active_concurrency or 0)

    eff_rpm = effective_rpm_limit(row)
    eff_tpm = effective_tpm_limit(row)

    rpm_reset = None
    if eff_rpm is not None and not minute_window_expired(row, now):
        start = _as_utc(row.rpm_window_start)
        if start is not None:
            rpm_reset = (start + timedelta(seconds=MINUTE_SECONDS)).isoformat()
    rpd_reset = None
    if row.rpd_limit is not None and not day_window_expired(row, now):
        start = _as_utc(row.rpd_window_start)
        rpd_reset = (start + timedelta(days=1)).isoformat() if start is not None else None
    tpm_reset = None
    if eff_tpm is not None and not tpm_expired:
        start = _as_utc(row.tpm_window_start)
        if start is not None:
            tpm_reset = (start + timedelta(seconds=MINUTE_SECONDS)).isoformat()

    try:
        header_limits = json.loads(row.header_limits_json or "{}")
        if not isinstance(header_limits, dict):
            header_limits = {}
    except ValueError:
        header_limits = {}

    return {
        "id": row.id,
        "provider_key": row.provider_key,
        "credential_id": row.credential_id,
        "model_id": row.model_id,
        "rpm_limit": row.rpm_limit,
        "rpd_limit": row.rpd_limit,
        "tpm_limit": row.tpm_limit,
        "concurrency_limit": row.concurrency_limit,
        "adaptive_rpm_limit": row.adaptive_rpm_limit,
        "adaptive_tpm_limit": row.adaptive_tpm_limit,
        "quota_mode": row.quota_mode or "manual",
        "quota_scope": row.quota_scope or "key",
        "rpm_usage": rpm_usage,
        "rpd_usage": rpd_usage,
        "tpm_usage": tpm_usage,
        "tpm_reserved": tpm_reserved,
        "active_concurrency": active_conc,
        "rpm_remaining": None if eff_rpm is None else max(0, eff_rpm - rpm_usage),
        "rpd_remaining": None if row.rpd_limit is None else max(0, row.rpd_limit - rpd_usage),
        "tpm_remaining": None if eff_tpm is None else max(0, eff_tpm - (tpm_usage + tpm_reserved)),
        "concurrency_remaining": (
            None if row.concurrency_limit is None else max(0, row.concurrency_limit - active_conc)
        ),
        "rpm_reset_at": rpm_reset,
        "rpd_reset_at": rpd_reset,
        "tpm_reset_at": tpm_reset,
        "header_limits": header_limits,
        "enabled": bool(row.enabled),
        "advisory": bool(row.advisory),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


async def reserve_quota(
    db: AsyncSession,
    credential_id: str,
    model_id: str,
    *,
    estimated_tokens: int = 0,
    track_concurrency: bool = True,
) -> tuple[bool, str]:
    """Atomically check and reserve RPM, RPD, TPM and concurrency budget.

    Returns ``(ok, reason)`` where ``reason`` is ``""`` on success, otherwise
    ``"rpm"``, ``"rpd"``, ``"tpm"``, ``"concurrency"`` or ``"disabled"``.
    """

    async with _reservation_lock(credential_id, model_id):
        row = await get_quota(db, credential_id, model_id, for_update=True)
        if row is not None and not row.advisory:
            return await _reserve_configured(
                db, row, estimated_tokens=max(0, int(estimated_tokens or 0)), track_concurrency=track_concurrency
            )
        return await _track_hint_usage(
            db, row, credential_id, model_id, estimated_tokens=max(0, int(estimated_tokens or 0))
        )


async def _reserve_configured(
    db: AsyncSession,
    row: AICredentialModelQuota,
    *,
    estimated_tokens: int = 0,
    track_concurrency: bool = True,
) -> tuple[bool, str]:
    if not row.enabled:
        return (False, "disabled")
    now = utcnow()
    rpm_reset = minute_window_expired(row, now)
    rpd_reset = day_window_expired(row, now)
    tpm_reset = tpm_window_expired(row, now)
    rpm_usage = 0 if rpm_reset else row.rpm_usage
    rpd_usage = 0 if rpd_reset else row.rpd_usage
    tpm_usage = 0 if tpm_reset else (row.tpm_usage or 0)
    tpm_reserved = 0 if tpm_reset else (row.tpm_reserved or 0)
    active_conc = max(0, row.active_concurrency or 0)

    eff_rpm = effective_rpm_limit(row)
    eff_tpm = effective_tpm_limit(row)

    if eff_rpm is not None and rpm_usage >= eff_rpm:
        return (False, "rpm")
    if row.rpd_limit is not None and rpd_usage >= row.rpd_limit:
        return (False, "rpd")
    if eff_tpm is not None and (tpm_usage + tpm_reserved + estimated_tokens) > eff_tpm:
        return (False, "tpm")
    if row.concurrency_limit is not None and active_conc >= row.concurrency_limit:
        return (False, "concurrency")

    if eff_rpm is not None or row.rpm_limit is not None or row.quota_mode == "adaptive":
        if rpm_reset:
            row.rpm_window_start = now
            row.rpm_usage = 1
        else:
            row.rpm_usage = rpm_usage + 1
    if row.rpd_limit is not None:
        if rpd_reset:
            row.rpd_window_start = now
            row.rpd_usage = 1
        else:
            row.rpd_usage = rpd_usage + 1
    if tpm_reset:
        row.tpm_window_start = now
        row.tpm_usage = 0
        row.tpm_reserved = estimated_tokens
    else:
        row.tpm_usage = tpm_usage
        row.tpm_reserved = tpm_reserved + estimated_tokens
    if track_concurrency:
        row.active_concurrency = active_conc + 1
    row.updated_at = now
    await db.commit()
    return (True, "")


async def quota_retry_after_seconds(
    db: AsyncSession, credential_id: str, model_id: str, reason: str
) -> float:
    """Seconds until the same key's blocked dimension opens again.

    RPM/TPM use a 60-second window, RPD a rolling 24-hour window. Concurrency
    releases as soon as an in-flight request settles, so callers poll briefly.
    """

    if reason == "concurrency":
        return 0.25
    row = await get_quota(db, credential_id, model_id)
    if row is None:
        return 1.0
    now = utcnow()
    if reason == "rpm":
        if minute_window_expired(row, now):
            return 0.0
        start = _as_utc(row.rpm_window_start)
        if start is None:
            return 1.0
        return max(0.05, (start + timedelta(seconds=MINUTE_SECONDS) - now).total_seconds())
    if reason == "tpm":
        if tpm_window_expired(row, now):
            return 0.0
        start = _as_utc(row.tpm_window_start)
        if start is None:
            return 1.0
        return max(0.05, (start + timedelta(seconds=MINUTE_SECONDS) - now).total_seconds())
    if reason == "rpd":
        if day_window_expired(row, now):
            return 0.0
        start = _as_utc(row.rpd_window_start)
        if start is None:
            return 1.0
        return max(0.05, (start + timedelta(days=1) - now).total_seconds())
    return 1.0


async def reconcile_quota(
    db: AsyncSession,
    credential_id: str,
    model_id: str,
    *,
    reserved_tokens: int = 0,
    actual_tokens: int | None = None,
    release_concurrency: bool = True,
    response_headers: dict[str, str] | None = None,
    succeeded: bool = True,
    rate_limited: bool = False,
    provider_key: str | None = None,
) -> None:
    """Release reservation/concurrency and reconcile actual token usage & headers."""

    async with _reservation_lock(credential_id, model_id):
        row = await get_quota(db, credential_id, model_id, for_update=True)
        if row is None:
            return
        now = utcnow()
        if tpm_window_expired(row, now):
            row.tpm_window_start = now
            row.tpm_usage = 0
            row.tpm_reserved = 0
        else:
            row.tpm_reserved = max(0, (row.tpm_reserved or 0) - max(0, int(reserved_tokens or 0)))

        if actual_tokens is not None and actual_tokens > 0:
            if row.tpm_window_start is None:
                row.tpm_window_start = now
            row.tpm_usage = max(0, (row.tpm_usage or 0) + int(actual_tokens))

        if release_concurrency:
            row.active_concurrency = max(0, (row.active_concurrency or 0) - 1)

        # RPM/RPD count successful dispatches only. The reservation made a
        # provisional increment so concurrent requests cannot oversubscribe;
        # a failed/traffic/overload/transient attempt rolls that increment back.
        if not succeeded:
            eff_rpm = effective_rpm_limit(row)
            if (
                (eff_rpm is not None or row.rpm_limit is not None or row.quota_mode == "adaptive")
                and not minute_window_expired(row, now)
            ):
                row.rpm_usage = max(0, (row.rpm_usage or 0) - 1)
            if row.rpd_limit is not None and not day_window_expired(row, now):
                row.rpd_usage = max(0, (row.rpd_usage or 0) - 1)

        parsed_headers = parse_rate_limit_headers(response_headers, provider_key)
        if parsed_headers:
            row.header_limits_json = json.dumps(parsed_headers, separators=(",", ":"))
            if row.quota_mode == "automatic":
                if "rpm_limit" in parsed_headers and row.rpm_limit is None:
                    row.rpm_limit = parsed_headers["rpm_limit"]
                if "rpd_limit" in parsed_headers and row.rpd_limit is None:
                    row.rpd_limit = parsed_headers["rpd_limit"]
                if "tpm_limit" in parsed_headers and row.tpm_limit is None:
                    row.tpm_limit = parsed_headers["tpm_limit"]

        if row.quota_mode == "adaptive":
            if rate_limited:
                if row.rpm_limit is None:
                    observed = max(1, (row.rpm_usage or 2) - 1)
                    row.adaptive_rpm_limit = (
                        min(row.adaptive_rpm_limit, observed)
                        if row.adaptive_rpm_limit
                        else max(1, observed)
                    )
                if row.tpm_limit is None and (row.tpm_usage or 0) > 0:
                    observed_tpm = max(1000, int((row.tpm_usage or 0) * 0.8))
                    row.adaptive_tpm_limit = (
                        min(row.adaptive_tpm_limit, observed_tpm)
                        if row.adaptive_tpm_limit
                        else observed_tpm
                    )
            elif succeeded:
                if row.rpm_limit is None and row.adaptive_rpm_limit:
                    row.adaptive_rpm_limit = row.adaptive_rpm_limit + 1
                if row.tpm_limit is None and row.adaptive_tpm_limit:
                    row.adaptive_tpm_limit = int(row.adaptive_tpm_limit * 1.1)

        row.updated_at = now
        await db.commit()


async def _track_hint_usage(
    db: AsyncSession,
    row: AICredentialModelQuota | None,
    credential_id: str,
    model_id: str,
    *,
    estimated_tokens: int = 0,
) -> tuple[bool, str]:
    """Count a request against the model's advertised RPM/RPD, never rejecting."""

    from app.ai import catalog

    rpm_hint, rpd_hint = await model_rate_hint(db, model_id)
    tpm_hint = await model_tpm_hint(db, model_id)
    if rpm_hint is None and rpd_hint is None and tpm_hint is None and estimated_tokens <= 0:
        if row is not None and row.advisory:
            await db.delete(row)
            await db.commit()
        return (True, "")
    now = utcnow()
    if row is None:
        model = await db.get(AIModel, model_id)
        row = AICredentialModelQuota(
            id=new_uuid(),
            project_id=get_project_id(db),
            provider_key=catalog.normalized_provider_key(model.provider_key if model else ""),
            credential_id=credential_id,
            model_id=model_id,
            rpm_limit=rpm_hint,
            rpd_limit=rpd_hint,
            tpm_limit=tpm_hint,
            enabled=True,
            advisory=True,
            created_at=now,
        )
        db.add(row)
        await db.flush()
    else:
        row.advisory = True
        row.enabled = True
        row.rpm_limit = rpm_hint
        row.rpd_limit = rpd_hint
        if row.tpm_limit is None and tpm_hint is not None:
            row.tpm_limit = tpm_hint
    rpm_reset = minute_window_expired(row, now)
    rpd_reset = day_window_expired(row, now)
    rpm_usage = 0 if rpm_reset else row.rpm_usage
    rpd_usage = 0 if rpd_reset else row.rpd_usage
    if row.rpm_limit is not None:
        if rpm_reset:
            row.rpm_window_start = now
        row.rpm_usage = rpm_usage + 1
    if row.rpd_limit is not None:
        if rpd_reset:
            row.rpd_window_start = now
        row.rpd_usage = rpd_usage + 1
    if estimated_tokens > 0:
        if tpm_window_expired(row, now):
            row.tpm_window_start = now
            row.tpm_usage = 0
            row.tpm_reserved = estimated_tokens
        else:
            row.tpm_reserved = (row.tpm_reserved or 0) + estimated_tokens
    row.updated_at = now
    await db.commit()
    return (True, "")


async def exhausted_credential_ids(
    db: AsyncSession, provider_key: str, model_id: str, *, estimated_tokens: int = 0
) -> set[str]:
    """Credential ids at their RPM, RPD, TPM, or concurrency limit for *model_id*."""

    from app.ai import catalog

    now = utcnow()
    stmt = select(AICredentialModelQuota).where(
        AICredentialModelQuota.project_id == get_project_id(db),
        AICredentialModelQuota.provider_key == catalog.normalized_provider_key(provider_key),
        AICredentialModelQuota.model_id == model_id,
    )
    exhausted: set[str] = set()
    for row in (await db.scalars(stmt)).all():
        if row.advisory:
            continue
        if not row.enabled:
            exhausted.add(row.credential_id)
            continue
        eff_rpm = effective_rpm_limit(row)
        eff_tpm = effective_tpm_limit(row)
        rpm_blocked = eff_rpm is not None and not minute_window_expired(row, now) and row.rpm_usage >= eff_rpm
        rpd_blocked = row.rpd_limit is not None and not day_window_expired(row, now) and row.rpd_usage >= row.rpd_limit
        tpm_blocked = (
            eff_tpm is not None
            and not tpm_window_expired(row, now)
            and ((row.tpm_usage or 0) + (row.tpm_reserved or 0) + max(0, estimated_tokens)) > eff_tpm
        )
        conc_blocked = row.concurrency_limit is not None and (row.active_concurrency or 0) >= row.concurrency_limit
        if rpm_blocked or rpd_blocked or tpm_blocked or conc_blocked:
            exhausted.add(row.credential_id)
    return exhausted


async def usage_by_credential(
    db: AsyncSession, provider_key: str, model_id: str
) -> dict[str, dict[str, Any]]:
    """Live quota/hint usage keyed by credential id for one provider + model."""

    from app.ai import catalog

    stmt = select(AICredentialModelQuota).where(
        AICredentialModelQuota.project_id == get_project_id(db),
        AICredentialModelQuota.provider_key == catalog.normalized_provider_key(provider_key),
        AICredentialModelQuota.model_id == model_id,
    )
    return {row.credential_id: quota_view(row) for row in (await db.scalars(stmt)).all()}


# ── Project-level (Google AI Studio project) quota enforcement ────────────────
# All credentials from the same Google project share one budget. These functions
# atomically reserve and reconcile project-level RPM/RPD/TPM so that no Worker
# or backend instance can dispatch a request through an exhausted project.


def project_minute_window_expired(row, now: datetime) -> bool:
    start = _as_utc(row.project_rpm_window_start)
    return start is None or (now - start) >= timedelta(seconds=MINUTE_SECONDS)


def project_tpm_window_expired(row, now: datetime) -> bool:
    start = _as_utc(row.project_tpm_window_start)
    return start is None or (now - start) >= timedelta(seconds=MINUTE_SECONDS)


def project_day_window_expired(row, now: datetime) -> bool:
    start = _as_utc(row.project_rpd_window_start)
    return start is None or (now - start) >= timedelta(days=1)


async def get_project_quota(
    db: AsyncSession, provider_project_id: str, model_id: str, *, for_update: bool = False
) -> AIProjectModelQuota | None:
    """Read the project-level quota row for (provider_project_id, model_id)."""
    stmt = select(AIProjectModelQuota).where(
        AIProjectModelQuota.provider_project_id == provider_project_id,
        AIProjectModelQuota.model_id == model_id,
    )
    if for_update:
        try:
            dialect = db.get_bind().dialect.name
        except Exception:  # pragma: no cover - defensive
            dialect = ""
        if dialect in {"postgresql", "postgres"}:
            stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def set_project_quota(
    db: AsyncSession,
    *,
    provider_key: str,
    provider_project_id: str,
    model_id: str,
    project_rpm_limit: int | None = None,
    project_rpd_limit: int | None = None,
    project_tpm_limit: int | None = None,
    enabled: bool = True,
) -> AIProjectModelQuota:
    """Create or update the configured limits for a (provider_project_id, model_id) pair.

    Editing limits never resets live usage counters. A non-positive limit is
    stored as NULL (unknown/unconfigured).
    """
    row = await get_project_quota(db, provider_project_id, model_id)
    if row is None:
        row = AIProjectModelQuota(
            id=new_uuid(),
            project_id=get_project_id(db),
            provider_key=provider_key,
            provider_project_id=provider_project_id,
            model_id=model_id,
            created_at=utcnow(),
        )
        db.add(row)
    row.project_rpm_limit = _positive_int(project_rpm_limit)
    row.project_rpd_limit = _positive_int(project_rpd_limit)
    row.project_tpm_limit = _positive_int(project_tpm_limit)
    row.enabled = bool(enabled)
    row.updated_at = utcnow()
    await db.commit()
    return row


async def reserve_project_quota(
    db: AsyncSession,
    provider_project_id: str,
    model_id: str,
    *,
    estimated_tokens: int = 0,
) -> tuple[bool, str]:
    """Atomically check and reserve project-level RPM, RPD and TPM budget.

    Returns ``(ok, reason)`` where ``reason`` is ``""`` on success, otherwise
    ``"rpm"``, ``"rpd"``, ``"tpm"`` or ``"exhausted"``.

    The row is locked (Postgres ``FOR UPDATE``) so concurrent reservations
    cannot oversubscribe a configured limit. SQLite serializes writers.
    """
    est = max(0, int(estimated_tokens or 0))
    async with _reservation_lock(f"project:{provider_project_id}", model_id):
        row = await get_project_quota(db, provider_project_id, model_id, for_update=True)
        if row is None or not row.enabled:
            return (True, "")
        if row.advisory:
            # Advisory rows track usage but never reject.
            await _track_project_hint_usage(db, row, est)
            return (True, "")
        now = utcnow()
        rpm_reset = project_minute_window_expired(row, now)
        rpd_reset = project_day_window_expired(row, now)
        tpm_reset = project_tpm_window_expired(row, now)
        rpm_usage = 0 if rpm_reset else row.project_rpm_usage
        rpd_usage = 0 if rpd_reset else row.project_rpd_usage
        tpm_usage = 0 if tpm_reset else (row.project_tpm_usage or 0)
        tpm_reserved = 0 if tpm_reset else (row.project_tpm_reserved or 0)

        eff_rpm = row.project_rpm_limit
        eff_tpm = row.project_tpm_limit

        # If the project is currently marked exhausted, check whether the reset
        # window has passed. If not, reject immediately.
        if (
            row.project_quota_exhausted_at is not None
            and row.project_quota_reset_at is not None
            and now < row.project_quota_reset_at
        ):
            # Determine which limit caused exhaustion for the reason string.
            if (
                eff_rpd := row.project_rpd_limit
            ) is not None and not rpd_reset and rpd_usage >= eff_rpd:
                return (False, "rpd")
            if eff_rpm is not None and not rpm_reset and rpm_usage >= eff_rpm:
                return (False, "rpm")
            if eff_tpm is not None and not tpm_reset and (tpm_usage + tpm_reserved + est) > eff_tpm:
                return (False, "tpm")
            # Reset window may have passed even though the timestamp says otherwise;
            # fall through to re-check limits below.
        if eff_rpm is not None and rpm_usage >= eff_rpm:
            row.project_quota_exhausted_at = now
            row.project_quota_reset_at = now + timedelta(seconds=60)
            await db.commit()
            return (False, "rpm")
        if row.project_rpd_limit is not None and rpd_usage >= row.project_rpd_limit:
            row.project_quota_exhausted_at = now
            row.project_quota_reset_at = now + timedelta(days=1)
            await db.commit()
            return (False, "rpd")
        if eff_tpm is not None and (tpm_usage + tpm_reserved + est) > eff_tpm:
            row.project_quota_exhausted_at = now
            row.project_quota_reset_at = now + timedelta(seconds=60)
            await db.commit()
            return (False, "tpm")

        # Reserve budget.
        if row.project_rpm_limit is not None:
            if rpm_reset:
                row.project_rpm_window_start = now
                row.project_rpm_usage = 1
            else:
                row.project_rpm_usage = rpm_usage + 1
        if row.project_rpd_limit is not None:
            if rpd_reset:
                row.project_rpd_window_start = now
                row.project_rpd_usage = 1
            else:
                row.project_rpd_usage = rpd_usage + 1
        if row.project_tpm_limit is not None:
            if tpm_reset:
                row.project_tpm_window_start = now
                row.project_tpm_usage = 0
                row.project_tpm_reserved = est
            else:
                row.project_tpm_usage = tpm_usage
                row.project_tpm_reserved = tpm_reserved + est
        # Clear exhaustion flag once budget is available again.
        row.project_quota_exhausted_at = None
        row.project_quota_reset_at = None
        row.updated_at = now
        await db.commit()
        return (True, "")


async def _track_project_hint_usage(
    db: AsyncSession, row: AIProjectModelQuota, estimated_tokens: int
) -> None:
    """Count a request against the model's advertised project-level RPM/RPD, never rejecting."""
    from app.ai import catalog

    # For advisory rows, we use model-level hints if project limits aren't configured.
    rpm_hint = row.project_rpm_limit
    rpd_hint = row.project_rpd_limit
    tpm_hint = row.project_tpm_limit
    if rpm_hint is None and rpd_hint is None and tpm_hint is None and estimated_tokens <= 0:
        return
    now = utcnow()
    rpm_reset = project_minute_window_expired(row, now)
    rpd_reset = project_day_window_expired(row, now)
    tpm_reset = project_tpm_window_expired(row, now)
    if row.project_rpm_limit is not None:
        if rpm_reset:
            row.project_rpm_window_start = now
        row.project_rpm_usage = (row.project_rpm_usage or 0) + 1
    if row.project_rpd_limit is not None:
        if rpd_reset:
            row.project_rpd_window_start = now
        row.project_rpd_usage = (row.project_rpd_usage or 0) + 1
    if estimated_tokens > 0 and row.project_tpm_limit is not None:
        if tpm_reset:
            row.project_tpm_window_start = now
            row.project_tpm_usage = 0
            row.project_tpm_reserved = estimated_tokens
        else:
            row.project_tpm_usage = (row.project_tpm_usage or 0)
            row.project_tpm_reserved = (row.project_tpm_reserved or 0) + estimated_tokens
    row.updated_at = now
    await db.commit()


async def reconcile_project_quota(
    db: AsyncSession,
    provider_project_id: str,
    model_id: str,
    *,
    reserved_tokens: int = 0,
    actual_tokens: int | None = None,
    succeeded: bool = True,
    rate_limited: bool = False,
) -> None:
    """Release reservation and reconcile actual project-level token usage."""
    async with _reservation_lock(f"project:{provider_project_id}", model_id):
        row = await get_project_quota(db, provider_project_id, model_id, for_update=True)
        if row is None or not row.enabled:
            return
        now = utcnow()
        if project_tpm_window_expired(row, now):
            row.project_tpm_window_start = now
            row.project_tpm_usage = 0
            row.project_tpm_reserved = 0
        else:
            row.project_tpm_reserved = max(0, (row.project_tpm_reserved or 0) - max(0, int(reserved_tokens or 0)))
        if actual_tokens is not None and actual_tokens > 0:
            if row.project_tpm_window_start is None:
                row.project_tpm_window_start = now
            row.project_tpm_usage = (row.project_tpm_usage or 0) + int(actual_tokens)
        if not succeeded:
            if row.project_rpm_limit is not None and not project_minute_window_expired(row, now):
                row.project_rpm_usage = max(0, (row.project_rpm_usage or 0) - 1)
            if row.project_rpd_limit is not None and not project_day_window_expired(row, now):
                row.project_rpd_usage = max(0, (row.project_rpd_usage or 0) - 1)
        row.updated_at = now
        await db.commit()


async def is_project_quota_exhausted(
    db: AsyncSession, provider_project_id: str, model_id: str, *, estimated_tokens: int = 0
) -> bool:
    """Return True if the project is currently at its RPM/RPD/TPM limit for *model_id*."""
    ok, reason = await reserve_project_quota(
        db, provider_project_id, model_id, estimated_tokens=estimated_tokens
    )
    # reserve_project_quota increments counters on success; we must undo that
    # dry-run increment so it doesn't count against the real budget.
    if ok:
        async with _reservation_lock(f"project:{provider_project_id}", model_id):
            row = await get_project_quota(db, provider_project_id, model_id, for_update=True)
            if row is not None and row.project_rpm_limit is not None:
                row.project_rpm_usage = max(0, (row.project_rpm_usage or 0) - 1)
            if row is not None and row.project_rpd_limit is not None:
                row.project_rpd_usage = max(0, (row.project_rpd_usage or 0) - 1)
            if row is not None and row.project_tpm_limit is not None:
                row.project_tpm_reserved = max(0, (row.project_tpm_reserved or 0) - max(0, estimated_tokens))
            row.updated_at = utcnow()
            await db.commit()
    return not ok
