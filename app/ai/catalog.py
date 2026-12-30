"""Database access for AI providers, credentials, models and MCP instances.

All queries are scoped with ``get_project_id(db)``. Secrets are encrypted on
write and only decrypted inside the execution path.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import Any

from sqlalchemy import case, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.capabilities import (
    apply_overrides,
    build_capability_states,
    effective_capabilities,
    infer_use_case,
    is_use_case,
    make_evidence,
    normalize_capabilities,
    use_case_label,
)
from app.ai.models import (
    AICapabilityDefinition,
    AICustomProvider,
    AIDiscoveryRun,
    AIErrorLog,
    AIModel,
    AIModelProfile,
    AIProviderConfig,
    AIProviderCredential,
    AIUsageRecord,
    MCPInstance,
    MCPInstanceModel,
    MCPInstanceProfile,
    UniversalAlias,
    UniversalAliasImplementation,
)
from app.ai.registry import PROVIDERS, ProviderSpec, get_provider, normalized_provider_key
from app.ai.serving import provider_serving_config
from app.database import AsyncSessionLocal
from app.models import new_uuid, utcnow
from app.project_context import get_project_id
from app.security import encrypt_secret

logger = logging.getLogger(__name__)


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        result = json.loads(value)
        return result if isinstance(result, type(default)) else default
    except ValueError:
        return default


def fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


VARIANT_KINDS = ("reasoning", "catalog", "routing", "quantization", "serving", "custom")


def normalize_variants(values: Any) -> list[dict[str, Any]]:
    """Sanitize a list of model varieties into ``{id, label, kind, params}``.

    Variant ids and labels are stored exactly as given — the system never
    renames, filters or pre-selects them. ``kind`` classifies the variety
    (reasoning, catalog, routing, quantization, serving, custom); entries
    captured before kinds existed default to "custom". ``params`` is an
    arbitrary option patch applied when the variant is used, and an optional
    ``model_id`` references the catalog entry a catalog variant points at.
    """

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    if not isinstance(values, list):
        return result
    for item in values:
        if isinstance(item, str):
            item = {"id": item}
        if not isinstance(item, dict):
            continue
        vid = str(item.get("id") or "").strip()
        if not vid or vid.lower() in seen:
            continue
        seen.add(vid.lower())
        params = item.get("params")
        kind = str(item.get("kind") or "custom").strip().lower()
        if kind not in VARIANT_KINDS:
            kind = "custom"
        entry: dict[str, Any] = {
            "id": vid[:120],
            "label": str(item.get("label") or vid).strip()[:120] or vid[:120],
            "kind": kind,
            "params": params if isinstance(params, dict) else {},
        }
        model_ref = str(item.get("model_id") or "").strip()
        if model_ref:
            entry["model_id"] = model_ref[:36]
        result.append(entry)
    return result


def public_credential(record: AIProviderCredential) -> dict[str, Any]:
    return {
        "id": record.id,
        "provider_key": record.provider_key,
        "label": record.label,
        "key_hint": f"••••{record.key_fingerprint[-4:]}",
        "enabled": bool(record.enabled),
        "status": record.status,
        "health_state": key_health_state(record),
        "unavailable_reason": record.unavailable_reason or "",
        "cooldown_until": record.cooldown_until.isoformat() if record.cooldown_until else None,
        "quota_reset_at": record.quota_reset_at.isoformat() if record.quota_reset_at else None,
        "consecutive_failures": record.consecutive_failures,
        "success_count": record.success_count,
        "failure_count": record.failure_count,
        "request_count": record.request_count,
        "last_used_at": record.last_used_at.isoformat() if record.last_used_at else None,
        "last_success_at": record.last_success_at.isoformat() if record.last_success_at else None,
        "last_error": record.last_error or "",
    }


def key_health_state(record: AIProviderCredential, now: datetime | None = None) -> str:
    """Map a credential onto the admin-facing health label.

    ACTIVE / RATE_LIMITED / QUOTA_EXHAUSTED / TEMPORARILY_UNAVAILABLE / INVALID /
    DISABLED. A cooled-down key reports its underlying reason until the cooldown
    actually expires, at which point it is active again.
    """

    from app.models import as_utc

    if not record.enabled:
        return "disabled"
    if record.status == "invalid":
        return "invalid"
    now = now or utcnow()
    cooling = record.cooldown_until is not None and as_utc(record.cooldown_until) > now
    if not cooling:
        return "active"
    reason = record.unavailable_reason
    if reason in ("rpm", "tpm"):
        return "rate_limited"
    if reason in ("daily", "monthly", "credits", "rpd_rotation"):
        return "quota_exhausted"
    if record.status in ("rate_limited", "quota_exhausted"):
        return "rate_limited" if record.status == "rate_limited" else "quota_exhausted"
    return "temporarily_unavailable"


def credential_health_counts(
    records: list[AIProviderCredential], now: datetime | None = None
) -> dict[str, int]:
    """Count keys by admin-facing health state for the dashboard."""

    counts = {
        "total": len(records),
        "active": 0,
        "rate_limited": 0,
        "quota_exhausted": 0,
        "temporarily_unavailable": 0,
        "invalid": 0,
        "disabled": 0,
    }
    for record in records:
        counts[key_health_state(record, now)] += 1
    return counts


def public_model(record: AIModel) -> dict[str, Any]:
    from app.ai.provider_docs import enrich_public_model

    capabilities = loads(record.capabilities_json, [])
    variants = normalize_variants(loads(record.variants_json, []))
    return enrich_public_model({
        "id": record.id,
        "provider_key": record.provider_key,
        "model_id": record.provider_model_id,
        "name": record.display_name or record.provider_model_id,
        "capabilities": capabilities,
        # The use case this model's capabilities imply, so every surface can
        # show "video generation", "transcription", etc. without re-deriving.
        "suggested_use_case": infer_use_case(capabilities),
        "overrides": loads(record.capability_overrides_json, {}),
        # Four-state detection with evidence: {capability: {state, evidence[]}}.
        "capability_states": loads(record.capability_states_json, {}),
        "variants": variants,
        # Modalities stay separated: input = understand, output = produce.
        "input_modalities": loads(record.input_modalities_json, []),
        "output_modalities": loads(record.output_modalities_json, []),
        "endpoints": loads(record.endpoints_json, []),
        "reasoning": loads(record.reasoning_json, {}),
        "parameters": loads(record.parameters_json, []),
        "context_window": record.context_window,
        "max_output_tokens": record.max_output_tokens,
        # Provider-advertised per-account model limits (rotation hints only).
        "rate_limits": {"rpm": record.rpm_limit, "rpd": record.rpd_limit},
        "family": record.family or "",
        "routing_suffix": record.routing_suffix or "",
        "input_cost_per_million": record.input_cost_per_million,
        "output_cost_per_million": record.output_cost_per_million,
        "enabled": bool(record.enabled),
        # Verbatim provider payload — never rewritten, so serving configs and
        # detail views preserve future/unrecognised provider fields as received.
        "metadata": loads(record.metadata_json, {}),
        "source": record.source,
        "discovered_at": record.discovered_at.isoformat() if record.discovered_at else None,
    })


def attach_catalog_variants(models: list[dict[str, Any]]) -> None:
    """Group suffixed siblings under their family as catalog variants.

    OpenRouter (verified live) lists routing/serving variants as separate
    catalog entries with a ``:suffix`` id (``...:batch``, ``...:tee``). Those
    suffixes are provider-listed variants — this attaches them to the family
    base model for display. Nothing is invented: only entries the provider
    actually returned are linked.
    """

    from app.ai.discovery import routing_suffix_kind

    by_family: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for model in models:
        family = model.get("family") or model.get("model_id", "")
        by_family.setdefault((model.get("provider_key", ""), family), []).append(model)
    for members in by_family.values():
        base = next((m for m in members if not m.get("routing_suffix")), None)
        siblings = [m for m in members if m.get("routing_suffix")]
        if base is None or not siblings:
            continue
        existing = {variant["id"] for variant in base["variants"]}
        for sibling in siblings:
            suffix = sibling.get("routing_suffix") or ""
            if sibling.get("model_id") in existing or suffix in existing:
                continue
            base["variants"].append(
                {
                    "id": suffix or sibling.get("model_id", ""),
                    "label": sibling.get("name") or sibling.get("model_id", ""),
                    "kind": routing_suffix_kind(suffix),
                    "params": {},
                    "model_id": sibling.get("id", ""),
                }
            )


def public_instance(record: MCPInstance) -> dict[str, Any]:
    return {
        "id": record.id,
        "slug": record.slug,
        "name": record.name,
        "description": record.description,
        "type": record.instance_type,
        "provider_key": record.provider_key,
        "provider_keys": loads(record.provider_keys_json, []),
        "enabled": bool(record.enabled),
        "routing_policy": record.routing_policy,
        "config": loads(record.config_json, {}),
        "health_status": record.health_status,
        "last_checked_at": record.last_checked_at.isoformat() if record.last_checked_at else None,
        "path": f"/AI/{record.slug}/MCP",
    }


# ── Provider configuration ──────────────────────────────────────────────────


async def list_provider_configs(db: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(AIProviderConfig)
            .where(AIProviderConfig.project_id == get_project_id(db))
            .order_by(AIProviderConfig.provider_key)
        )
    ).all()
    by_key = {row.provider_key: row for row in rows}
    result: list[dict[str, Any]] = []
    for spec in (PROVIDERS[key] for key in sorted(PROVIDERS)):
        row = by_key.get(spec.key)
        result.append(
            {
                "key": spec.key,
                "name": spec.name,
                "adapter": spec.adapter,
                "operations": list(spec.operations),
                "enabled": bool(row.enabled) if row else True,
                "base_url": row.base_url if row else "",
                "discovery_url": row.discovery_url if row else "",
                "notes": row.notes if row else spec.notes,
                "config": loads(row.config_json, {}) if row else {},
                "configured": row is not None,
            }
        )
    return result


async def get_provider_config(db: AsyncSession, provider_key: str) -> AIProviderConfig | None:
    return await db.scalar(
        select(AIProviderConfig).where(
            AIProviderConfig.project_id == get_project_id(db),
            AIProviderConfig.provider_key == normalized_provider_key(provider_key),
        )
    )


async def effective_urls(db: AsyncSession, provider_key: str) -> tuple[str, str]:
    """Return the absolute (base_url, discovery_url) for *provider_key*.

    Discovery adapters treat ``discovery_url`` as an absolute URL, so the
    provider's ``models_path`` is always joined onto the effective base URL —
    including for built-in providers with no saved override row.
    """

    key = normalized_provider_key(provider_key)
    spec = await resolve_provider(db, key)
    if spec is None:
        return "", ""
    if get_provider(key) is None:
        # Custom providers have no override row; their own endpoints are final.
        return spec.base_url, f"{spec.base_url.rstrip('/')}{spec.models_path}"
    config = await get_provider_config(db, key)
    base_url = (config.base_url.strip() if config else "") or spec.base_url
    discovery_url = (
        (config.discovery_url.strip() if config else "")
        or f"{base_url.rstrip('/')}{spec.models_path}"
    )
    return base_url, discovery_url


# ── Custom providers ────────────────────────────────────────────────────────


ADAPTERS = ("openai_compatible", "gemini", "anthropic")


def normalize_provider_key(value: str | None) -> str:
    """Slugify an administrator-chosen provider key (lowercase, hyphens)."""

    import re

    return re.sub(r"[^a-z0-9-]+", "-", str(value or "").strip().lower()).strip("-")[:40]


def custom_provider_spec(record: AICustomProvider) -> ProviderSpec:
    """Build a runtime ProviderSpec from a stored custom provider."""

    return ProviderSpec(
        key=record.provider_key,
        name=record.name or record.provider_key,
        adapter=record.adapter,
        base_url=record.base_url,
        models_path=record.models_path or "/models",
        operations=tuple(loads(record.operations_json, [])),
        default_capabilities=tuple(loads(record.default_capabilities_json, [])),
        auth_header=record.auth_header,
        auth_scheme=record.auth_scheme,
        extra_headers=loads(record.extra_headers_json, {}),
        streaming=bool(record.streaming),
        notes=record.notes,
    )


async def get_custom_provider(db: AsyncSession, provider_key: str) -> AICustomProvider | None:
    return await db.scalar(
        select(AICustomProvider).where(
            AICustomProvider.project_id == get_project_id(db),
            AICustomProvider.provider_key == normalized_provider_key(provider_key),
        )
    )


async def resolve_provider(db: AsyncSession, provider_key: str) -> ProviderSpec | None:
    """Return the spec for a built-in or project-defined custom provider."""

    key = normalized_provider_key(provider_key)
    builtin = PROVIDERS.get(key)
    if builtin is not None:
        return builtin
    custom = await get_custom_provider(db, key)
    if custom is None:
        return None
    return custom_provider_spec(custom)


async def list_custom_providers(db: AsyncSession) -> list[AICustomProvider]:
    return list(
        (
            await db.scalars(
                select(AICustomProvider)
                .where(AICustomProvider.project_id == get_project_id(db))
                .order_by(AICustomProvider.name)
            )
        ).all()
    )


async def save_custom_provider(
    db: AsyncSession,
    *,
    provider_key: str,
    name: str,
    adapter: str,
    base_url: str,
    models_path: str = "/models",
    auth_header: str = "Authorization",
    auth_scheme: str = "Bearer",
    extra_headers: dict[str, str] | None = None,
    operations: list[str] | None = None,
    default_capabilities: list[str] | None = None,
    streaming: bool = True,
    enabled: bool = True,
    notes: str = "",
    existing_id: str = "",
) -> AICustomProvider:
    key = normalize_provider_key(provider_key)
    if not key:
        raise ValueError("A provider id is required (letters, numbers and hyphens).")
    if key in PROVIDERS:
        raise ValueError(f"'{key}' is a built-in provider id; choose a different custom id.")
    base = str(base_url or "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise ValueError("Base URL must start with http:// or https://.")
    if adapter not in ADAPTERS:
        raise ValueError(f"Unknown adapter: {adapter}")
    record: AICustomProvider | None = None
    if existing_id:
        record = await db.get(AICustomProvider, existing_id)
        if record is None or record.project_id != get_project_id(db):
            raise ValueError("Custom provider not found.")
    else:
        duplicate = await get_custom_provider(db, key)
        if duplicate is not None:
            raise ValueError(f"A custom provider with id '{key}' already exists.")
        record = AICustomProvider(id=new_uuid(), project_id=get_project_id(db), provider_key=key)
        db.add(record)
    record.name = (name or key).strip()[:120]
    record.adapter = adapter
    record.base_url = base[:500]
    record.models_path = (str(models_path or "/models").strip() or "/models")[:200]
    if not record.models_path.startswith("/"):
        record.models_path = "/" + record.models_path
    record.auth_header = (auth_header or "Authorization").strip()[:80]
    record.auth_scheme = (auth_scheme or "").strip()[:30]
    record.extra_headers_json = dumps(extra_headers or {})
    record.operations_json = dumps([str(item) for item in (operations or []) if str(item).strip()])
    record.default_capabilities_json = dumps(
        [str(item) for item in (default_capabilities or []) if str(item).strip()]
    )
    record.streaming = bool(streaming)
    record.enabled = bool(enabled)
    record.notes = (notes or "").strip()
    await db.commit()
    return record


async def delete_custom_provider(db: AsyncSession, provider_id: str) -> bool:
    record = await db.get(AICustomProvider, provider_id)
    if record is None or record.project_id != get_project_id(db):
        return False
    await db.delete(record)
    await db.commit()
    return True


async def set_custom_provider_enabled(db: AsyncSession, provider_id: str, enabled: bool) -> bool:
    record = await db.get(AICustomProvider, provider_id)
    if record is None or record.project_id != get_project_id(db):
        return False
    record.enabled = bool(enabled)
    await db.commit()
    return True


def public_custom_provider(record: AICustomProvider) -> dict[str, Any]:
    return {
        "id": record.id,
        "key": record.provider_key,
        "name": record.name,
        "adapter": record.adapter,
        "base_url": record.base_url,
        "models_path": record.models_path,
        "auth_header": record.auth_header,
        "auth_scheme": record.auth_scheme,
        "extra_headers": loads(record.extra_headers_json, {}),
        "operations": loads(record.operations_json, []),
        "default_capabilities": loads(record.default_capabilities_json, []),
        "streaming": bool(record.streaming),
        "enabled": bool(record.enabled),
        "notes": record.notes,
    }


async def save_provider_config(
    db: AsyncSession,
    provider_key: str,
    *,
    enabled: bool,
    base_url: str,
    discovery_url: str,
    notes: str,
    fallback_providers: str = "",
) -> AIProviderConfig:
    key = normalized_provider_key(provider_key)
    if get_provider(key) is None:
        raise ValueError(f"Unknown provider: {provider_key}")
    config = await get_provider_config(db, key)
    if config is None:
        config = AIProviderConfig(
            id=new_uuid(),
            project_id=get_project_id(db),
            provider_key=key,
        )
        db.add(config)
    config.enabled = bool(enabled)
    config.base_url = base_url.strip()[:500]
    config.discovery_url = discovery_url.strip()[:500]
    config.notes = notes.strip()
    settings = loads(config.config_json, {})
    settings["fallback_providers"] = [
        normalized_provider_key(item.strip()) for item in fallback_providers.split(",") if item.strip()
    ]
    config.config_json = dumps(settings)
    await db.commit()
    return config


# ── Credentials ─────────────────────────────────────────────────────────────


async def list_credentials(
    db: AsyncSession, provider_key: str | None = None
) -> list[AIProviderCredential]:
    query = select(AIProviderCredential).where(
        AIProviderCredential.project_id == get_project_id(db)
    )
    if provider_key:
        query = query.where(AIProviderCredential.provider_key == normalized_provider_key(provider_key))
    return list(
        (
            await db.scalars(
                query.order_by(
                    AIProviderCredential.provider_key,
                    AIProviderCredential.created_at,
                )
            )
        ).all()
    )


async def get_credential(db: AsyncSession, credential_id: str) -> AIProviderCredential | None:
    return await db.scalar(
        select(AIProviderCredential).where(
            AIProviderCredential.id == credential_id,
            AIProviderCredential.project_id == get_project_id(db),
        )
    )


async def add_credential(
    db: AsyncSession,
    provider_key: str,
    label: str,
    api_key: str,
    priority: int | None = None,
    provider_project_id: str | None = None,
) -> AIProviderCredential:
    """Store one API key for a provider.

    Keys carry no priority: every account of a provider is an equal rotation
    member, ordered by least-recently-used plus the model's RPM/RPD hints.
    ``priority`` remains accepted for compatibility with older callers but is
    intentionally ignored.

    ``provider_project_id`` identifies the provider project this key belongs to
    (e.g. Google AI Studio project, OpenAI organization). When set, credential
    selection is restricted to keys matching the profile's active provider
    project, preventing cross-project quota circumvention.
    """
    key = normalized_provider_key(provider_key)
    if get_provider(key) is None and await get_custom_provider(db, key) is None:
        raise ValueError(f"Unknown provider: {provider_key}")
    secret = str(api_key or "").strip()
    if not secret:
        raise ValueError("An API key is required.")
    mark = fingerprint(secret)
    existing = await db.scalar(
        select(AIProviderCredential).where(
            AIProviderCredential.project_id == get_project_id(db),
            AIProviderCredential.provider_key == key,
            AIProviderCredential.key_fingerprint == mark,
        )
    )
    if existing is not None:
        raise ValueError("This key is already stored for this provider.")
    record = AIProviderCredential(
        id=new_uuid(),
        project_id=get_project_id(db),
        provider_key=key,
        label=(label or "API key").strip()[:120],
        key_fingerprint=mark,
        secret_encrypted=encrypt_secret(secret),
        provider_project_id=provider_project_id,
        created_at=utcnow(),
    )
    db.add(record)
    await db.commit()
    return record


async def delete_credential(db: AsyncSession, credential_id: str) -> bool:
    record = await get_credential(db, credential_id)
    if record is None:
        return False
    await db.delete(record)
    await db.commit()
    return True


async def set_credential_enabled(db: AsyncSession, credential_id: str, enabled: bool) -> bool:
    record = await get_credential(db, credential_id)
    if record is None:
        return False
    record.enabled = bool(enabled)
    if enabled:
        record.status = "healthy"
        record.consecutive_failures = 0
        record.cooldown_until = None
        record.last_error = None
    await db.commit()
    return True


async def set_credential_provider_project(
    db: AsyncSession, credential_id: str, provider_project_id: str | None
) -> bool:
    """Assign or clear the provider project for a credential.

    Used when registering a key: the administrator specifies which provider
    project the key belongs to so that profile-level active-project isolation
    can route only matching credentials.
    """
    record = await get_credential(db, credential_id)
    if record is None:
        return False
    record.provider_project_id = provider_project_id
    await db.commit()
    return True


# ── Model catalog ───────────────────────────────────────────────────────────


async def list_models(
    db: AsyncSession, provider_key: str | None = None, *, include_disabled: bool = True
) -> list[AIModel]:
    query = select(AIModel).where(AIModel.project_id == get_project_id(db))
    if provider_key:
        query = query.where(AIModel.provider_key == normalized_provider_key(provider_key))
    if not include_disabled:
        query = query.where(AIModel.enabled.is_(True))
    return list((await db.scalars(query.order_by(AIModel.provider_key, AIModel.provider_model_id))).all())


async def get_model(db: AsyncSession, model_id: str) -> AIModel | None:
    return await db.scalar(
        select(AIModel).where(AIModel.id == model_id, AIModel.project_id == get_project_id(db))
    )


def public_models(records: list[AIModel]) -> list[dict[str, Any]]:
    """Public dicts for *records*, with family catalog variants attached."""

    models = [public_model(row) for row in records]
    attach_catalog_variants(models)
    return models


async def upsert_discovered_models(
    db: AsyncSession,
    provider_key: str,
    discovered: list[dict[str, Any]],
    *,
    mode: str = "full",
) -> dict[str, int]:
    """Stage 5 of the scanner: deduplicated, override-preserving sync.

    Models are deduplicated by ``(project, provider, provider_model_id)``.
    Administrator overrides (``capability_overrides_json``) are re-applied to
    the discovered four-state map so they always win and a rescan can never
    erase them; ``enabled`` is likewise never touched. In ``incremental`` /
    ``refresh`` / ``scheduled`` modes, entries whose raw provider payload is
    byte-identical to the stored metadata are left untouched and counted as
    unchanged.
    """

    key = normalized_provider_key(provider_key)
    existing = {row.provider_model_id: row for row in await list_models(db, key)}
    now = utcnow()
    added = 0
    updated = 0
    unchanged = 0
    incremental = mode in {"incremental", "refresh", "scheduled"}
    for item in discovered:
        model_id = str(item.get("provider_model_id") or "").strip()
        if not model_id:
            continue
        raw = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        # Canonical dump so incremental comparison is stable across runs.
        raw_dump = dumps(raw)
        row = existing.get(model_id)
        overrides = loads(row.capability_overrides_json, {}) if row is not None else {}
        if row is not None:
            if incremental and row.metadata_json == raw_dump:
                # Raw payload unchanged, but curated documented caps may
                # have been added since the row was last scanned (e.g.
                # text.reasoning for Gemini 4): merge any missing
                # documented-supported capabilities instead of skipping,
                # otherwise stale rows permanently miss thinking defaults.
                from app.ai.provider_docs import documented_spec as _doc_spec

                _spec = _doc_spec(key, model_id)
                _states = loads(row.capability_states_json, {})
                _changed = False
                for _cap, _entry in ((_spec or {}).get("capability_states") or {}).items():
                    if (
                        isinstance(_entry, dict)
                        and _entry.get("state") == "supported"
                        and str(_cap) not in _states
                    ):
                        _states[str(_cap)] = {
                            "state": "supported",
                            "notes": str(_entry.get("notes") or ""),
                            "source_url": str(_entry.get("source_url") or ""),
                        }
                        _changed = True
                if _changed:
                    apply_overrides(_states, overrides)
                    row.capability_states_json = dumps(_states)
                    row.capabilities_json = dumps(effective_capabilities(_states))
                    updated += 1
                else:
                    unchanged += 1
                continue
            updated += 1
        else:
            row = AIModel(
                id=new_uuid(),
                project_id=get_project_id(db),
                provider_key=key,
                provider_model_id=model_id,
                created_at=now,
            )
            db.add(row)
            added += 1
        # Verification stage: prefer the states the scanner computed (they may
        # come from a richer payload than raw alone), then re-apply stored
        # administrator overrides so a rescan never drops an admin decision.
        states = item.get("capability_states")
        states = (
            {k: dict(v) for k, v in states.items() if isinstance(v, dict)}
            if isinstance(states, dict)
            else {}
        )
        # Merge any provider-declared capability list into the state map: a
        # partial state map must never drop a capability the provider reported.
        provided = item.get("capabilities")
        if isinstance(provided, list):
            for cap in provided:
                cap = str(cap)
                if cap not in states:
                    states[cap] = {
                        "state": "supported",
                        "evidence": [
                            make_evidence(
                                "provider_api",
                                "discovery_payload",
                                "high",
                                "Capability provided by the discovery pipeline",
                            )
                        ],
                    }
        if not states:
            from app.ai.provider_docs import documented_spec

            states = build_capability_states(key, raw, {}, documented=documented_spec(key, model_id))
        apply_overrides(states, overrides)
        row.display_name = str(item.get("display_name") or model_id)[:255]
        row.metadata_json = raw_dump
        row.capabilities_json = dumps(effective_capabilities(states))
        row.capability_states_json = dumps(states)
        row.input_modalities_json = dumps(item.get("input_modalities") or [])
        row.output_modalities_json = dumps(item.get("output_modalities") or [])
        row.endpoints_json = dumps(item.get("endpoints") or [])
        row.reasoning_json = dumps(item.get("reasoning") or {})
        row.parameters_json = dumps(item.get("parameters") or [])
        row.variants_json = dumps(normalize_variants(item.get("variants") or []))
        row.context_window = item.get("context_window")
        row.max_output_tokens = item.get("max_output_tokens")
        # Only overwrite the hints when the provider actually declared them;
        # values entered from the provider's console survive a rescan otherwise.
        rate_limits = item.get("rate_limits")
        if isinstance(rate_limits, dict) and (rate_limits.get("rpm") or rate_limits.get("rpd")):
            row.rpm_limit = rate_limits.get("rpm")
            row.rpd_limit = rate_limits.get("rpd")
        row.family = str(item.get("family") or model_id)[:255]
        row.routing_suffix = str(item.get("routing_suffix") or "")[:80]
        row.input_cost_per_million = item.get("input_cost_per_million")
        row.output_cost_per_million = item.get("output_cost_per_million")
        row.source = "discovered"
        row.discovered_at = now
    await db.commit()
    return {"added": added, "updated": updated, "unchanged": unchanged}


async def add_manual_model(
    db: AsyncSession,
    provider_key: str,
    model_id: str,
    display_name: str,
    capabilities: list[str],
    *,
    context_window: int | None = None,
    variants: list[dict[str, Any]] | None = None,
) -> AIModel:
    key = normalized_provider_key(provider_key)
    if get_provider(key) is None and await get_custom_provider(db, key) is None:
        raise ValueError(f"Unknown provider: {provider_key}")
    model_id = str(model_id or "").strip()
    if not model_id:
        raise ValueError("A provider model id is required.")
    row = await db.scalar(
        select(AIModel).where(
            AIModel.project_id == get_project_id(db),
            AIModel.provider_key == key,
            AIModel.provider_model_id == model_id,
        )
    )
    if row is None:
        row = AIModel(
            id=new_uuid(),
            project_id=get_project_id(db),
            provider_key=key,
            provider_model_id=model_id,
            created_at=utcnow(),
        )
        db.add(row)
    row.display_name = (display_name or model_id).strip()[:255]
    row.capabilities_json = dumps(normalize_capabilities(capabilities))
    if variants is not None:
        row.variants_json = dumps(normalize_variants(variants))
    row.context_window = context_window
    row.source = "manual"
    row.discovered_at = utcnow()
    await db.commit()
    return row


async def set_model_rate_limits(
    db: AsyncSession,
    provider_key: str,
    updates: dict[str, tuple[int | None, int | None]],
) -> int:
    """Save provider-advertised model-level RPM/RPD rotation hints in bulk.

    These are informational: they let credential rotation prefer accounts with
    remaining budget for a model. AgentMesh never blocks a request based on them
    — the provider's own 429 is always authoritative.
    """

    key = normalized_provider_key(provider_key)
    rows = await list_models(db, key)
    changed = 0
    for row in rows:
        if row.id not in updates:
            continue
        rpm, rpd = updates[row.id]
        rpm = int(rpm) if rpm and int(rpm) > 0 else None
        rpd = int(rpd) if rpd and int(rpd) > 0 else None
        if row.rpm_limit != rpm or row.rpd_limit != rpd:
            row.rpm_limit = rpm
            row.rpd_limit = rpd
            changed += 1
    if changed:
        await db.commit()
    return changed


async def set_model_variants(db: AsyncSession, model_id: str, variants: Any) -> bool:
    """Replace a model's varieties with an administrator-edited list."""

    row = await get_model(db, model_id)
    if row is None:
        return False
    row.variants_json = dumps(normalize_variants(variants))
    await db.commit()
    return True


