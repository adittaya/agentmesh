"""Model resolution, key rotation, retries and cross-provider failover.

Hard isolation rule: for a provider-based instance every candidate is filtered
to ``instance.provider_key`` and every credential is filtered by both
``provider_key`` and project. Cross-provider failover is only ever considered
for universal instances whose configuration permits it.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import catalog, limits, quota
from app.ai.adapters import ProviderCallError, ProviderResponse, call_provider
from app.ai.capabilities import normalize_capabilities, required_for_operation
from app.ai.discovery import DiscoveryError, discover_models
from app.ai.models import AIProviderCredential, AIProjectModelQuota, MCPInstance, UniversalAlias
from app.ai.quota import QuotaDecision
from app.ai.registry import get_provider
from app.security import decrypt_secret

logger = logging.getLogger(__name__)

ROUTING_POLICIES = (
    "priority",
    "round_robin",
    "lowest_cost",
    "lowest_latency",
    "health_based",
    "automatic_failover",
)
# API keys have no priority list: every account of a provider is an equal
# rotation member. Order comes from the rotation mode plus the model's
# provider-advertised RPM/RPD hints, and the provider's own 429s decide which
# key is actually exhausted.
CREDENTIAL_ROTATIONS = ("round_robin", "health_based")


class RoutingError(Exception):
    def __init__(self, message: str, code: str = "model_unavailable") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


@dataclass
class Candidate:
    model_id: str
    provider_key: str
    provider_model_id: str
    priority: int
    alias: str
    assignment_id: str | None
    implementation_id: str | None
    required_capabilities: list[str]
    input_cost: float = 0.0
    output_cost: float = 0.0
    model_health: str = "healthy"
    # Model-profile preferences. When a candidate comes from a profile these
    # pin the credential, the default variant and an optional base URL override.
    profile_id: str | None = None
    credential_id: str | None = None
    variant: str = ""
    base_url_override: str = ""
    # The active provider project for this profile (e.g. Google AI Studio
    # project, OpenAI organization). When set, only credentials matching this
    # provider project are eligible.
    provider_project_id: str | None = None

    @property
    def cost(self) -> float:
        return self.input_cost + self.output_cost


@dataclass
class RoutedResult:
    response: ProviderResponse
    provider_key: str
    model_id: str
    requested_model: str
    credential_id: str | None
    alias: str
    attempts: list[dict[str, Any]]
    context: dict[str, Any] | None = None


def config_of(instance: MCPInstance) -> dict[str, Any]:
    return catalog.loads(instance.config_json, {})


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded retry settings for transient provider failures."""

    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 8.0
    deadline: float = 30.0

    @classmethod
    def from_settings(cls, settings: dict[str, Any]) -> "RetryPolicy":
        def _num(key: str, default: float) -> float:
            try:
                value = float(settings.get(key))
            except (TypeError, ValueError):
                return default
            return value if value > 0 else default

        return cls(
            max_attempts=max(1, min(int(_num("retry_max_attempts", 3)), 6)),
            base_delay=_num("retry_base_delay", 0.5),
            max_delay=_num("retry_max_delay", 8.0),
            deadline=_num("retry_deadline", 30.0),
        )


def backoff_delay(attempt: int, error: ProviderCallError, policy: RetryPolicy) -> float:
    """Exponential backoff with jitter; honors Retry-After as a minimum."""

    if error.retry_after is not None and error.retry_after > 0:
        return min(policy.max_delay, float(error.retry_after)) + random.uniform(0, 0.5)
    cap = min(policy.max_delay, policy.base_delay * (2**attempt))
    return random.uniform(0, cap) if cap > 0 else 0.1


def _provider_allowed(instance: MCPInstance, provider_key: str) -> bool:
    if instance.instance_type == "provider":
        return provider_key == instance.provider_key
    return provider_key in catalog.loads(instance.provider_keys_json, [])


async def _latency_by_model(db: AsyncSession) -> dict[str, float]:
    from app.ai.models import AIUsageRecord

    rows = (
        await db.scalars(
            select(AIUsageRecord).where(AIUsageRecord.project_id == catalog.get_project_id(db))
        )
    ).all()
    totals: dict[str, list[int]] = {}
    for row in rows:
        if row.latency_ms is None or not row.model_id:
            continue
        totals.setdefault(row.model_id, []).append(row.latency_ms)
    return {key: sum(values) / len(values) for key, values in totals.items()}


