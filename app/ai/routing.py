"""Model resolution, key rotation, retries and cross-provider failover.

Hard isolation rule: for a provider-based instance every candidate is filtered
to ``instance.provider_key`` and every credential is filtered by both
``provider_key`` and project. Cross-provider failover is only ever considered
for universal instances whose configuration permits it.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import catalog
from app.ai.adapters import ProviderCallError, ProviderResponse, call_provider
from app.ai.capabilities import normalize_capabilities, required_for_operation
from app.ai.discovery import DiscoveryError, discover_models
from app.ai.models import AIProviderCredential, MCPInstance, UniversalAlias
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
CREDENTIAL_ROTATIONS = ("round_robin", "priority", "health_based")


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


def config_of(instance: MCPInstance) -> dict[str, Any]:
    return catalog.loads(instance.config_json, {})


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


async def select_credential(
    db: AsyncSession, provider_key: str, rotation: str = "round_robin"
) -> AIProviderCredential:
    """Pick an available key for exactly one provider."""

    from app.models import as_utc, utcnow

    now = utcnow()
    rows = await catalog.list_credentials(db, provider_key)
    available: list[AIProviderCredential] = []
    for row in rows:
        if not row.enabled:
            continue
        if row.cooldown_until is not None and as_utc(row.cooldown_until) > now:
            continue
        # Half-open: a cooled-down circuit breaker is allowed one probe.
        if row.status in {"open", "cooldown"}:
            row.status = "degraded"
            row.consecutive_failures = 0
            row.cooldown_until = None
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

    if rotation == "priority":
        available.sort(key=lambda row: (-row.priority, _time(row.created_at)))
    elif rotation == "health_based":
        rank = {"healthy": 0, "degraded": 1}
        available.sort(
            key=lambda row: (rank.get(row.status, 2), -row.priority, _time(row.last_used_at))
        )
    else:
        available.sort(
            key=lambda row: (_time(row.last_used_at), -row.priority, _time(row.created_at))
        )
    chosen = available[0]
    chosen.last_used_at = now
    await db.commit()
    return chosen


async def mark_success(db: AsyncSession, credential: AIProviderCredential) -> None:
    credential.status = "healthy"
    credential.consecutive_failures = 0
    credential.last_error = None
    credential.cooldown_until = None
    credential.success_count += 1
    await db.commit()


async def mark_failure(
    db: AsyncSession,
    credential: AIProviderCredential,
    error: ProviderCallError,
    *,
    instance_id: str | None,
    model_id: str | None,
) -> None:
    from app.models import utcnow

    credential.failure_count += 1
    credential.consecutive_failures += 1
    credential.last_error = error.message[:500]
    if error.retryable or error.code == "invalid_credential":
        steps = min(credential.consecutive_failures, 6)
        seconds = max(30.0 * (2 ** (steps - 1)), error.retry_after or 0)
        credential.cooldown_until = utcnow() + timedelta(seconds=min(seconds, 900))
        credential.status = "open" if credential.consecutive_failures >= 5 else "cooldown"
    else:
        credential.status = "degraded"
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
) -> RoutedResult:
    """Resolve, route, execute and record one unified model request.

    ``variant`` names one of the selected model's captured varieties (for
    example a reasoning-effort tier or a thinking mode). Its captured option
    patch is merged into the request options for whichever implementation ends
    up serving the call.
    """

    needed = normalize_capabilities([capability] if capability else required_for_operation(operation))
    capability_key = needed[0] if needed else ""
    candidates = await resolve_candidates(db, instance, requested_model, capability_key)
    settings = config_of(instance)
    max_attempts = max(1, min(int(settings.get("max_attempts") or len(candidates)), 10))
    rotation = str(settings.get("credential_rotation") or "round_robin")
    if rotation not in CREDENTIAL_ROTATIONS:
        rotation = "round_robin"
    failover = bool(settings.get("allow_cross_provider_failover", True))
    attempts: list[dict[str, Any]] = []
    first_provider = candidates[0].provider_key

    for candidate in candidates[:max_attempts]:
        if failover is False and candidate.provider_key != first_provider:
            break
        spec = await catalog.resolve_provider(db, candidate.provider_key)
        if spec is None:
            continue
        effective_payload = payload
        if variant:
            model = await catalog.get_model(db, candidate.model_id)
            if model is not None:
                params = catalog.variant_params(model, variant)
                if params:
                    effective_payload = {
                        **payload,
                        "options": {**(payload.get("options") or {}), **params},
                    }
        try:
            credential = await select_credential(db, candidate.provider_key, rotation)
        except RoutingError as exc:
            attempts.append({"provider": candidate.provider_key, "error": exc.message})
            await catalog.record_usage(
                db,
                instance_id=instance.id,
                provider_key=candidate.provider_key,
                credential_id=None,
                model_id=candidate.model_id,
                requested_model=requested_model or candidate.alias or candidate.provider_model_id,
                operation=operation,
                capability=capability_key,
                status="error",
                latency_ms=0,
                error_code=exc.code,
            )
            continue
        base_url, _ = await catalog.effective_urls(db, candidate.provider_key)
        started = time.monotonic()
        try:
            response = await call_provider(
                spec,
                decrypt_secret(credential.secret_encrypted),
                candidate.provider_model_id,
                operation,
                effective_payload,
                base_url=base_url,
                timeout=float(settings.get("timeout_seconds") or 45),
            )
        except ProviderCallError as exc:
            latency = int((time.monotonic() - started) * 1000)
            attempts.append(
                {
                    "provider": candidate.provider_key,
                    "model": candidate.provider_model_id,
                    "error": exc.message,
                    "code": exc.code,
                }
            )
            await mark_failure(
                db, credential, exc, instance_id=instance.id, model_id=candidate.model_id
            )
            await catalog.record_usage(
                db,
                instance_id=instance.id,
                provider_key=candidate.provider_key,
                credential_id=credential.id,
                model_id=candidate.model_id,
                requested_model=requested_model or candidate.alias or candidate.provider_model_id,
                operation=operation,
                capability=capability_key,
                status="error",
                latency_ms=latency,
                error_code=exc.code,
            )
            if not exc.retryable and exc.code != "rate_limited":
                # A malformed request or missing capability must not be retried
                # against another provider with different semantics.
                raise RoutingError(exc.message, exc.code)
            continue
        except Exception as exc:  # pragma: no cover - defensive boundary
            logger.exception("Unexpected AI provider error")
            await mark_success(db, credential)
            raise RoutingError(f"Unexpected provider error: {exc}", "provider_error") from exc

        latency = int((time.monotonic() - started) * 1000)
        await mark_success(db, credential)
        await catalog.record_usage(
            db,
            instance_id=instance.id,
            provider_key=candidate.provider_key,
            credential_id=credential.id,
            model_id=candidate.model_id,
            requested_model=requested_model or candidate.alias or candidate.provider_model_id,
            operation=operation,
            capability=capability_key,
            status="success",
            latency_ms=latency,
        )
        return RoutedResult(
            response=response,
            provider_key=candidate.provider_key,
            model_id=candidate.provider_model_id,
            requested_model=requested_model or candidate.alias or candidate.provider_model_id,
            credential_id=credential.id,
            alias=candidate.alias,
            attempts=attempts,
        )

    last = attempts[-1] if attempts else {"error": "No candidate was attempted."}
    raise RoutingError(
        f"All model attempts failed: {last.get('error')}",
        str(last.get("code") or "model_unavailable"),
    )