def variant_params(model: AIModel, variant_id: str) -> dict[str, Any]:
    """Return the option patch captured for a named variant.

    Matching is case-insensitive on the variant id. Unknown or empty variant
    ids resolve to an empty patch so callers never have to special-case them.
    """

    wanted = str(variant_id or "").strip().lower()
    if not wanted:
        return {}
    for variant in loads(model.variants_json, []):
        if not isinstance(variant, dict):
            continue
        if str(variant.get("id", "")).strip().lower() == wanted:
            params = variant.get("params")
            return dict(params) if isinstance(params, dict) else {}
    return {}


async def set_model_enabled(db: AsyncSession, model_id: str, enabled: bool) -> bool:
    row = await get_model(db, model_id)
    if row is None:
        return False
    row.enabled = bool(enabled)
    await db.commit()
    return True


async def set_model_capabilities(
    db: AsyncSession,
    model_id: str,
    overrides: dict[str, bool],
) -> bool:
    row = await get_model(db, model_id)
    if row is None:
        return False
    clean = {key: bool(value) for key, value in overrides.items() if isinstance(value, bool)}
    row.capability_overrides_json = dumps(clean)
    # Rebuild the four-state map *and* the effective list together so the
    # evidence panel and routing always agree with the override decision.
    from app.ai.provider_docs import documented_spec

    states = build_capability_states(
        row.provider_key,
        loads(row.metadata_json, {}),
        clean,
        documented=documented_spec(row.provider_key, row.provider_model_id),
    )
    row.capability_states_json = dumps(states)
    row.capabilities_json = dumps(effective_capabilities(states))
    await db.commit()
    return True