async def resolve_candidates(
    db: AsyncSession,
    instance: MCPInstance,
    requested_model: str = "",
    capability: str = "",
) -> list[Candidate]:
    """Return eligible implementations in configured routing order."""

    if not instance.enabled:
        raise RoutingError("This MCP instance is disabled.", "instance_disabled")

    models = {
        row.id: row
        for row in await catalog.list_models(db, include_disabled=False)
    }
    assignments = await catalog.list_instance_models(db, instance.id)
    candidates: list[Candidate] = []
    wanted = str(requested_model or "").strip().lower()

    alias_row: UniversalAlias | None = None
    if wanted:
        alias_row = await db.scalar(
            select(UniversalAlias).where(
                UniversalAlias.project_id == catalog.get_project_id(db),
                UniversalAlias.alias == wanted,
            )
        )

    if alias_row is not None:
        aliases = await catalog.list_aliases(db)
        record = next((item for item in aliases if item["id"] == alias_row.id), None)
        for impl in (record or {}).get("implementations", []):
            if not impl["enabled"]:
                continue
            model = models.get(impl["model_id"])
            if model is None or not _provider_allowed(instance, model.provider_key):
                continue
            candidates.append(
                Candidate(
                    model_id=model.id,
                    provider_key=model.provider_key,
                    provider_model_id=model.provider_model_id,
                    priority=int(impl["priority"]),
                    alias=alias_row.alias,
                    assignment_id=None,
                    implementation_id=impl["id"],
                    required_capabilities=normalize_capabilities(impl["required_capabilities"]),
                )
            )
    else:
        for assignment in assignments:
            if not assignment["enabled"]:
                continue
            model = models.get(assignment["model_id"])
            if model is None or not _provider_allowed(instance, model.provider_key):
                continue
            local_alias = str(assignment.get("alias") or "").strip().lower()
            if wanted and wanted not in {
                model.provider_model_id.lower(),
                model.display_name.lower(),
                local_alias,
            }:
                continue
            candidates.append(
                Candidate(
                    model_id=model.id,
                    provider_key=model.provider_key,
                    provider_model_id=model.provider_model_id,
                    priority=int(assignment["priority"]),
                    alias=local_alias,
                    assignment_id=assignment["id"],
                    implementation_id=None,
                    required_capabilities=normalize_capabilities(
                        assignment.get("required_capabilities")
                    ),
                )
            )
        # Model-profile links are the primary way an endpoint exposes models.
        # Each link can pin a specific credential, a default variant and a base
        # URL override, all carried through to execution.
        for link in await catalog.list_instance_profiles(db, instance.id):
            if not link["enabled"]:
                continue
            profile = link.get("profile") or {}
            model = models.get(profile.get("model_id"))
            if model is None or not _provider_allowed(instance, model.provider_key):
                continue
            link_alias = str(link.get("alias") or "").strip().lower()
            if wanted and wanted not in {
                model.provider_model_id.lower(),
                model.display_name.lower(),
                link_alias,
                str(profile.get("slug", "")).lower(),
                str(profile.get("name", "")).lower(),
            }:
                continue
            link_priority = int(link.get("priority") or 0)
            profile_config = profile.get("config") or {}
            candidates.append(
                Candidate(
                    model_id=model.id,
                    provider_key=model.provider_key,
                    provider_model_id=model.provider_model_id,
                    priority=link_priority if link_priority > 0 else int(profile.get("priority", 100)),
                    alias=link_alias,
                    assignment_id=None,
                    implementation_id=None,
                    required_capabilities=[],
                    profile_id=profile.get("id"),
                    credential_id=profile.get("credential_id"),
                    variant=str(profile.get("variant") or ""),
                    base_url_override=str(profile.get("base_url_override") or ""),
                    provider_project_id=profile_config.get("active_provider_project_id"),
                )
            )
        # A universal MCP's physical implementations are also declared through
        # its logical aliases. Include those when no specific model was asked
        # for so tool discovery and default routing see the same pool that an
        # agent gets when it requests an alias by name. Provider isolation is
        # still enforced by _provider_allowed above.
        if instance.instance_type == "universal" and not wanted:
            seen = {candidate.model_id for candidate in candidates}
            for record in await catalog.list_aliases(db):
                for impl in record.get("implementations", []):
                    if not impl["enabled"]:
                        continue
                    model = models.get(impl["model_id"])
                    if model is None or not _provider_allowed(instance, model.provider_key):
                        continue
                    if model.id in seen:
                        continue
                    seen.add(model.id)
                    candidates.append(
                        Candidate(
                            model_id=model.id,
                            provider_key=model.provider_key,
                            provider_model_id=model.provider_model_id,
                            priority=int(impl["priority"]),
                            alias=record["alias"],
                            assignment_id=None,
                            implementation_id=impl["id"],
                            required_capabilities=normalize_capabilities(
                                impl["required_capabilities"]
                            ),
                        )
                    )

    required = set(normalize_capabilities([capability]) if capability else ())
    eligible: list[Candidate] = []
    for candidate in candidates:
        model = models[candidate.model_id]
        spec = await catalog.resolve_provider(db, candidate.provider_key)
        if spec is None:
            continue
        if get_provider(candidate.provider_key) is None:
            custom = await catalog.get_custom_provider(db, candidate.provider_key)
            if custom is not None and not custom.enabled:
                continue
        else:
            config = await catalog.get_provider_config(db, candidate.provider_key)
            if config is not None and not config.enabled:
                continue
        capabilities = set(catalog.loads(model.capabilities_json, []))
        needed = required | set(candidate.required_capabilities)
        if needed and not needed.issubset(capabilities):
            continue
        candidate.input_cost = float(model.input_cost_per_million or 0)
        candidate.output_cost = float(model.output_cost_per_million or 0)
        candidate.model_health = "healthy" if model.enabled else "disabled"
        eligible.append(candidate)

    if not eligible:
        if capability:
            raise RoutingError(
                f"No enabled implementation supports capability '{capability}'.",
                "capability_unsupported",
            )
        raise RoutingError(
            "No enabled model implementation is available for this request.",
            "model_unavailable",
        )

    policy = instance.routing_policy
    latencies = await _latency_by_model(db) if policy == "lowest_latency" else {}
    health_rank = {"healthy": 0, "degraded": 1, "unknown": 2}
    credential_health: dict[str, str] = {}
    if policy == "health_based":
        for provider_key in {candidate.provider_key for candidate in eligible}:
            credentials = await catalog.list_credentials(db, provider_key)
            active = [row for row in credentials if row.enabled and row.status != "open"]
            credential_health[provider_key] = (
                "healthy" if any(row.status == "healthy" for row in active) else "degraded"
            )

    def sort_key(candidate: Candidate) -> tuple[Any, ...]:
        if policy == "round_robin":
            # Stable base order; rotation is applied to the sorted list below so
            # equal-priority implementations still take turns.
            return (candidate.provider_key, candidate.provider_model_id, candidate.model_id)
        if policy == "lowest_cost":
            return (candidate.cost, -candidate.priority, candidate.provider_key)
        if policy == "lowest_latency":
            return (latencies.get(candidate.model_id, float("inf")), -candidate.priority)
        if policy == "health_based":
            return (
                health_rank.get(credential_health.get(candidate.provider_key, "unknown"), 3),
                -candidate.priority,
            )
        return (-candidate.priority, candidate.provider_key, candidate.provider_model_id)

    eligible.sort(key=sort_key)
    if policy == "round_robin":
        offset = instance.round_robin_cursor % len(eligible)
        eligible = eligible[offset:] + eligible[:offset]
        instance.round_robin_cursor = (instance.round_robin_cursor + 1) % 100000
        await db.commit()
    return eligible


