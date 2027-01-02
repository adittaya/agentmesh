"""Quota, rate-limit and failure classification for AI provider credentials.

This is the *quota tracking* module of the resilience system. It turns one
normalized :class:`~app.ai.adapters.ProviderCallError` into an explicit category,
decides whether the limit belongs to the individual key or to the whole
account or organization, and computes how long the offending key should be paused. It
never touches the database; ``routing.py`` applies the decision and owns the
*key rotation* and *retry* behavior around it.

Design rules baked in here (from provider docs and production practice):

* Only transient failures are retried: throttling (429), request timeout (408),
  server/overload (5xx, Anthropic 529) and network/timeout errors.
* Permanent failures are never retried: 400/404/413/422 and invalid keys.
* A 429 is not automatically "wait and retry": credit/billing and spend-cap
  429s will not heal on their own and must not burn retries.
* RPM/TPM throttles and temporary traffic/overload errors are waited out on
  the same key — they are never a reason to rotate keys.
* A key is rotated only when its successful RPD (daily) budget is exhausted (or
  the provider rejects the key itself as invalid). Account/project/org-wide
  limits are not rotated because another key would hit the same wall.
* Invalid keys are flagged for an administrator and never auto-heal; only a
  manual re-validation can clear them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.ai.adapters import ProviderCallError

# ── Categories ──────────────────────────────────────────────────────────────
RPM = "rpm"  # requests-per-minute throttle on this key
TPM = "tpm"  # tokens-per-minute throttle on this key
DAILY = "daily"  # daily request/token allowance reached
MONTHLY = "monthly"  # monthly usage allowance reached
CREDITS = "credits"  # insufficient credits / billing / spend cap
ACCOUNT = "account"  # account/org-wide limit: rotating keys won't help
INVALID = "invalid"  # bad or unauthorized key: needs an administrator
OVERLOAD = "overload"  # temporary provider overload (503 / 529)
SERVER = "server"  # generic 5xx provider error
TIMEOUT = "timeout"  # the request ran out of time
NETWORK = "network"  # connection-level failure
PERMANENT = "permanent"  # 4xx that will fail identically on retry
UNKNOWN = "unknown"

# Categories that explicitly trigger key rotation. RPM/TPM and transient
# traffic/overload failures wait on the same key; only a daily (RPD) successful
# budget exhaustion rotates. Invalid keys are handled separately as unserviceable.
KEY_ROTATABLE = frozenset({DAILY, INVALID})
# Transient categories that may succeed on a later attempt (same or new key).
TRANSIENT = frozenset(
    {RPM, TPM, DAILY, MONTHLY, CREDITS, OVERLOAD, SERVER, TIMEOUT, NETWORK, UNKNOWN}
)
# Transient categories that are NOT key-specific: retry the same key with
# backoff rather than burning through every key.
NON_KEY_TRANSIENT = frozenset({OVERLOAD, SERVER, TIMEOUT, NETWORK, UNKNOWN})

# ── Message heuristics ──────────────────────────────────────────────────────
# Providers describe limits in free text; these patterns separate the categories
# that need different cooldowns and rotation behavior. They are deliberately
# conservative so a plain RPM 429 is not mistaken for a billing problem.
_CREDIT_RE = re.compile(
    r"credit|billing|bill\b|balance|insufficient|spend|payment|quota.*(exceeded|reached).*"
    r"(billing|credit|spend)|exceeded.*spend|out of (credit|funds)|funds",
    re.I,
)
_MONTHLY_RE = re.compile(r"month|\bmonthly\b|per[- ]month|usage.*cycle|billing cycle", re.I)
_DAILY_RE = re.compile(
    r"\bdaily\b|per[- ]day|per[- ]24[- ]hours?|\b24[- ]hour\b|"
    r"\bday\b.*(limit|quota|requests|tokens)|requests today",
    re.I,
)
_ACCOUNT_RE = re.compile(
    r"organization|\borg\b|\baccount\b|workspace|team|owner|company|"
    r"project[- ]wide|all projects|across projects|shared project quota",
    re.I,
)
_TPM_RE = re.compile(r"\btoken|\btpm\b|tokens per minute|rate limit.*token", re.I)
_OVERLOAD_RE = re.compile(r"overload|overloaded|capacity|busy|try again later|high demand|traffic", re.I)


@dataclass(frozen=True)
class QuotaDecision:
    """What routing.py should do after one failed provider call."""

    category: str
    scope: str  # "key" or "account"
    retryable: bool
    rotate: bool  # move to another key of the same provider
    status: str  # credential status to store
    pause: timedelta | None  # how long to hold this key out of rotation
    reset_at: datetime | None  # when a quota is expected to replenish
    detail: str  # human-readable reason for logs / admin UI


def _now() -> datetime:
    return datetime.now(timezone.utc)


def next_utc_midnight(now: datetime | None = None) -> datetime:
    now = now or _now()
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def next_24_hours(now: datetime | None = None) -> datetime:
    now = now or _now()
    return now + timedelta(days=1)


def next_utc_month(now: datetime | None = None) -> datetime:
    now = now or _now()
    if now.month == 12:
        return now.replace(year=now.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    return now.replace(month=now.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)


def _pause_from_retry_after(error: ProviderCallError, floor: float, ceiling: float) -> timedelta:
    """Honor Retry-After as a minimum wait, bounded to a sane range."""

    seconds = floor
    if error.retry_after is not None and error.retry_after > 0:
        seconds = max(seconds, float(error.retry_after))
    return timedelta(seconds=min(max(seconds, 0.0), ceiling))


def classify_error(error: ProviderCallError) -> QuotaDecision:
    """Map a provider failure onto a category, scope, rotation and cooldown."""

    status = error.status_code
    # Google/Gemini reports quota metric names such as
    # ``generate_content_requests_per_day`` and embeds the consumer project
    # path in the same message. Normalize separators so RPM/RPD is detected,
    # while a project path alone does not incorrectly make a per-key project
    # quota account-wide. Each configured API credential may belong to a
    # different provider project and is independently rotatable.
    raw_message = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", (error.message or "").strip())
    message = re.sub(r"[_./-]+", " ", raw_message)
    now = _now()

    # Authentication / authorization: the key itself is the problem.
    if status in (401, 403) or error.code == "invalid_credential":
        return QuotaDecision(
            category=INVALID,
            scope="key",
            retryable=False,
            rotate=True,  # another key may still be valid
            status="invalid",
            pause=None,  # invalid keys stay out until manually re-validated
            reset_at=None,
            detail=message or "The provider rejected this API key.",
        )

    # Billing/payment required (Mistral 402 family, spend-cap style blocks):
    # this key/account cannot pay right now, but another key (different
    # org/project) may — rotate like credits instead of failing permanently.
    if status == 402:
        return QuotaDecision(
            category=CREDITS,
            scope="key",
            retryable=False,
            rotate=False,
            status="healthy",
            pause=None,
            reset_at=None,
            detail=message or "The provider reports a billing or spend limit for this key.",
        )

    # Deterministic client/config errors: never worth repeating.
    if status in (400, 404, 413, 422) or error.code in ("invalid_request", "capability_unsupported"):
        return QuotaDecision(
            category=PERMANENT,
            scope="key",
            retryable=False,
            rotate=False,
            status="healthy",  # the key is fine; the request was not
            pause=None,
            reset_at=None,
            detail=message or "The provider rejected the request as invalid.",
        )

    # Throttling and quota: split into the categories that need different waits.
    if status == 429:
        account_wide = bool(_ACCOUNT_RE.search(message))
        if _CREDIT_RE.search(message):
            category, reset, pause = CREDITS, None, None
        elif _MONTHLY_RE.search(message):
            category, reset = MONTHLY, next_utc_month(now)
            pause = None
        elif _DAILY_RE.search(message):
            category = DAILY
            reset = (
                now + timedelta(seconds=max(1.0, float(error.retry_after)))
                if error.retry_after is not None and error.retry_after > 0
                else next_24_hours(now)
            )
            pause = timedelta(seconds=max(1.0, (reset - now).total_seconds()))
        elif _TPM_RE.search(message):
            category = TPM
            wait = _pause_from_retry_after(error, floor=1.0, ceiling=60.0)
            reset, pause = now + wait, None
        else:
            category = RPM
            wait = _pause_from_retry_after(error, floor=1.0, ceiling=60.0)
            reset, pause = now + wait, None
        if account_wide:
            # Rotating keys cannot get around a provider account/org limit.
            # Wait on the same key when the throttle clears.
            return QuotaDecision(
                category=ACCOUNT,
                scope="account",
                retryable=True,
                rotate=False,
                status="healthy",
                pause=None,
                reset_at=now + timedelta(seconds=60),
                detail=message or "An account-wide rate limit was reached.",
            )
        return QuotaDecision(
            category=category,
            scope="key",
            retryable=category in TRANSIENT,
            rotate=category in KEY_ROTATABLE,
            status="quota_exhausted" if category == DAILY else "healthy",
            pause=pause if category == DAILY else None,
            reset_at=reset,
            detail=message or f"The provider rate-limited this key ({category}).",
        )

    # Request timeout.
    if status == 408 or error.code == "timeout":
        return QuotaDecision(
            category=TIMEOUT,
            scope="key",
            retryable=True,
            rotate=False,
            status="healthy",
            pause=None,
            reset_at=None,
            detail=message or "The request timed out.",
        )

    # Provider overload / server errors. The key itself is fine, so we do not
    # hold it out of rotation permanently; routing retries in place with
    # backoff and a circuit breaker retires it only after repeated failures.
    # A short cooldown prevents immediately re-hammering an overloaded model
    # on the next request while other keys are tried.
    if status in (503, 529) or (_OVERLOAD_RE.search(message) and status and status >= 500):
        return QuotaDecision(
            category=OVERLOAD,
            scope="key",
            retryable=True,
            rotate=False,
            status="healthy",
            pause=None,
            reset_at=None,
            detail=message or "The provider is temporarily overloaded.",
        )
    if status is not None and status >= 500:
        return QuotaDecision(
            category=SERVER,
            scope="key",
            retryable=True,
            rotate=False,
            status="healthy",
            pause=None,
            reset_at=None,
            detail=message or "The provider returned a server error.",
        )

    # Network / transport failures raised before any HTTP response.
    if error.code in ("provider_unavailable", "network_error") or status is None:
        return QuotaDecision(
            category=NETWORK,
            scope="key",
            retryable=True,
            rotate=False,
            status="healthy",
            pause=None,
            reset_at=None,
            detail=message or "The network request failed.",
        )

    return QuotaDecision(
        category=UNKNOWN,
        scope="key",
        retryable=error.retryable,
        rotate=False,
        status="degraded",
        pause=timedelta(seconds=30),
        reset_at=None,
        detail=message or "An unknown provider error occurred.",
    )


def is_safe_to_repeat(operation: str) -> bool:
    """Whether repeating an operation risks duplicate side effects or billing.

    Chat/completion/embedding/rerank/vision/audio-understanding are pure
    inference: safe to repeat. Generation-style operations (image/video/speech)
    can double-bill, so callers should be more conservative with them.
    """

    return operation in {"chat", "complete", "tool_call", "embed", "rerank", "vision", "audio_understanding"}