# ── MCP instances ───────────────────────────────────────────────────────────


async def list_instances(db: AsyncSession, instance_type: str | None = None) -> list[MCPInstance]:
    query = select(MCPInstance).where(MCPInstance.project_id == get_project_id(db))
    if instance_type:
        query = query.where(MCPInstance.instance_type == instance_type)
    return list((await db.scalars(query.order_by(MCPInstance.name))).all())


async def get_instance(db: AsyncSession, instance_id: str) -> MCPInstance | None:
    return await db.scalar(
        select(MCPInstance).where(
            MCPInstance.id == instance_id, MCPInstance.project_id == get_project_id(db)
        )
    )


async def get_instance_by_slug(db: AsyncSession, slug: str) -> MCPInstance | None:
    return await db.scalar(
        select(MCPInstance).where(
            MCPInstance.slug == slug.strip().lower(),
            MCPInstance.project_id == get_project_id(db),
        )
    )


def normalize_slug(value: str) -> str:
    import re

    slug = re.sub(r"[^a-z0-9-]+", "-", str(value or "").strip().lower()).strip("-")
    return slug[:80]


async def create_instance(
    db: AsyncSession,
    *,
    name: str,
    slug: str,
    description: str,
    instance_type: str,
    provider_key: str | None,
    provider_keys: list[str],
    routing_policy: str,
    config: dict[str, Any] | None = None,
) -> MCPInstance:
    if instance_type not in {"provider", "universal"}:
        raise ValueError("MCP type must be 'provider' or 'universal'.")
    normalized = normalize_slug(slug) or normalize_slug(name)
    if not normalized:
        raise ValueError("A unique identifier or name is required.")
    if instance_type == "provider" and get_provider(provider_key) is None:
        raise ValueError("Provider-based MCPs require a supported provider.")
    if instance_type == "universal" and not provider_keys:
        raise ValueError("Universal MCPs require at least one provider.")
    if await get_instance_by_slug(db, normalized) is not None:
        raise ValueError(f"An MCP instance with id '{normalized}' already exists.")
    keys = [normalized_provider_key(key) for key in provider_keys]
    keys = [key for key in dict.fromkeys(keys) if get_provider(key)]
    if instance_type == "provider":
        keys = [normalized_provider_key(str(provider_key))]
    record = MCPInstance(
        id=new_uuid(),
        project_id=get_project_id(db),
        slug=normalized,
        name=name.strip()[:120] or normalized,
        description=description.strip(),
        instance_type=instance_type,
        provider_key=keys[0] if instance_type == "provider" else None,
        provider_keys_json=dumps(keys),
        routing_policy=routing_policy,
        config_json=dumps(config or {}),
        created_at=utcnow(),
    )
    db.add(record)
    await db.commit()
    return record