def is_credential_available(credential: AIProviderCredential) -> bool:
    """Whether a key can serve a request right now (used for profile pinning)."""

    from app.models import as_utc, utcnow

    if not credential.enabled or credential.status == "invalid":
        return False
    if credential.cooldown_until is not None and as_utc(credential.cooldown_until) > utcnow():
        return False
    return True


_credential_available = is_credential_available


async def select_credential(
    db: AsyncSession,
    provider_key: str,
    rotation: str = "round_robin",
    *,
    exclude: set[str] | None = None,
    model_id: str | None = None,
    provider_project_id: str | None = None,
) -> AIProviderCredential:
    """Pick an available, eligible key for exactly one provider.

    Disabled keys, keys flagged ``invalid`` (never auto-healed), keys already
    tried during this rotation, and keys still cooling down from a rate-limit or
    quota pause are all skipped. On Postgres the rows are read with a row lock so
    concurrent workers cannot both claim the same key; SQLite serializes writers
    so the lock is unnecessary there.

    When ``provider_project_id`` is provided, only credentials belonging to that
    provider project are eligible. This prevents cross-project quota
    circumvention: a profile's active provider project never falls back to
    another project's keys.

    When ``model_id`` is given and that model carries provider-reported or
    operator-entered RPM/RPD hints, accounts with remaining budget for that
    model are preferred. When every account is short on budget, the least
    recently used account serves as the verification call: if the provider
    still accepts it, the key keeps working; if the provider rejects it,
    ``apply_quota_state`` parks the key until the next daily reset and
    rotation moves on.
    """

    from app.models import as_utc, utcnow

    key = catalog.normalized_provider_key(provider_key)
    now = utcnow()
    tried = exclude or set()
    stmt = (
        select(AIProviderCredential)
        .where(
            AIProviderCredential.project_id == catalog.get_project_id(db),
            AIProviderCredential.provider_key == key,
        )
        .order_by(AIProviderCredential.created_at)
    )
    # Restrict to the profile's active provider project. When the profile has
    # no active project set (provider_project_id is None), all credentials
    # remain eligible (backward compatible).
    if provider_project_id is not None:
        stmt = stmt.where(
            AIProviderCredential.provider_project_id == provider_project_id
        )
    try:
        dialect = db.get_bind().dialect.name
    except Exception:  # pragma: no cover - defensive
        dialect = ""
    if dialect in {"postgresql", "postgres"}:
        stmt = stmt.with_for_update()
    rows = list((await db.scalars(stmt)).all())

    available: list[AIProviderCredential] = []
    for row in rows:
        if not row.enabled or row.status == "invalid" or row.id in tried:
            continue
        if row.cooldown_until is not None and as_utc(row.cooldown_until) > now:
            continue
        # A pause that has already expired makes the key eligible again; clear
        # the stale bookkeeping so a fresh failure starts from a clean state.
        if row.cooldown_until is not None:
            row.cooldown_until = None
            row.unavailable_reason = ""
            row.quota_reset_at = None
            row.status = "healthy"
            row.consecutive_failures = 0
        available.append(row)
    if not available:
        raise RoutingError(
            f"No available API key for provider '{provider_key}'.",
            "credential_unavailable",
        )
    never_used = datetime.min.replace(tzinfo=timezone.utc)

    def _time(value: Any) -> Any:
        # A key that has never been used is the least-recently-used, so it must
        # sort before keys that were used moments ago.
        return as_utc(value) if value is not None else never_used

    def order_key(row: AIProviderCredential) -> tuple[Any, ...]:
        if rotation == "health_based":
            rank = {"healthy": 0, "degraded": 1, "rate_limited": 1, "quota_exhausted": 1}
            return (rank.get(row.status, 2), _time(row.last_used_at))
        # Round-robin approximated by least-recently-used, which spreads load
        # evenly and naturally rotates through the pool. Legacy "priority"
        # configurations fall through to this same simple rotation: keys have
        # no priority list, only usage order. created_at is the stable
        # tie-breaker so a fresh pool starts with the first-added account.
        return (_time(row.last_used_at), row.request_count, _time(row.created_at))

    if model_id:
        rpm_hint, rpd_hint = await limits.model_rate_hint(db, model_id)
        if rpm_hint is not None or rpd_hint is not None:
            usage = await limits.usage_by_credential(db, provider_key, model_id)

            def _has_budget(row: AIProviderCredential) -> bool:
                entry = usage.get(row.id)
                configured = entry is not None and not entry["advisory"]
                rpm_limit = entry["rpm_limit"] if configured else rpm_hint
                rpd_limit = entry["rpd_limit"] if configured else rpd_hint
                rpm_usage = entry["rpm_usage"] if entry else 0
                rpd_usage = entry["rpd_usage"] if entry else 0
                return (rpm_limit is None or rpm_usage < rpm_limit) and (
                    rpd_limit is None or rpd_usage < rpd_limit
                )

            available.sort(key=lambda row: (0 if _has_budget(row) else 1, order_key(row)))
        else:
            available.sort(key=order_key)
    else:
        available.sort(key=order_key)

    chosen = available[0]
    chosen.last_used_at = now
    chosen.request_count += 1
    await db.commit()
    return chosen


async def mark_success(db: AsyncSession, credential: AIProviderCredential) -> None:
    """A good response fully clears a key's health state."""

    from app.models import utcnow

    credential.status = "healthy"
    credential.consecutive_failures = 0
    credential.last_error = None
    credential.cooldown_until = None
    credential.unavailable_reason = ""
    credential.quota_reset_at = None
    credential.success_count += 1
    credential.last_success_at = utcnow()
    await db.commit()