async def update_instance(
    db: AsyncSession,
    instance_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    enabled: bool | None = None,
    routing_policy: str | None = None,
    provider_keys: list[str] | None = None,
    config: dict[str, Any] | None = None,
) -> MCPInstance | None:
    record = await get_instance(db, instance_id)
    if record is None:
        return None
    if name is not None:
        record.name = name.strip()[:120] or record.name
    if description is not None:
        record.description = description.strip()
    if enabled is not None:
        record.enabled = bool(enabled)
    if routing_policy is not None:
        record.routing_policy = routing_policy
    if provider_keys is not None and record.instance_type == "universal":
        keys = [normalized_provider_key(key) for key in provider_keys]
        keys = [key for key in dict.fromkeys(keys) if get_provider(key)]
        if not keys:
            raise ValueError("Universal MCPs require at least one provider.")
        record.provider_keys_json = dumps(keys)
    if config is not None:
        record.config_json = dumps(config)
    await db.commit()
    return record


async def delete_instance(db: AsyncSession, instance_id: str) -> bool:
    record = await get_instance(db, instance_id)
    if record is None:
        return False
    await db.execute(delete(MCPInstanceModel).where(MCPInstanceModel.instance_id == record.id))
    await db.delete(record)
    await db.commit()
    return True


async def _unique_instance_slug(db: AsyncSession, desired: str) -> str:
    """Return a slug that is free in this project, hashing if needed.

    A user-supplied id is honored when it is free. Otherwise a short hash of the
    desired id plus a timestamp is appended so duplicates never collide, with a
    numeric counter as a final fallback.
    """

    base = normalize_slug(desired) or "mcp"
    if await get_instance_by_slug(db, base) is None:
        return base
    digest = hashlib.sha256(f"{base}{utcnow().isoformat()}{new_uuid()}".encode()).hexdigest()[:6]
    hashed = f"{base}-{digest}"[:80]
    if await get_instance_by_slug(db, hashed) is None:
        return hashed
    for counter in range(2, 200):
        candidate = f"{base}-{counter}"[:80]
        if await get_instance_by_slug(db, candidate) is None:
            return candidate
    raise ValueError("Could not generate a unique MCP id.")


async def duplicate_instance(
    db: AsyncSession,
    source_id: str,
    *,
    new_slug: str = "",
    new_name: str = "",
) -> MCPInstance:
    """Clone an MCP instance so a sibling model can be served quickly.

    Providers often meter quotas per model, so running a second model from the
    same provider as its own endpoint means repeating the whole setup. This
    copies the instance's provider binding, routing policy, retry/rotation
    configuration and model assignments, then hands back a new instance with a
    fresh id. Keys are shared through the provider (never copied). The duplicate
    starts enabled so the "copy, swap the model, done" flow works immediately;
    it can be disabled from its detail page at any time.
    """

    source = await get_instance(db, source_id)
    if source is None:
        raise ValueError("MCP instance not found.")
    slug = await _unique_instance_slug(db, new_slug or f"{source.slug}-copy")
    record = MCPInstance(
        id=new_uuid(),
        project_id=get_project_id(db),
        slug=slug,
        name=(new_name.strip()[:120] if new_name.strip() else f"{source.name} (copy)"),
        description=source.description,
        instance_type=source.instance_type,
        provider_key=source.provider_key,
        provider_keys_json=source.provider_keys_json,
        enabled=True,
        routing_policy=source.routing_policy,
        round_robin_cursor=0,
        config_json=source.config_json,
        health_status="unknown",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(record)
    await db.commit()
    for assignment in await list_instance_models(db, source.id):
        db.add(
            MCPInstanceModel(
                id=new_uuid(),
                project_id=get_project_id(db),
                instance_id=record.id,
                model_id=assignment["model_id"],
                enabled=bool(assignment["enabled"]),
                priority=int(assignment["priority"]),
                alias=assignment["alias"],
                required_capabilities_json=dumps(assignment["required_capabilities"]),
                created_at=utcnow(),
            )
        )
    await db.commit()
    return record


# ── Instance model assignments ──────────────────────────────────────────────


async def list_instance_models(db: AsyncSession, instance_id: str) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(MCPInstanceModel)
            .where(
                MCPInstanceModel.project_id == get_project_id(db),
                MCPInstanceModel.instance_id == instance_id,
            )
            .order_by(MCPInstanceModel.priority)
        )
    ).all()
    models: dict[str, AIModel] = {row.id: row for row in await list_models(db)}
    result: list[dict[str, Any]] = []
    for row in rows:
        model = models.get(row.model_id)
        result.append(
            {
                "id": row.id,
                "instance_id": row.instance_id,
                "model_id": row.model_id,
                "enabled": bool(row.enabled),
                "priority": row.priority,
                "alias": row.alias,
                "required_capabilities": loads(row.required_capabilities_json, []),
                "provider_key": model.provider_key if model else "",
                "model": public_model(model) if model else None,
            }
        )
    return result


async def assign_model(
    db: AsyncSession,
    instance_id: str,
    model_id: str,
    *,
    priority: int = 100,
    alias: str = "",
    required_capabilities: list[str] | None = None,
) -> MCPInstanceModel:
    instance = await get_instance(db, instance_id)
    model = await get_model(db, model_id)
    if instance is None or model is None:
        raise ValueError("Instance or model not found.")
    if instance.instance_type == "provider" and model.provider_key != instance.provider_key:
        raise ValueError("A provider-based MCP can only use models from its own provider.")
    if instance.instance_type == "universal" and model.provider_key not in loads(
        instance.provider_keys_json, []
    ):
        raise ValueError("Model provider is not enabled for this universal MCP.")
    existing = await db.scalar(
        select(MCPInstanceModel).where(
            MCPInstanceModel.instance_id == instance_id,
            MCPInstanceModel.model_id == model_id,
        )
    )
    row = existing or MCPInstanceModel(
        id=new_uuid(),
        project_id=get_project_id(db),
        instance_id=instance_id,
        model_id=model_id,
        created_at=utcnow(),
    )
    if existing is None:
        db.add(row)
    row.enabled = True
    row.priority = int(priority)
    row.alias = (alias or "").strip()[:120]
    row.required_capabilities = dumps(normalize_capabilities(required_capabilities or []))
    await db.commit()
    return row


async def set_instance_model_enabled(db: AsyncSession, assignment_id: str, enabled: bool) -> bool:
    row = await db.scalar(
        select(MCPInstanceModel).where(
            MCPInstanceModel.id == assignment_id,
            MCPInstanceModel.project_id == get_project_id(db),
        )
    )
    if row is None:
        return False
    row.enabled = bool(enabled)
    await db.commit()
    return True


async def remove_instance_model(db: AsyncSession, assignment_id: str) -> bool:
    row = await db.scalar(
        select(MCPInstanceModel).where(
            MCPInstanceModel.id == assignment_id,
            MCPInstanceModel.project_id == get_project_id(db),
        )
    )
    if row is None:
        return False
    await db.delete(row)
    await db.commit()
    return True


# ── Model profiles ──────────────────────────────────────────────────────────


def normalize_profile_slug(value: str) -> str:
    return normalize_slug(value)


def public_profile(
    record: AIModelProfile,
    model: AIModel | None,
    credential: AIProviderCredential | None,
) -> dict[str, Any]:
    return {
        "id": record.id,
        "project_id": record.project_id,
        "provider_key": record.provider_key,
        "slug": record.slug,
        "name": record.name,
        "model_id": record.model_id,
        "source_profile_id": record.source_profile_id,
        "model": public_model(model) if model else None,
        "credential_id": record.credential_id,
        "credential": public_credential(credential) if credential else None,
        "credential_rotation": record.credential_rotation,
        "variant": record.variant,
        "use_case": record.use_case or "general",
        "use_case_label": use_case_label(record.use_case),
        "context_mode": record.context_mode or "flexible",
        "context_window": record.context_window,
        "base_url_override": record.base_url_override,
        "priority": record.priority,
        "enabled": bool(record.enabled),
        "config": loads(record.config_json, {}),
    }


async def list_profiles(
    db: AsyncSession, provider_key: str | None = None
) -> list[dict[str, Any]]:
    query = select(AIModelProfile).where(AIModelProfile.project_id == get_project_id(db))
    if provider_key:
        query = query.where(
            AIModelProfile.provider_key == normalized_provider_key(provider_key)
        )
    records = list((await db.scalars(query.order_by(AIModelProfile.name))).all())
    models = {row.id: row for row in await list_models(db)}
    credentials = {row.id: row for row in await list_credentials(db)}
    return [
        public_profile(record, models.get(record.model_id), credentials.get(record.credential_id))
        for record in records
    ]


async def get_profile(db: AsyncSession, profile_id: str) -> AIModelProfile | None:
    return await db.scalar(
        select(AIModelProfile).where(
            AIModelProfile.id == profile_id,
            AIModelProfile.project_id == get_project_id(db),
        )
    )


async def profile_family_ids(db: AsyncSession, profile_ids: set[str]) -> set[str]:
    """Return profile IDs sharing a copy lineage with any supplied profile."""
    profiles = await _all_profiles(db)
    by_id = {row.id: row for row in profiles}
    roots: set[str] = set()
    for profile_id in profile_ids:
        current = by_id.get(profile_id)
        seen: set[str] = set()
        while current is not None and current.source_profile_id and current.id not in seen:
            seen.add(current.id)
            current = by_id.get(current.source_profile_id)
        if current is not None:
            roots.add(current.id)
    family: set[str] = set()
    for profile in profiles:
        current = profile
        seen = set()
        while current.source_profile_id and current.id not in seen:
            seen.add(current.id)
            parent = by_id.get(current.source_profile_id)
            if parent is None:
                break
            current = parent
        if current.id in roots:
            family.add(profile.id)
    return family


async def get_profile_by_slug(db: AsyncSession, slug: str) -> AIModelProfile | None:
    return await db.scalar(
        select(AIModelProfile).where(
            AIModelProfile.slug == normalize_profile_slug(slug),
            AIModelProfile.project_id == get_project_id(db),
        )
    )


DEFAULT_PROFILE_SLUG = "default"