# Consecutive failures before a key that is not otherwise paused is held out of
# rotation. This is the circuit breaker for transient errors that carry no
# explicit cooldown of their own.
_CIRCUIT_BREAKER_THRESHOLD = 5


async def apply_quota_state(
    db: AsyncSession,
    credential: AIProviderCredential,
    decision: QuotaDecision,
    error: ProviderCallError,
    *,
    instance_id: str | None,
    model_id: str | None,
    park_hinted: bool = False,
) -> None:
    """Record one failed attempt and move the key to the decided state."""

    from app.models import utcnow

    credential.failure_count += 1
    credential.consecutive_failures += 1
    credential.last_error = error.message[:500]
    credential.unavailable_reason = decision.category
    credential.quota_reset_at = decision.reset_at

    if decision.category == quota.INVALID:
        # Invalid keys are never auto-healed: they stay out of rotation until an
        # administrator re-validates them.
        credential.status = "invalid"
        credential.cooldown_until = None
    elif decision.pause is not None:
        credential.status = decision.status
        credential.cooldown_until = utcnow() + decision.pause
    elif credential.consecutive_failures >= _CIRCUIT_BREAKER_THRESHOLD:
        # Repeated transient failures trip the circuit breaker even though the
        # individual errors carried no cooldown.
        credential.status = "degraded"
        seconds = min(60.0 * credential.consecutive_failures, 600.0)
        credential.cooldown_until = utcnow() + timedelta(seconds=seconds)
    else:
        # A single transient blip must not retire a healthy key.
        credential.status = "healthy"
        credential.cooldown_until = None

    # RPD rotation limit: once the same-key verification call confirms a model
    # with provider-advertised RPM/RPD hints is really exhausted for this key,
    # park it until the next UTC daily reset (~24 hours) instead of a short
    # per-minute pause. The key returns to rotation automatically after the
    # daily window rolls over. Billing, account-wide and invalid-key outcomes
    # keep their own handling.
    if park_hinted and model_id and decision.rotate and decision.category in (
        quota.RPM,
        quota.TPM,
        quota.DAILY,
        quota.MONTHLY,
    ):
        rpm_hint, rpd_hint = await limits.model_rate_hint(db, model_id)
        if rpm_hint is not None or rpd_hint is not None:
            reset = quota.next_utc_midnight()
            credential.status = "quota_exhausted"
            credential.cooldown_until = reset
            credential.quota_reset_at = reset
            credential.unavailable_reason = "rpd_rotation"

    await db.commit()
    await catalog.record_error(
        db,
        instance_id=instance_id,
        provider_key=credential.provider_key,
        credential_id=credential.id,
        model_id=model_id,
        stage="execution",
        code=error.code,
        message=error.message,
        status_code=error.status_code,
    )


async def mark_failure(
    db: AsyncSession,
    credential: AIProviderCredential,
    error: ProviderCallError,
    *,
    instance_id: str | None,
    model_id: str | None,
) -> None:
    """Classify a failure and apply the resulting key state (compat wrapper)."""

    await apply_quota_state(
        db,
        credential,
        quota.classify_error(error),
        error,
        instance_id=instance_id,
        model_id=model_id,
    )


async def check_credential(db: AsyncSession, credential: AIProviderCredential) -> tuple[bool, str]:
    """Validate one key with a real provider discovery request."""

    spec = await catalog.resolve_provider(db, credential.provider_key)
    if spec is None:
        return False, "Unknown provider."
    base_url, discovery_url = await catalog.effective_urls(db, credential.provider_key)
    try:
        await discover_models(
            spec,
            decrypt_secret(credential.secret_encrypted),
            base_url=base_url,
            discovery_url=discovery_url,
        )
    except DiscoveryError as exc:
        error = ProviderCallError(
            exc.message,
            code="invalid_credential" if exc.status_code in (401, 403) else "provider_unavailable",
            status_code=exc.status_code,
            retryable=exc.status_code != 401,
        )
        await mark_failure(db, credential, error, instance_id=None, model_id=None)
        return False, exc.message
    await mark_success(db, credential)
    return True, "Key validated."