async def ensure_default_profile(db: AsyncSession) -> AIModelProfile | None:
    """Guarantee the permanent "Default" profile exists.

    It is created bare — no provider, no model — so it can be used as a
    starting point and completed later from its detail page. If it already
    exists (including one the administrator has since configured) it is left
    untouched. Returns the profile, or None when the schema still forbids a
    provider-less row (a pre-migration database).
    """

    existing = await get_profile_by_slug(db, DEFAULT_PROFILE_SLUG)
    if existing is not None:
        return existing
    record = AIModelProfile(
        id=new_uuid(),
        project_id=get_project_id(db),
        provider_key=None,
        slug=DEFAULT_PROFILE_SLUG,
        name="Default",
        model_id=None,
        credential_rotation="round_robin",
        use_case="general",
        context_mode="flexible",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(record)
    try:
        await db.commit()
    except Exception:
        # A database that has not run the nullable-column migration yet rejects
        # a provider-less row; leave it alone rather than failing startup.
        await db.rollback()
        return None
    return record


async def complete_profile_setup(
    db: AsyncSession, profile_id: str, provider_key: str, model_id: str
) -> AIModelProfile | None:
    """Bind a bare profile (the "Default" one) to a provider and model.

    Only a profile that is not yet configured can be completed this way; a
    configured profile changes its model through :func:`update_profile`. The
    provider must be resolvable and the model must belong to it.
    """

    record = await get_profile(db, profile_id)
    if record is None:
        return None
    if record.model_id is not None:
        raise ValueError("This profile is already configured.")
    key = normalized_provider_key(provider_key)
    if get_provider(key) is None and await get_custom_provider(db, key) is None:
        raise ValueError(f"Unknown provider: {provider_key}")
    model = await get_model(db, model_id)
    if model is None:
        raise ValueError("Model not found. Scan or register the model first.")
    if model.provider_key != key:
        raise ValueError("That model belongs to a different provider.")
    record.provider_key = key
    record.model_id = model.id
    # Seed the use case from the model's real capabilities if still generic.
    if not record.use_case or record.use_case == "general":
        record.use_case = infer_use_case(loads(model.capabilities_json, []))
    record.updated_at = utcnow()
    await db.commit()
    return record


async def _unique_profile_slug(db: AsyncSession, desired: str) -> str:
    """Derive a URL-safe, unique profile slug from a display name.

    The slug is lowercased with non-alphanumerics collapsed to hyphens
    ("Primary Assistant" → "primary-assistant"). When the name is already taken —
    which is exactly what happens when a profile is duplicated — the next free
    number is used (``primary-assistant-2``, ``-3``, …) so the id stays readable and
    predictable instead of falling back to a random hash.
    """

    base = normalize_profile_slug(desired) or "profile"
    if await get_profile_by_slug(db, base) is None:
        return base
    for counter in range(2, 1000):
        candidate = f"{base}-{counter}"[:80]
        if await get_profile_by_slug(db, candidate) is None:
            return candidate
    raise ValueError("Could not generate a unique profile id.")


async def suggest_profile_slug(db: AsyncSession, desired: str) -> str:
    """The slug that *would* be used for *desired* (for live form previews)."""

    return await _unique_profile_slug(db, desired)


async def create_profile(
    db: AsyncSession,
    *,
    provider_key: str,
    name: str,
    model_id: str,
    source_profile_id: str | None = None,
    slug: str = "",
    credential_id: str | None = None,
    credential_rotation: str = "round_robin",
    variant: str = "",
    use_case: str = "",
    context_mode: str = "flexible",
    context_window: int | None = None,
    base_url_override: str = "",
    priority: int = 100,
    enabled: bool = True,
    config: dict[str, Any] | None = None,
) -> AIModelProfile:
    key = normalized_provider_key(provider_key)
    if get_provider(key) is None and await get_custom_provider(db, key) is None:
        raise ValueError(f"Unknown provider: {provider_key}")
    model = await get_model(db, model_id)
    if model is None:
        raise ValueError("Model not found. Scan or register the model first.")
    if model.provider_key != key:
        raise ValueError("That model belongs to a different provider.")
    if credential_id:
        credential = await get_credential(db, credential_id)
        if credential is None or credential.provider_key != key:
            raise ValueError("Credential not found for this provider.")
    # When the administrator did not pick a use case, infer it from the model's
    # real capabilities so a video model is tagged as video generation, etc.
    resolved_use_case = (
        use_case if is_use_case(use_case) else infer_use_case(loads(model.capabilities_json, []))
    )
    resolved_mode = context_mode if context_mode in {"flexible", "custom"} else "flexible"
    slug = await _unique_profile_slug(db, slug or name)
    record = AIModelProfile(
        id=new_uuid(),
        project_id=get_project_id(db),
        provider_key=key,
        slug=slug,
        name=(name or slug).strip()[:120],
        model_id=model.id,
        source_profile_id=source_profile_id,
        credential_id=credential_id or None,
        credential_rotation=credential_rotation,
        variant=(variant or "").strip()[:120],
        use_case=resolved_use_case,
        context_mode=resolved_mode,
        context_window=context_window if resolved_mode == "custom" else None,
        base_url_override=(base_url_override or "").strip()[:500],
        priority=int(priority),
        enabled=bool(enabled),
        config_json=dumps(config if config is not None else provider_serving_config(public_model(model))),
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(record)
    await db.commit()
    return record


async def update_profile(
    db: AsyncSession,
    profile_id: str,
    *,
    name: str | None = None,
    model_id: str | None = None,
    credential_id: str | None = None,
    credential_rotation: str | None = None,
    variant: str | None = None,
    use_case: str | None = None,
    context_mode: str | None = None,
    context_window: int | None = None,
    base_url_override: str | None = None,
    priority: int | None = None,
    enabled: bool | None = None,
    config: dict[str, Any] | None = None,
) -> AIModelProfile | None:
    record = await get_profile(db, profile_id)
    if record is None:
        return None
    if name is not None:
        record.name = name.strip()[:120] or record.name
    if model_id is not None and model_id != record.model_id:
        model = await get_model(db, model_id)
        if model is None:
            raise ValueError("Model not found.")
        if model.provider_key != record.provider_key:
            raise ValueError("That model belongs to a different provider.")
        record.model_id = model.id
        # Keep the use case in sync with the new model unless told otherwise.
        if use_case is None:
            record.use_case = infer_use_case(loads(model.capabilities_json, []))
        # Re-derive the provider-reported serving configuration for the new
        # model unless the caller supplied an explicit configuration.
        if config is None:
            record.config_json = dumps(provider_serving_config(public_model(model)))
    if credential_id is not None:
        if credential_id:
            credential = await get_credential(db, credential_id)
            if credential is None or credential.provider_key != record.provider_key:
                raise ValueError("Credential not found for this provider.")
            record.credential_id = credential.id
        else:
            record.credential_id = None
    if credential_rotation is not None:
        record.credential_rotation = credential_rotation
    if variant is not None:
        record.variant = variant.strip()[:120]
    if use_case is not None and is_use_case(use_case):
        record.use_case = use_case
    if context_mode is not None:
        record.context_mode = context_mode if context_mode in {"flexible", "custom"} else "flexible"
    if context_window is not None and record.context_mode == "custom":
        record.context_window = context_window
    if record.context_mode == "flexible":
        # Flexible profiles always adapt to the model; never keep a pinned size.
        record.context_window = None
    if base_url_override is not None:
        record.base_url_override = base_url_override.strip()[:500]
    if priority is not None:
        record.priority = int(priority)
    if enabled is not None:
        record.enabled = bool(enabled)
    if config is not None:
        record.config_json = dumps(config)
    record.updated_at = utcnow()
    await db.commit()
    return record


async def delete_profile(db: AsyncSession, profile_id: str) -> bool:
    record = await get_profile(db, profile_id)
    if record is None:
        return False
    await db.execute(delete(MCPInstanceProfile).where(MCPInstanceProfile.profile_id == record.id))
    from app.ai.profile_tokens import delete_profile_tokens

    await delete_profile_tokens(db, record.id)
    await db.delete(record)
    await db.commit()
    return True


async def duplicate_profile(
    db: AsyncSession,
    profile_id: str,
    *,
    new_name: str = "",
    new_slug: str = "",
    model_id: str = "",
    credential_id: str | None = None,
    variant: str | None = None,
    base_url_override: str | None = None,
    priority: int | None = None,
) -> AIModelProfile:
    """Copy a profile's configuration as an independent new profile.

    Secrets are never copied: the duplicate references an existing credential by
    id (defaulting to the source's, which the administrator can change) rather
    than duplicating key material. The model, variant, base URL override and
    priority can each be replaced for the new profile.
    """

    source = await get_profile(db, profile_id)
    if source is None:
        raise ValueError("Model profile not found.")
    target_model = model_id or source.model_id
    target_credential = credential_id if credential_id is not None else source.credential_id
    source_config = loads(source.config_json, {})
    target_model_row = await get_model(db, target_model)
    # Legacy profiles have an empty config_json; derive the full provider
    # serving configuration for them (and whenever the target model changes).
    config = (
        provider_serving_config(public_model(target_model_row))
        if (target_model != source.model_id or not source_config) and target_model_row is not None
        else source_config
    )
    return await create_profile(
        db,
        provider_key=source.provider_key,
        name=new_name or f"{source.name} (copy)",
        slug=new_slug,
        model_id=target_model,
        source_profile_id=source.id,
        credential_id=target_credential,
        credential_rotation=source.credential_rotation,
        variant=source.variant if variant is None else variant,
        # The use case is re-inferred from the target model; the context
        # preference carries over so a duplicated profile keeps its behaviour.
        context_mode=source.context_mode,
        context_window=source.context_window,
        base_url_override=source.base_url_override if base_url_override is None else base_url_override,
        priority=source.priority if priority is None else priority,
        enabled=source.enabled,
        config=config,
    )


# ── Instance ↔ profile links ────────────────────────────────────────────────


async def list_instance_profiles(db: AsyncSession, instance_id: str) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(MCPInstanceProfile)
            .where(
                MCPInstanceProfile.project_id == get_project_id(db),
                MCPInstanceProfile.instance_id == instance_id,
            )
            .order_by(MCPInstanceProfile.priority, MCPInstanceProfile.created_at)
        )
    ).all()
    profiles = {row.id: row for row in await _all_profiles(db)}
    models = {row.id: row for row in await list_models(db)}
    credentials = {row.id: row for row in await list_credentials(db)}
    result: list[dict[str, Any]] = []
    for row in rows:
        profile = profiles.get(row.profile_id)
        if profile is None:
            continue
        result.append(
            {
                "id": row.id,
                "instance_id": row.instance_id,
                "profile_id": row.profile_id,
                "enabled": bool(row.enabled),
                "alias": row.alias,
                "priority": row.priority,
                "profile": public_profile(
                    profile, models.get(profile.model_id), credentials.get(profile.credential_id)
                ),
            }
        )
    return result