async def execute(
    db: AsyncSession,
    instance: MCPInstance,
    operation: str,
    payload: dict[str, Any],
    *,
    requested_model: str = "",
    capability: str = "",
    variant: str = "",
    conversation_id: str = "",
    turn_id: str = "",
) -> RoutedResult:
    """Resolve, route, execute and record one unified model request.

    ``variant`` names one of the selected model's captured varieties (for
    example a reasoning-effort tier or a thinking mode). Its captured option
    patch is merged into the request options for whichever implementation ends
    up serving the call.

    When ``conversation_id`` and ``turn_id`` are supplied, the call is placed
    inside a stateful conversation turn: sticky project/credential affinity is
    preferred, generations and quota reservations are durably recorded, and
    actual usage is reconciled after completion so interrupted streams and
    failovers never lose continuity.

    Resilience happens behind the scenes so callers usually just get a result:

    * transient, non-key failures (provider overload, 5xx, timeout, network) are
      retried on the same key with exponential backoff and jitter inside a total
      deadline;
    * key-scoped limits (RPM/TPM/daily/monthly/credits) pause that key and rotate
      to another eligible key of the same provider;
    * account/org-wide limits stop rotation because another key would hit the
      same wall;
    * invalid keys are flagged for an administrator and never auto-healed;
    * permanent errors (4xx) fail immediately without consuming retries.
    """

    needed = normalize_capabilities([capability] if capability else required_for_operation(operation))
    capability_key = needed[0] if needed else ""
    candidates = await resolve_candidates(db, instance, requested_model, capability_key)
    # Keep a project and endpoint local pool of profile-backed models for
    # overload recovery. Explicit model selection remains the first choice;
    # these alternatives are added only after that model returns an overload.
    overload_fallbacks: list[Candidate] = []
    if requested_model:
        try:
            source_ids = {item.profile_id for item in candidates if item.profile_id}
            family_ids = await catalog.profile_family_ids(db, source_ids)
            for alternative in await resolve_candidates(db, instance, "", capability_key):
                if alternative.profile_id in family_ids and all(
                    alternative.model_id != current.model_id
                    or alternative.profile_id != current.profile_id
                    for current in candidates
                ):
                    overload_fallbacks.append(alternative)
        except RoutingError:
            pass
    settings = config_of(instance)
    max_candidates = max(1, min(int(settings.get("max_attempts") or len(candidates)), 10))
    rotation = str(settings.get("credential_rotation") or "round_robin")
    if rotation not in CREDENTIAL_ROTATIONS:
        rotation = "round_robin"
    failover = bool(settings.get("allow_cross_provider_failover", True))
    retry_policy = RetryPolicy.from_settings(settings)
    max_keys = max(1, min(int(settings.get("max_keys_per_model") or 8), 12))
    timeout = float(settings.get("timeout_seconds") or 45)
    deadline = time.monotonic() + retry_policy.deadline
    affinity_mode = str(settings.get("affinity_mode") or "sticky")
    if affinity_mode not in {"sticky", "floating", "manual"}:
        affinity_mode = "sticky"

    # Conversation / sticky-affinity context (optional). When conversation_id
    # and turn_id are supplied the call is placed inside a stateful turn with
    # sticky project affinity; otherwise the call behaves exactly as the legacy
    # key-rotation path.
    from app.ai import conversation as _conversation  # noqa: PLC0415

    turn_row = None
    if conversation_id and turn_id:
        turn_row = await _conversation.get_or_create_turn(
            db,
            project_id=catalog.get_project_id(db),
            conversation_id=conversation_id,
            turn_id=turn_id,
            requested_model=requested_model,
            provider_key=candidates[0].provider_key if candidates else "",
            affinity_mode=affinity_mode,
        )

    attempts: list[dict[str, Any]] = []
    first_provider = candidates[0].provider_key
    # (credential_id, model_id) pairs whose RPM/RPD quota has already been
    # reserved during this logical request. A pair is reserved at most once, so
    # internal retries never double-count against the configured quota.
    reserved_pairs: set[tuple[str, str]] = set()
    # Stateful-conversation bookkeeping: one generation row per selected
    # credential within this request, reconciled on success or failure.
    current_generation_id: str | None = None
    last_credential_id: str | None = None
    # Set when at least one key was skipped because its configured RPM/RPD
    # quota for the requested model was exhausted, so the final failure can
    # report a rate-limit outcome instead of a generic "nothing attempted".
    quota_blocked = False
    # Set when select_credential cannot find any eligible key (all in cooldown,
    # invalid, or already tried). Preserves the reason for the final error.
    credential_unavailable_reason: str | None = None

    async def _record(
        candidate: Any,
        credential_id: str | None,
        latency: int,
        status: str,
        error_code: str | None = None,
    ) -> None:
        await catalog.record_usage(
            db,
            instance_id=instance.id,
            provider_key=candidate.provider_key,
            credential_id=credential_id,
            model_id=candidate.model_id,
            requested_model=requested_model or candidate.alias or candidate.provider_model_id,
            operation=operation,
            capability=capability_key,
            status=status,
            latency_ms=latency,
            error_code=error_code,
        )

    overload_seen = False
    fallback_added = False
    candidate_queue = list(candidates[:max_candidates])
    candidate_index = 0
    while candidate_index < len(candidate_queue):
        candidate = candidate_queue[candidate_index]
        candidate_index += 1
        if time.monotonic() > deadline:
            break
        if failover is False and candidate.provider_key != first_provider:
            break
        spec = await catalog.resolve_provider(db, candidate.provider_key)
        if spec is None:
            continue
        effective_payload = payload
        # A profile pins a default variant; an explicit request overrides it.
        effective_variant = variant or candidate.variant
        if effective_variant:
            model = await catalog.get_model(db, candidate.model_id)
            if model is not None:
                params = catalog.variant_params(model, effective_variant)
                if params:
                    effective_payload = {
                        **payload,
                        "options": {**(payload.get("options") or {}), **params},
                    }
        if candidate.base_url_override:
            base_url = candidate.base_url_override.rstrip("/")
        else:
            base_url, _ = await catalog.effective_urls(db, candidate.provider_key)

        # Carry the serving model's effective capabilities into the provider
        # adapter so model-specific behavior (e.g. Gemini thinking defaults) is
        # capability-driven rather than keyed off the model name. Gemini-only;
        # other adapters ignore the key and it never reaches the provider.
        if candidate.provider_key == "gemini":
            _model_row = await catalog.get_model(db, candidate.model_id)
            if _model_row is not None:
                _caps = catalog.loads(getattr(_model_row, "capabilities_json", "[]") or "[]", [])
                if _caps:
                    effective_payload = {
                        **effective_payload,
                        "_gemini_capabilities": _caps,
                    }

        tried_keys: set[str] = set()
        account_wide = False
        for _key_round in range(max_keys):
            if time.monotonic() > deadline or account_wide:
                break

            # Estimate tokens once per key round so it's available for both
            # project-level and credential-level quota checks.
            est_tokens = limits.estimate_tokens(effective_payload)

            # ── Project-level quota gate ────────────────────────────────
            # Before selecting any credential, check the shared project-level
            # quota. All credentials from the same provider project share one
            # budget; if the project is exhausted, no credential from it may
            # be used. Never switch to another project's key.
            if candidate.provider_project_id is not None:
                proj_ok, proj_reason = await limits.reserve_project_quota(
                    db,
                    candidate.provider_project_id,
                    candidate.model_id,
                    estimated_tokens=est_tokens,
                )
                if not proj_ok:
                    # Project is exhausted: record the event and surface 429.
                    # Do NOT try other credentials from this project, and do
                    # NOT switch to another project's key.
                    await _record(
                        candidate, None, 0, "quota_exhausted", proj_reason
                    )
                    await catalog.record_error(
                        db,
                        instance_id=instance.id,
                        provider_key=candidate.provider_key,
                        credential_id=None,
                        model_id=candidate.model_id,
                        stage="execution",
                        code=proj_reason,
                        message=f"Provider project {candidate.provider_project_id} quota exhausted ({proj_reason}).",
                        status_code=429,
                    )
                    # Mark all other candidates with the same project as blocked.
                    account_wide = True
                    break
                    account_wide = True
                    break

            credential = None
            # A profile may pin one specific credential. Honour it while it is
            # still available; otherwise fall back to the provider's pool so a
            # single throttled key does not sink the request.
            # For all providers, a pinned credential must belong to the profile's
            # active provider project; otherwise it is skipped (no cross-project
            # routing).
            if candidate.credential_id and candidate.credential_id not in tried_keys:
                pinned = await catalog.get_credential(db, candidate.credential_id)
                if pinned is not None and _credential_available(pinned):
                    if (
                        candidate.provider_project_id is not None
                        and pinned.provider_project_id != candidate.provider_project_id
                    ):
                        # Pinned credential belongs to a different provider
                        # project: do not use it. Fall through to pool
                        # selection which will also filter by project.
                        pass
                    else:
                        credential = pinned
                        from app.models import utcnow as _utcnow

                        credential.last_used_at = _utcnow()
                        credential.request_count += 1
                        await db.commit()
            if credential is None:
                # (credential, model) quota estimate is needed before selection so
                # sticky affinity and pool selection both respect remaining budget.
                est_tokens = limits.estimate_tokens(effective_payload)
                if turn_row is not None:
                    # Stateful conversation path: prefer the turn's affinitized
                    # project/credential, then fall back to the pool. Affinity is
                    # a preference, never a hard restriction.
                    from app.ai import conversation as _conv  # noqa: PLC0415

                    selection = await _conv.select_affinity_credential(
                        db,
                        project_id=catalog.get_project_id(db),
                        turn=turn_row,
                        provider_key=candidate.provider_key,
                        model_id=candidate.model_id,
                        exclude=tried_keys,
                        estimated_tokens=est_tokens,
                        rotation=rotation,
                        provider_project_id=candidate.provider_project_id,
                    )
                    credential = selection.credential
                    if credential is None:
                        quota_blocked = True
                        await _conv.record_routing_event(
                            db,
                            project_id=catalog.get_project_id(db),
                            turn_id=turn_row.turn_id,
                            conversation_id=turn_row.conversation_id,
                            model_id=candidate.model_id,
                            event_type="quota_exhausted"
                            if selection.reason == "quota_exhausted"
                            else "failover",
                            category=selection.reason,
                            detail=f"No eligible credential for {candidate.provider_key}/{candidate.model_id} ({selection.reason}).",
                        )
                        continue  # try the next candidate/model
                    if selection.failover:
                        await _conv.increment_failover(
                            db, catalog.get_project_id(db), turn_row.turn_id
                        )
                    await _conv.record_routing_event(
                        db,
                        project_id=catalog.get_project_id(db),
                        turn_id=turn_row.turn_id,
                        conversation_id=turn_row.conversation_id,
                        credential_id=credential.id,
                        model_id=candidate.model_id,
                        event_type="selection" if selection.affinity_used else "failover",
                        category=selection.reason,
                        detail=(
                            f"Using affinitized credential {credential.id} for {candidate.model_id}"
                            if selection.affinity_used
                            else f"Selected credential {credential.id} for {candidate.model_id} ({selection.reason})"
                        ),
                    )
                else:
                    try:
                        credential = await select_credential(
                            db,
                            candidate.provider_key,
                            rotation,
                            exclude=tried_keys,
                            model_id=candidate.model_id,
                            provider_project_id=candidate.provider_project_id,
                        )
                    except RoutingError:
                        # This provider has no more eligible keys (all paused, invalid
                        # or already tried). That is a routing outcome, not a model
                        # attempt, so move to the next candidate without recording.
                        credential_unavailable_reason = (
                            f"No eligible API key for provider '{candidate.provider_key}'"
                        )
                        break
            tried_keys.add(credential.id)

            # (credential, model) quota gate: reserve RPM/RPD/TPM/concurrency
            # before dispatching so concurrent requests cannot oversubscribe.
            pair_key = (credential.id, candidate.model_id)
            if turn_row is None:
                est_tokens = limits.estimate_tokens(effective_payload)
            if pair_key not in reserved_pairs:
                # For stateful turns the reservation was already made inside
                # select_affinity_credential; skip double-reservation.
                already_reserved = turn_row is not None and pair_key in reserved_pairs
                if not already_reserved:
                    reserved, _reason = await limits.reserve_quota(
                        db,
                        credential.id,
                        candidate.model_id,
                        estimated_tokens=est_tokens,
                        track_concurrency=True,
                    )
                    if not reserved:
                        quota_blocked = True
                        continue
                    reserved_pairs.add(pair_key)

            # Stateful conversation: create one generation row per selected
            # credential so quota, continuity and interruption are durably
            # tracked. Reuse the same generation across retries on this key.
            if turn_row is not None and credential.id != last_credential_id:
                from app.ai import conversation as _conv  # noqa: PLC0415

                current_generation_id = None
                last_credential_id = credential.id
                gen = await _conv.create_generation_and_set_state(
                    db,
                    project_id=catalog.get_project_id(db),
                    conversation_id=turn_row.conversation_id,
                    turn_id=turn_row.turn_id,
                    requested_model=requested_model or candidate.alias or candidate.provider_model_id,
                    provider_key=candidate.provider_key,
                    credential_id=credential.id,
                    model_id=candidate.model_id,
                    operation=operation,
                    estimated_tokens=est_tokens,
                    state="generating",
                )
                current_generation_id = gen.generation_id

            response: ProviderResponse | None = None
            started = time.monotonic()
            rotate = False
            verified = False
            # For a model with provider-advertised RPM/RPD hints, a key-scoped
            # quota refusal gets exactly one more call on the same key to
            # confirm it really cannot serve before rotation parks it until the
            # next UTC daily reset. That confirmation is separate from transient
            # retry budget; the overall request deadline still bounds it.
            _rpm_hint, _rpd_hint = await limits.model_rate_hint(db, candidate.model_id)
            model_has_hints = _rpm_hint is not None or _rpd_hint is not None
            attempt_limit = max(retry_policy.max_attempts, 2) + int(model_has_hints)
            for retry in range(attempt_limit):
                if time.monotonic() > deadline:
                    break
                started = time.monotonic()
                try:
                    response = await call_provider(
                        spec,
                        decrypt_secret(credential.secret_encrypted),
                        candidate.provider_model_id,
                        operation,
                        effective_payload,
                        base_url=base_url,
                        timeout=timeout,
                    )
                except ProviderCallError as exc:
                    latency = int((time.monotonic() - started) * 1000)
                    decision = quota.classify_error(exc)
                    attempts.append(
                        {
                            "provider": candidate.provider_key,
                            "model": candidate.provider_model_id,
                            "error": exc.message,
                            "code": exc.code,
                            "category": decision.category,
                        }
                    )
                    await apply_quota_state(
                        db,
                        credential,
                        decision,
                        exc,
                        instance_id=instance.id,
                        model_id=candidate.model_id,
                        park_hinted=verified,
                    )
                    await _record(candidate, credential.id, latency, "error", exc.code)

                    if decision.category == quota.OVERLOAD:
                        overload_seen = True

                    if decision.category == quota.PERMANENT:
                        # A malformed request will fail identically everywhere.
                        raise RoutingError(exc.message, exc.code)
                    if decision.scope == "account":
                        account_wide = True
                        break
                    if decision.rotate:
                        # When a profile has an active provider project set:
                        # - RPD (daily) exhaustion: rotate to another project's key
                        # - TPM/RPM exhaustion: stay within same project
                        # - Credential-specific failures: rotate within same project
                        if candidate.provider_project_id is not None:
                            if decision.category == quota.DAILY:
                                # RPD exhausted: rotate to another project's key
                                rotate = True
                                break
                            if decision.category in (
                                quota.RPM, quota.TPM, quota.MONTHLY,
                                quota.CREDITS,
                            ):
                                # Other quota exhaustion: park this key and
                                # surface the error. Stay within same project.
                                break
                            # Credential-specific failure (e.g. invalid key):
                            # rotation to another credential is allowed.
                        if (
                            not verified
                            and model_has_hints
                            and decision.category
                            in (quota.RPM, quota.TPM, quota.DAILY, quota.MONTHLY)
                        ):
                            # One more call on this same key to check it is
                            # really at its limit. If the provider accepts it,
                            # the key keeps working and nothing is parked.
                            verified = True
                            continue
                        # Quota errors are key-scoped: park this key and try
                        # another available key in the pool.
                        rotate = True
                        break  # pause this key, try another one
                    if decision.category in (
                        quota.TIMEOUT,
                        quota.NETWORK,
                        quota.OVERLOAD,
                        quota.SERVER,
                    ) and not quota.is_safe_to_repeat(operation):
                        # The first attempt may already have been processed and
                        # billed. Repeating a generation-style operation (image /
                        # video / speech) could double-charge, so fail over to
                        # another implementation instead of retrying in place.
                        break
                    # Transient, not key-specific: back off and retry this key.
                    retry_limit = (
                        max(retry_policy.max_attempts, 2)
                        if decision.category in (quota.OVERLOAD, quota.SERVER)
                        else retry_policy.max_attempts
                    )
                    if retry >= retry_limit - 1:
                        if (
                            quota.is_safe_to_repeat(operation)
                            and decision.category
                            in (quota.OVERLOAD, quota.SERVER, quota.TIMEOUT, quota.NETWORK)
                            and len(tried_keys) < max_keys
                        ):
                            # A persistent node or transport failure on one key
                            # does not prove the provider is down for every
                            # account: try another key before leaving the model.
                            rotate = True
                        break
                    delay = backoff_delay(retry, exc, retry_policy)
                    if time.monotonic() + delay > deadline:
                        break
                    await asyncio.sleep(delay)
                    continue
                except Exception as exc:  # pragma: no cover - defensive boundary
                    logger.exception("Unexpected AI provider error")
                    raise RoutingError(
                        f"Unexpected provider error: {exc}", "provider_error"
                    ) from exc
                break  # success

            if response is not None:
                latency = int((time.monotonic() - started) * 1000)
                await mark_success(db, credential)
                # Non-streaming returns a ProviderResponse (with .usage and
                # .response_headers); streaming returns a ChatStream whose
                # actual token usage is only known when the stream ends, so we
                # reconcile with actual_tokens=None here (release reservation +
                # concurrency) and let the stream consumer true up later.
                is_provider_response = hasattr(response, "usage") and hasattr(
                    response, "response_headers"
                )
                actual_tokens = (
                    limits.usage_total_tokens(response.usage) if is_provider_response else None
                )
                response_headers = (
                    response.response_headers if is_provider_response else None
                )
                await limits.reconcile_quota(
                    db,
                    credential.id,
                    candidate.model_id,
                    reserved_tokens=est_tokens,
                    actual_tokens=actual_tokens,
                    release_concurrency=True,
                    response_headers=response_headers,
                    succeeded=True,
                    rate_limited=False,
                    provider_key=candidate.provider_key,
                )
                # ── Project-level quota reconciliation ──────────────────
                # Release the project-level reservation and reconcile actual
                # usage so the shared project budget stays accurate.
                if candidate.provider_project_id is not None:
                    await limits.reconcile_project_quota(
                        db,
                        candidate.provider_project_id,
                        candidate.model_id,
                        reserved_tokens=est_tokens,
                        actual_tokens=actual_tokens,
                        rate_limited=False,
                    )
                await _record(candidate, credential.id, latency, "success")
                # Stateful conversation: record the completed generation and
                # accumulate turn telemetry in one DB transaction.
                if turn_row is not None:
                    from app.ai import conversation as _conv  # noqa: PLC0415

                    await _conv.batch_complete_generation(
                        db,
                        project_id=catalog.get_project_id(db),
                        generation_id=current_generation_id,
                        credential_id=credential.id,
                        model_id=candidate.model_id,
                        reserved_tokens=est_tokens,
                        actual_tokens=actual_tokens,
                        release_concurrency=True,
                        response_headers=response_headers,
                        succeeded=True,
                        rate_limited=False,
                        input_tokens=max(0, actual_tokens or 0),
                        output_tokens=0,
                        turn_id=turn_row.turn_id,
                        conversation_id=turn_row.conversation_id,
                        event_type="success",
                        category="success",
                        detail=f"Generation served by {credential.id} for {candidate.model_id}",
                        credential_db_id=credential.id,
                        model_db_id=candidate.model_id,
                    )
                # Context assessment for observability/dashboard exposure.
                context_payload = None
                try:
                    from app.ai import context as _ctx  # noqa: PLC0415

                    served_model = await catalog.get_model(db, candidate.model_id)
                    max_out = None
                    if isinstance(effective_payload, dict):
                        opts = effective_payload.get("options")
                        if isinstance(opts, dict):
                            max_out = opts.get("max_output_tokens")
                    context_payload = _ctx.context_view(
                        served_model,
                        _ctx.estimate_context(
                            served_model,
                            effective_payload,
                            max_output_tokens=max_out,
                        ),
                    )
                except Exception:
                    context_payload = None
                return RoutedResult(
                    response=response,
                    provider_key=candidate.provider_key,
                    model_id=candidate.provider_model_id,
                    requested_model=requested_model or candidate.alias or candidate.provider_model_id,
                    credential_id=credential.id,
                    alias=candidate.alias,
                    attempts=attempts,
                    context=context_payload,
                )
            # Release reservation & concurrency when leaving this key without success.
            # Stateful conversation: reconcile the in-flight generation as
            # failed/interrupted so continuity and tool-call state survive the
            # failover to the next credential. Batched into one DB transaction.
            if turn_row is not None and current_generation_id is not None:
                from app.ai import conversation as _conv  # noqa: PLC0415

                await _conv.batch_complete_generation(
                    db,
                    project_id=catalog.get_project_id(db),
                    generation_id=current_generation_id,
                    credential_id=credential.id,
                    model_id=candidate.model_id,
                    reserved_tokens=est_tokens,
                    actual_tokens=None,
                    release_concurrency=True,
                    succeeded=False,
                    rate_limited=any(
                        a.get("category") in (quota.RPM, quota.TPM, quota.DAILY, quota.MONTHLY)
                        for a in attempts
                    ),
                    turn_id=turn_row.turn_id,
                    conversation_id=turn_row.conversation_id,
                    event_type="failover",
                    category="quota_exhausted" if quota_blocked else "retry",
                    detail=f"Generation {current_generation_id} failed on {credential.id}; rotating.",
                    credential_db_id=credential.id,
                    model_db_id=candidate.model_id,
                )
            await limits.reconcile_quota(
                db,
                credential.id,
                candidate.model_id,
                reserved_tokens=est_tokens,
                actual_tokens=None,
                release_concurrency=True,
                succeeded=False,
                rate_limited=any(
                    a.get("category") in (quota.RPM, quota.TPM, quota.DAILY, quota.MONTHLY)
                    for a in attempts
                ),
            )
            # ── Project-level quota release on failure ──────────────────
            # Release the project-level reservation when leaving this key
            # without success, so it doesn't count against the project budget.
            if candidate.provider_project_id is not None:
                await limits.reconcile_project_quota(
                    db,
                    candidate.provider_project_id,
                    candidate.model_id,
                    reserved_tokens=est_tokens,
                    actual_tokens=None,
                    rate_limited=any(
                        a.get("category") in (quota.RPM, quota.TPM, quota.DAILY, quota.MONTHLY)
                        for a in attempts
                    ),
                )
            if account_wide or not rotate:
                # Account-wide, or a transient failure that is not key-specific:
                # more keys of this provider will not help, so try the next model.
                break
            # Otherwise rotate: the loop selects a different key next round.

        if overload_seen and overload_fallbacks and not fallback_added:
            existing = {(item.model_id, item.profile_id) for item in candidate_queue}
            candidate_queue.extend(
                item for item in overload_fallbacks
                if (item.model_id, item.profile_id) not in existing
            )
            fallback_added = True
        elif (
            candidate_index >= len(candidate_queue)
            and overload_seen
            and fallback_added
            and overload_fallbacks
            and time.monotonic() < deadline
        ):
            # Keep cycling compatible profile models while this request's
            # recovery budget remains. Each model gets its own short retry
            # window; the overall deadline prevents a stuck client request.
            remaining = deadline - time.monotonic()
            await asyncio.sleep(min(retry_policy.base_delay, remaining))
            candidate_queue = overload_fallbacks[:10]
            candidate_index = 0

    last = attempts[-1] if attempts else {"error": "No candidate was attempted."}
    if not attempts and quota_blocked:
        # Every key was skipped because its configured RPM/RPD quota for this
        # model is exhausted — a rate-limit outcome, not a provider failure.
        raise RoutingError(
            "Every API key for this model has reached its configured RPM or RPD limit.",
            "quota_exhausted",
        )
    if not attempts and credential_unavailable_reason:
        # No eligible credential was available at all (all keys in cooldown,
        # invalid, or already tried) — report the specific reason rather than
        # a generic "model unavailable".
        raise RoutingError(
            credential_unavailable_reason,
            "credential_unavailable",
        )
    raise RoutingError(
        f"All model attempts failed: {last.get('error')}",
        str(last.get("code") or "model_unavailable"),
    )