async def _all_profiles(db: AsyncSession) -> list[AIModelProfile]:
    return list(
        (
            await db.scalars(
                select(AIModelProfile).where(AIModelProfile.project_id == get_project_id(db))
            )
        ).all()
    )


async def attach_profile(
    db: AsyncSession,
    instance_id: str,
    profile_id: str,
    *,
    alias: str = "",
    priority: int = 0,
    enabled: bool = True,
) -> MCPInstanceProfile:
    instance = await get_instance(db, instance_id)
    profile = await get_profile(db, profile_id)
    if instance is None or profile is None:
        raise ValueError("Instance or profile not found.")
    if instance.instance_type == "provider" and profile.provider_key != instance.provider_key:
        raise ValueError("A provider-based MCP can only use profiles from its own provider.")
    if instance.instance_type == "universal" and profile.provider_key not in loads(
        instance.provider_keys_json, []
    ):
        raise ValueError("Profile provider is not enabled for this universal MCP.")
    existing = await db.scalar(
        select(MCPInstanceProfile).where(
            MCPInstanceProfile.instance_id == instance_id,
            MCPInstanceProfile.profile_id == profile_id,
        )
    )
    if existing is not None:
        raise ValueError("This profile is already attached to the MCP.")
    row = MCPInstanceProfile(
        id=new_uuid(),
        project_id=get_project_id(db),
        instance_id=instance_id,
        profile_id=profile_id,
        enabled=bool(enabled),
        alias=(alias or "").strip()[:120],
        priority=int(priority),
        created_at=utcnow(),
    )
    db.add(row)
    await db.commit()
    return row


async def set_instance_profile_enabled(db: AsyncSession, link_id: str, enabled: bool) -> bool:
    row = await db.scalar(
        select(MCPInstanceProfile).where(
            MCPInstanceProfile.id == link_id,
            MCPInstanceProfile.project_id == get_project_id(db),
        )
    )
    if row is None:
        return False
    row.enabled = bool(enabled)
    await db.commit()
    return True


async def detach_profile(db: AsyncSession, link_id: str) -> bool:
    row = await db.scalar(
        select(MCPInstanceProfile).where(
            MCPInstanceProfile.id == link_id,
            MCPInstanceProfile.project_id == get_project_id(db),
        )
    )
    if row is None:
        return False
    await db.delete(row)
    await db.commit()
    return True


# ── Universal aliases ───────────────────────────────────────────────────────


async def list_aliases(db: AsyncSession) -> list[dict[str, Any]]:
    aliases = (
        await db.scalars(
            select(UniversalAlias)
            .where(UniversalAlias.project_id == get_project_id(db))
            .order_by(UniversalAlias.alias)
        )
    ).all()
    implementations = (
        await db.scalars(
            select(UniversalAliasImplementation).where(
                UniversalAliasImplementation.project_id == get_project_id(db)
            )
        )
    ).all()
    models: dict[str, AIModel] = {row.id: row for row in await list_models(db)}
    by_alias: dict[str, list[dict[str, Any]]] = {}
    for impl in implementations:
        model = models.get(impl.model_id)
        by_alias.setdefault(impl.alias_id, []).append(
            {
                "id": impl.id,
                "model_id": impl.model_id,
                "provider_key": model.provider_key if model else "",
                "label": model.display_name if model else impl.model_id,
                "enabled": bool(impl.enabled),
                "priority": impl.priority,
                "required_capabilities": loads(impl.required_capabilities_json, []),
                "note": impl.note,
            }
        )
    return [
        {
            "id": alias.id,
            "alias": alias.alias,
            "description": alias.description,
            "implementations": sorted(
                by_alias.get(alias.id, []), key=lambda item: item["priority"]
            ),
        }
        for alias in aliases
    ]


async def create_alias(db: AsyncSession, alias: str, description: str = "") -> UniversalAlias:
    value = str(alias or "").strip().lower()
    if not value or len(value) > 120:
        raise ValueError("A logical model id (1-120 characters) is required.")
    if await db.scalar(
        select(UniversalAlias).where(
            UniversalAlias.project_id == get_project_id(db), UniversalAlias.alias == value
        )
    ):
        raise ValueError(f"Logical model '{value}' already exists.")
    row = UniversalAlias(
        id=new_uuid(),
        project_id=get_project_id(db),
        alias=value,
        description=description.strip(),
        created_at=utcnow(),
    )
    db.add(row)
    await db.commit()
    return row


async def delete_alias(db: AsyncSession, alias_id: str) -> bool:
    row = await db.scalar(
        select(UniversalAlias).where(
            UniversalAlias.id == alias_id, UniversalAlias.project_id == get_project_id(db)
        )
    )
    if row is None:
        return False
    await db.execute(
        delete(UniversalAliasImplementation).where(UniversalAliasImplementation.alias_id == row.id)
    )
    await db.delete(row)
    await db.commit()
    return True


async def add_implementation(
    db: AsyncSession,
    alias_id: str,
    model_id: str,
    *,
    priority: int = 100,
    required_capabilities: list[str] | None = None,
    note: str = "",
) -> UniversalAliasImplementation:
    alias = await db.scalar(
        select(UniversalAlias).where(
            UniversalAlias.id == alias_id, UniversalAlias.project_id == get_project_id(db)
        )
    )
    model = await get_model(db, model_id)
    if alias is None or model is None:
        raise ValueError("Alias or model not found.")
    existing = await db.scalar(
        select(UniversalAliasImplementation).where(
            UniversalAliasImplementation.alias_id == alias_id,
            UniversalAliasImplementation.model_id == model_id,
        )
    )
    row = existing or UniversalAliasImplementation(
        id=new_uuid(),
        project_id=get_project_id(db),
        alias_id=alias_id,
        model_id=model_id,
        created_at=utcnow(),
    )
    if existing is None:
        db.add(row)
    row.enabled = True
    row.priority = int(priority)
    row.required_capabilities_json = dumps(normalize_capabilities(required_capabilities or []))
    row.note = note.strip()
    await db.commit()
    return row


async def set_implementation_enabled(db: AsyncSession, implementation_id: str, enabled: bool) -> bool:
    row = await db.scalar(
        select(UniversalAliasImplementation).where(
            UniversalAliasImplementation.id == implementation_id,
            UniversalAliasImplementation.project_id == get_project_id(db),
        )
    )
    if row is None:
        return False
    row.enabled = bool(enabled)
    await db.commit()
    return True


async def delete_implementation(db: AsyncSession, implementation_id: str) -> bool:
    row = await db.scalar(
        select(UniversalAliasImplementation).where(
            UniversalAliasImplementation.id == implementation_id,
            UniversalAliasImplementation.project_id == get_project_id(db),
        )
    )
    if row is None:
        return False
    await db.delete(row)
    await db.commit()
    return True


# ── Usage and errors ────────────────────────────────────────────────────────


async def record_usage(
    db: AsyncSession,
    *,
    instance_id: str | None,
    provider_key: str,
    credential_id: str | None,
    model_id: str | None,
    requested_model: str,
    operation: str,
    capability: str,
    status: str,
    latency_ms: int | None,
    error_code: str | None = None,
) -> None:
    db.add(
        AIUsageRecord(
            id=new_uuid(),
            project_id=get_project_id(db),
            instance_id=instance_id,
            provider_key=provider_key,
            credential_id=credential_id,
            model_id=model_id,
            requested_model=requested_model[:120],
            operation=operation,
            capability=capability,
            status=status,
            latency_ms=latency_ms,
            error_code=error_code,
            created_at=utcnow(),
        )
    )
    await db.commit()


async def record_error(
    db: AsyncSession,
    *,
    instance_id: str | None,
    provider_key: str,
    credential_id: str | None,
    model_id: str | None,
    stage: str,
    code: str,
    message: str,
    status_code: int | None = None,
) -> None:
    recent = await db.scalar(
        select(AIErrorLog).where(
            AIErrorLog.project_id == get_project_id(db),
            AIErrorLog.provider_key == provider_key,
            AIErrorLog.stage == stage,
            AIErrorLog.code == code,
            AIErrorLog.message == message[:500],
        ).order_by(AIErrorLog.created_at.desc())
    )
    if recent is not None:
        recent.occurrences += 1
        recent.updated_at = utcnow()
    else:
        db.add(
            AIErrorLog(
                id=new_uuid(),
                project_id=get_project_id(db),
                instance_id=instance_id,
                provider_key=provider_key,
                credential_id=credential_id,
                model_id=model_id,
                stage=stage,
                code=code,
                message=message[:500],
                status_code=status_code,
                created_at=utcnow(),
            )
        )
    await db.commit()


async def recent_usage(db: AsyncSession, limit: int = 100) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(AIUsageRecord)
            .where(AIUsageRecord.project_id == get_project_id(db))
            .order_by(AIUsageRecord.created_at.desc())
            .limit(limit)
        )
    ).all()
    return [
        {
            "id": row.id,
            "instance_id": row.instance_id,
            "provider_key": row.provider_key,
            "requested_model": row.requested_model,
            "model_id": row.model_id,
            "operation": row.operation,
            "capability": row.capability,
            "status": row.status,
            "latency_ms": row.latency_ms,
            "error_code": row.error_code or "",
            "created_at": row.created_at.isoformat() if row.created_at else "",
        }
        for row in rows
    ]


async def recent_errors(db: AsyncSession, limit: int = 100) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(AIErrorLog)
            .where(AIErrorLog.project_id == get_project_id(db))
            .order_by(AIErrorLog.created_at.desc())
            .limit(limit)
        )
    ).all()
    return [
        {
            "id": row.id,
            "instance_id": row.instance_id,
            "provider_key": row.provider_key,
            "stage": row.stage,
            "code": row.code,
            "message": row.message,
            "status_code": row.status_code,
            "occurrences": row.occurrences,
            "created_at": row.created_at.isoformat() if row.created_at else "",
        }
        for row in rows
    ]


async def usage_summary(db: AsyncSession) -> dict[str, Any]:
    """Aggregate usage telemetry in SQL instead of loading every row."""

    project_id = get_project_id(db)
    totals = (
        await db.execute(
            select(
                func.count(AIUsageRecord.id),
                func.coalesce(
                    func.sum(case((AIUsageRecord.status == "success", 1), else_=0)), 0
                ),
                func.coalesce(
                    func.sum(case((AIUsageRecord.status == "error", 1), else_=0)), 0
                ),
                func.avg(AIUsageRecord.latency_ms),
            ).where(AIUsageRecord.project_id == project_id)
        )
    ).one()
    provider_rows = (
        await db.execute(
            select(AIUsageRecord.provider_key, func.count(AIUsageRecord.id))
            .where(AIUsageRecord.project_id == project_id)
            .group_by(AIUsageRecord.provider_key)
        )
    ).all()
    operation_rows = (
        await db.execute(
            select(AIUsageRecord.operation, func.count(AIUsageRecord.id))
            .where(AIUsageRecord.project_id == project_id)
            .group_by(AIUsageRecord.operation)
        )
    ).all()
    avg_latency = totals[3]
    return {
        "total": int(totals[0] or 0),
        "success": int(totals[1] or 0),
        "failed": int(totals[2] or 0),
        "avg_latency_ms": int(float(avg_latency)) if avg_latency is not None else 0,
        "by_provider": {str(key or ""): int(count) for key, count in provider_rows},
        "by_operation": {str(key or ""): int(count) for key, count in operation_rows},
    }


# ── Discovery runs (scanner history) ────────────────────────────────────────


async def create_discovery_run(
    db: AsyncSession, provider_key: str, mode: str, credential_label: str = ""
) -> AIDiscoveryRun:
    record = AIDiscoveryRun(
        id=new_uuid(),
        project_id=get_project_id(db),
        provider_key=normalized_provider_key(provider_key),
        mode=mode if mode in {"full", "incremental", "refresh", "scheduled"} else "full",
        status="running",
        credential_label=str(credential_label or "")[:120],
        started_at=utcnow(),
    )
    db.add(record)
    await db.commit()
    return record


async def finish_discovery_run(
    db: AsyncSession,
    run_id: str,
    *,
    status: str,
    counts: dict[str, int] | None = None,
    errors: list[str] | None = None,
    stages: dict[str, Any] | None = None,
) -> None:
    record = await db.get(AIDiscoveryRun, run_id)
    if record is None:
        return
    record.status = status if status in {"running", "success", "partial", "failed"} else "failed"
    for field in ("models_found", "models_added", "models_updated", "models_unchanged"):
        value = (counts or {}).get(field)
        if isinstance(value, int):
            setattr(record, field, value)
    record.errors_json = dumps(list(errors or [])[:20])
    record.stages_json = dumps(stages or {})
    record.finished_at = utcnow()
    await db.commit()


def public_discovery_run(record: AIDiscoveryRun) -> dict[str, Any]:
    return {
        "id": record.id,
        "provider_key": record.provider_key,
        "mode": record.mode,
        "status": record.status,
        "credential_label": record.credential_label,
        "models_found": record.models_found,
        "models_added": record.models_added,
        "models_updated": record.models_updated,
        "models_unchanged": record.models_unchanged,
        "errors": loads(record.errors_json, []),
        "stages": loads(record.stages_json, {}),
        "started_at": record.started_at.isoformat() if record.started_at else None,
        "finished_at": record.finished_at.isoformat() if record.finished_at else None,
    }


async def list_discovery_runs(
    db: AsyncSession, provider_key: str | None = None, *, limit: int = 20
) -> list[dict[str, Any]]:
    query = select(AIDiscoveryRun).where(AIDiscoveryRun.project_id == get_project_id(db))
    if provider_key:
        query = query.where(AIDiscoveryRun.provider_key == normalized_provider_key(provider_key))
    records = (
        await db.scalars(query.order_by(AIDiscoveryRun.started_at.desc()).limit(max(1, limit)))
    ).all()
    return [public_discovery_run(row) for row in records]


# ── Custom capability definitions (dynamic registry persistence) ────────────


async def register_capability_definition(
    db: AsyncSession,
    *,
    capability_key: str,
    category: str,
    label: str = "",
    description: str = "",
    source_provider: str = "",
) -> AICapabilityDefinition | None:
    """Persist a custom capability and register it in the live registry.

    This is how a newly introduced capability works everywhere — scanner,
    catalog, filters — without any change to the model database schema.
    """

    from app.ai import capabilities as capability_registry

    key = str(capability_key or "").strip().lower()
    if not capability_registry.register_capability(category, key, label or key, description):
        return None
    existing = await db.scalar(
        select(AICapabilityDefinition).where(
            AICapabilityDefinition.project_id == get_project_id(db),
            AICapabilityDefinition.capability_key == key,
        )
    )
    if existing is not None:
        existing.category = str(category)[:40]
        existing.label = str(label or key)[:160]
        existing.description = str(description or "")
        if source_provider:
            existing.source_provider = normalized_provider_key(source_provider)
        record = existing
    else:
        record = AICapabilityDefinition(
            id=new_uuid(),
            project_id=get_project_id(db),
            capability_key=key,
            category=str(category)[:40],
            label=str(label or key)[:160],
            description=str(description or ""),
            source_provider=normalized_provider_key(source_provider),
            created_at=utcnow(),
        )
        db.add(record)
    await db.commit()
    return record


async def list_capability_definitions(db: AsyncSession) -> list[dict[str, Any]]:
    records = (
        await db.scalars(
            select(AICapabilityDefinition)
            .where(AICapabilityDefinition.project_id == get_project_id(db))
            .order_by(AICapabilityDefinition.capability_key)
        )
    ).all()
    return [
        {
            "id": row.id,
            "capability_key": row.capability_key,
            "category": row.category,
            "label": row.label,
            "description": row.description,
            "source_provider": row.source_provider,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in records
    ]


async def load_capability_definitions() -> int:
    """Re-register persisted custom capabilities at startup. Returns count."""

    from app.ai import capabilities as capability_registry

    count = 0
    async with AsyncSessionLocal() as db:
        for row in await list_capability_definitions(db):
            if capability_registry.register_capability(
                row["category"], row["capability_key"], row["label"], row["description"]
            ):
                count += 1
    return count
