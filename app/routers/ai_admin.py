"""Website management UI and admin API for the AI infrastructure.

Human routes require the existing site session and protect every mutation with
the shared CSRF token. Machine routes reuse the project-scoped
``/api/v1/*`` conventions and the ``admin`` API scope.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import catalog
from app.ai.capabilities import (
    CAPABILITIES,
    CAPABILITY_SECTIONS,
    OPERATION_CAPABILITIES,
    capability_sections,
)
from app.ai.discovery import discover_models, suggest_alias_groups
from app.ai.models import MCPInstance
from app.ai.registry import PROVIDERS
from app.ai.routing import (
    CREDENTIAL_ROTATIONS,
    ROUTING_POLICIES,
    RoutingError,
    check_credential,
    execute,
)
from app.database import get_db
from app.security import decrypt_secret, require_api_scope, require_site_auth, validate_csrf
from app.templating import flash, get_base_url, render

logger = logging.getLogger(__name__)

dashboard_router = APIRouter(include_in_schema=False, dependencies=[Depends(require_site_auth)])
api_router = APIRouter(
    prefix="/api/v1/ai", tags=["AI"], dependencies=[Depends(require_api_scope("admin"))]
)
DbDep = Annotated[AsyncSession, Depends(get_db)]


def _guard(request: Request, token: str) -> None:
    if not validate_csrf(request, token):
        raise HTTPException(status_code=400, detail="Invalid CSRF token.")


def _redirect(request: Request, path: str) -> RedirectResponse:
    return RedirectResponse(url=path, status_code=303)


def _split_list(value: str | list[str] | None) -> list[str]:
    """Accept either a comma-separated string or a repeated form field."""

    if value is None:
        return []
    if isinstance(value, list):
        items: list[str] = []
        for entry in value:
            items.extend(part.strip() for part in str(entry).split(","))
        return [item for item in items if item]
    return [part.strip() for part in str(value).split(",") if part.strip()]


async def _page(
    request: Request,
    db: AsyncSession,
    section: str,
    *,
    instance_id: str = "",
    **extra: Any,
):
    instances = await catalog.list_instances(db)
    assignments: dict[str, list[dict[str, Any]]] = {}
    for instance in instances:
        assignments[instance.id] = await catalog.list_instance_models(db, instance.id)
    selected_instance = next((item for item in instances if item.id == instance_id), None)
    providers = await catalog.list_provider_configs(db)
    custom_provider_rows = await catalog.list_custom_providers(db)
    custom_providers = [catalog.public_custom_provider(row) for row in custom_provider_rows]
    models = [catalog.public_model(item) for item in await catalog.list_models(db)]
    credential_rows = await catalog.list_credentials(db)
    credentials = [catalog.public_credential(item) for item in credential_rows]
    key_health = catalog.credential_health_counts(credential_rows)
    # Per-provider rotation pool so the admin can see the failover depth.
    pool: dict[str, dict[str, int]] = {}
    for row in credential_rows:
        entry = pool.setdefault(
            row.provider_key,
            {
                "total": 0,
                "active": 0,
                "rate_limited": 0,
                "quota_exhausted": 0,
                "temporarily_unavailable": 0,
                "invalid": 0,
                "disabled": 0,
            },
        )
        entry["total"] += 1
        entry[catalog.key_health_state(row)] += 1
    key_pool = [{"provider_key": key, **counts} for key, counts in sorted(pool.items())]
    aliases = await catalog.list_aliases(db)

    def _counts(key: str) -> tuple[int, int]:
        cred_count = sum(
            1 for cred in credentials if cred["provider_key"] == key and cred["enabled"]
        )
        model_count = sum(1 for model in models if model["provider_key"] == key)
        return cred_count, model_count

    provider_models = []
    for item in providers:
        cred_count, model_count = _counts(item["key"])
        provider_models.append({**item, "custom": False, "credential_count": cred_count, "model_count": model_count})
    for item in custom_providers:
        cred_count, model_count = _counts(item["key"])
        provider_models.append({**item, "custom": True, "credential_count": cred_count, "model_count": model_count})

    # Provider choices for every dropdown, built-in and custom alike.
    provider_options: list[dict[str, Any]] = [
        {"key": spec.key, "name": spec.name, "adapter": spec.adapter, "operations": list(spec.operations)}
        for spec in PROVIDERS.values()
    ]
    provider_options += [
        {
            "key": row.provider_key,
            "name": row.name,
            "adapter": row.adapter,
            "operations": catalog.loads(row.operations_json, []),
        }
        for row in custom_provider_rows
    ]
    return render(
        request,
        "ai.html",
        current_page="ai",
        mcp_base=get_base_url(request),
        section=section,
        sections=SECTIONS,
        model_capability_sections={
            item["id"]: capability_sections(item["capabilities"]) for item in models
        },
        instances=[catalog.public_instance(item) for item in instances],
        instance=catalog.public_instance(selected_instance) if selected_instance else None,
        assignments=assignments,
        providers=provider_models,
        custom_providers=custom_providers,
        credentials=credentials,
        key_health=key_health,
        key_pool=key_pool,
        models=models,
        aliases=aliases,
        capability_sections=capability_sections([]),
        capability_labels=CAPABILITIES,
        routing_policies=ROUTING_POLICIES,
        credential_rotations=CREDENTIAL_ROTATIONS,
        provider_options=provider_options,
        adapters=catalog.ADAPTERS,
        usage=await catalog.recent_usage(db, 80),
        errors=await catalog.recent_errors(db, 80),
        summary=await catalog.usage_summary(db),
        **extra,
    )


SECTIONS: list[dict[str, str]] = [
    {"key": "overview", "label": "AI Overview", "path": "/ai", "hint": "Infrastructure at a glance"},
    {"key": "instances", "label": "MCP Instances", "path": "/ai/instances", "hint": "All managed MCPs"},
    {
        "key": "provider-instances",
        "label": "Provider-Based MCPs",
        "path": "/ai/instances/provider",
        "hint": "One provider per MCP",
    },
    {
        "key": "universal-instances",
        "label": "Universal MCPs",
        "path": "/ai/instances/universal",
        "hint": "Many providers, one logical model",
    },
    {"key": "providers", "label": "AI Providers", "path": "/ai/providers", "hint": "Endpoints and discovery"},
    {"key": "credentials", "label": "API Credentials", "path": "/ai/credentials", "hint": "Encrypted keys and rotation"},
    {"key": "catalog", "label": "Model Catalog", "path": "/ai/catalog", "hint": "Discovered and manual models"},
    {
        "key": "capabilities",
        "label": "Model Capability Categories",
        "path": "/ai/capabilities",
        "hint": "Taxonomy and overrides",
    },
    {
        "key": "mappings",
        "label": "Universal Model Mapping",
        "path": "/ai/mappings",
        "hint": "Stable logical identifiers",
    },
    {"key": "routing", "label": "Routing and Failover", "path": "/ai/routing", "hint": "Policies and retries"},
    {"key": "analytics", "label": "Usage Analytics", "path": "/ai/analytics", "hint": "Requests and latency"},
    {"key": "health", "label": "Health Monitoring", "path": "/ai/health", "hint": "Key and provider status"},
    {"key": "errors", "label": "Error Logs", "path": "/ai/errors", "hint": "Operational failures"},
    {"key": "settings", "label": "Settings", "path": "/ai/settings", "hint": "Defaults and behavior"},
]


# ── Pages ───────────────────────────────────────────────────────────────────


@dashboard_router.get("/ai")
async def ai_overview(request: Request, db: DbDep):
    return await _page(request, db, "overview")


@dashboard_router.get("/ai/instances")
async def ai_instances(request: Request, db: DbDep):
    return await _page(request, db, "instances")


@dashboard_router.get("/ai/instances/provider")
async def ai_provider_instances(request: Request, db: DbDep):
    return await _page(request, db, "provider-instances")


@dashboard_router.get("/ai/instances/universal")
async def ai_universal_instances(request: Request, db: DbDep):
    return await _page(request, db, "universal-instances")


@dashboard_router.get("/ai/instances/detail/{instance_id}")
async def ai_instance_detail(request: Request, instance_id: str, db: DbDep):
    if await catalog.get_instance(db, instance_id) is None:
        raise HTTPException(status_code=404, detail="MCP instance not found.")
    test_result = request.session.pop("_ai_test_result", None)
    return await _page(
        request, db, "instance-detail", instance_id=instance_id, test_result=test_result
    )


@dashboard_router.get("/ai/providers")
async def ai_providers(request: Request, db: DbDep):
    return await _page(request, db, "providers")


@dashboard_router.get("/ai/credentials")
async def ai_credentials(request: Request, db: DbDep):
    return await _page(request, db, "credentials")


@dashboard_router.get("/ai/catalog")
async def ai_catalog_page(request: Request, db: DbDep):
    return await _page(request, db, "catalog")


@dashboard_router.get("/ai/capabilities")
async def ai_capabilities(request: Request, db: DbDep):
    return await _page(request, db, "capabilities")


@dashboard_router.get("/ai/mappings")
async def ai_mappings(request: Request, db: DbDep):
    return await _page(request, db, "mappings")


@dashboard_router.get("/ai/routing")
async def ai_routing(request: Request, db: DbDep):
    return await _page(request, db, "routing")


@dashboard_router.get("/ai/analytics")
async def ai_analytics(request: Request, db: DbDep):
    return await _page(request, db, "analytics")


@dashboard_router.get("/ai/health")
async def ai_health(request: Request, db: DbDep):
    return await _page(request, db, "health")


@dashboard_router.get("/ai/errors")
async def ai_errors(request: Request, db: DbDep):
    return await _page(request, db, "errors")


@dashboard_router.get("/ai/settings")
async def ai_settings(request: Request, db: DbDep):
    return await _page(request, db, "settings")


# ── Providers, credentials and discovery ───────────────────────────────────


@dashboard_router.post("/ai/providers/{provider_key}/config")
async def ai_save_provider_config(
    request: Request,
    provider_key: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    enabled: Annotated[str, Form()] = "",
    base_url: Annotated[str, Form()] = "",
    discovery_url: Annotated[str, Form()] = "",
    notes: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    try:
        await catalog.save_provider_config(
            db,
            provider_key,
            enabled=enabled in {"on", "true", "1"},
            base_url=base_url,
            discovery_url=discovery_url,
            notes=notes,
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, f"{provider_key} configuration saved.")
    return _redirect(request, "/ai/providers")


@dashboard_router.post("/ai/providers/{provider_key}/credentials")
async def ai_add_credential(
    request: Request,
    provider_key: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    label: Annotated[str, Form()] = "",
    api_key: Annotated[str, Form()] = "",
    priority: Annotated[str, Form()] = "100",
):
    _guard(request, csrf_token)
    try:
        await catalog.add_credential(db, provider_key, label, api_key, int(priority or 100))
    except (ValueError, TypeError) as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, f"Encrypted {provider_key} key stored. Validate it from Health Monitoring.")
    return _redirect(request, "/ai/credentials")


@dashboard_router.post("/ai/providers/{provider_key}/discover")
async def ai_discover(
    request: Request,
    provider_key: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    _guard(request, csrf_token)
    spec = await catalog.resolve_provider(db, provider_key)
    if spec is None:
        raise HTTPException(status_code=404, detail="Unknown provider.")
    base_url, discovery_url = await catalog.effective_urls(db, provider_key)
    total_added = total_updated = 0
    failures: list[str] = []
    for credential in await catalog.list_credentials(db, provider_key):
        if not credential.enabled:
            continue
        try:
            models = await discover_models(
                spec,
                decrypt_secret(credential.secret_encrypted),
                base_url=base_url,
                discovery_url=discovery_url,
            )
        except Exception as exc:
            failures.append(str(exc))
            continue
        added, updated = await catalog.upsert_discovered_models(db, provider_key, models)
        total_added += added
        total_updated += updated
    message = f"{spec.name}: {total_added} models added, {total_updated} refreshed."
    if failures:
        message += f" {failures[0]}"
    flash(request, message, "success" if not failures else "warning")
    return _redirect(request, "/ai/catalog")


# ── Custom providers ────────────────────────────────────────────────────────


@dashboard_router.post("/ai/providers/custom")
async def ai_create_custom_provider(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    provider_key: Annotated[str, Form()],
    name: Annotated[str, Form()] = "",
    adapter: Annotated[str, Form()] = "openai_compatible",
    base_url: Annotated[str, Form()] = "",
    models_path: Annotated[str, Form()] = "/models",
    auth_header: Annotated[str, Form()] = "Authorization",
    auth_scheme: Annotated[str, Form()] = "Bearer",
    operations: Annotated[str, Form()] = "",
    default_capabilities: Annotated[str, Form()] = "",
    streaming: Annotated[str, Form()] = "on",
    notes: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    try:
        record = await catalog.save_custom_provider(
            db,
            provider_key=provider_key,
            name=name,
            adapter=adapter,
            base_url=base_url,
            models_path=models_path,
            auth_header=auth_header,
            auth_scheme=auth_scheme,
            operations=_split_list(operations),
            default_capabilities=_split_list(default_capabilities),
            streaming=streaming in {"on", "true", "1"},
            notes=notes,
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, f"Custom provider '{record.provider_key}' added. Store a key, then scan its models.")
    return _redirect(request, "/ai/providers")


@dashboard_router.post("/ai/providers/custom/{provider_id}/update")
async def ai_update_custom_provider(
    request: Request,
    provider_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    provider_key: Annotated[str, Form()] = "",
    name: Annotated[str, Form()] = "",
    adapter: Annotated[str, Form()] = "openai_compatible",
    base_url: Annotated[str, Form()] = "",
    models_path: Annotated[str, Form()] = "/models",
    auth_header: Annotated[str, Form()] = "Authorization",
    auth_scheme: Annotated[str, Form()] = "Bearer",
    operations: Annotated[str, Form()] = "",
    default_capabilities: Annotated[str, Form()] = "",
    streaming: Annotated[str, Form()] = "",
    enabled: Annotated[str, Form()] = "",
    notes: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    try:
        record = await catalog.save_custom_provider(
            db,
            existing_id=provider_id,
            provider_key=provider_key,
            name=name,
            adapter=adapter,
            base_url=base_url,
            models_path=models_path,
            auth_header=auth_header,
            auth_scheme=auth_scheme,
            operations=_split_list(operations),
            default_capabilities=_split_list(default_capabilities),
            streaming=streaming in {"on", "true", "1"},
            enabled=enabled in {"on", "true", "1"},
            notes=notes,
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, f"Custom provider '{record.provider_key}' updated.")
    return _redirect(request, "/ai/providers")


@dashboard_router.post("/ai/providers/custom/{provider_id}/delete")
async def ai_delete_custom_provider(
    request: Request,
    provider_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    _guard(request, csrf_token)
    removed = await catalog.delete_custom_provider(db, provider_id)
    flash(request, "Custom provider removed." if removed else "Custom provider not found.", "success" if removed else "error")
    return _redirect(request, "/ai/providers")


@dashboard_router.post("/ai/providers/custom/{provider_id}/toggle")
async def ai_toggle_custom_provider(
    request: Request,
    provider_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    enabled: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    await catalog.set_custom_provider_enabled(db, provider_id, enabled in {"on", "true", "1"})
    return _redirect(request, "/ai/providers")


@dashboard_router.post("/ai/credentials/{credential_id}/toggle")
async def ai_toggle_credential(
    request: Request,
    credential_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    enabled: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    await catalog.set_credential_enabled(db, credential_id, enabled in {"on", "true", "1"})
    return _redirect(request, "/ai/credentials")


@dashboard_router.post("/ai/credentials/{credential_id}/delete")
async def ai_delete_credential(
    request: Request,
    credential_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    _guard(request, csrf_token)
    await catalog.delete_credential(db, credential_id)
    flash(request, "Credential removed.")
    return _redirect(request, "/ai/credentials")


@dashboard_router.post("/ai/credentials/{credential_id}/validate")
async def ai_validate_credential(
    request: Request,
    credential_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    _guard(request, csrf_token)
    credential = await catalog.get_credential(db, credential_id)
    if credential is None:
        raise HTTPException(status_code=404, detail="Credential not found.")
    ok, message = await check_credential(db, credential)
    flash(request, f"{credential.provider_key}: {message}", "success" if ok else "error")
    return _redirect(request, "/ai/health")


# ── Model catalog ───────────────────────────────────────────────────────────


@dashboard_router.post("/ai/models/manual")
async def ai_add_manual_model(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    provider_key: Annotated[str, Form()],
    model_id: Annotated[str, Form()],
    display_name: Annotated[str, Form()] = "",
    context_window: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    try:
        window = int(context_window) if context_window.strip() else None
        await catalog.add_manual_model(
            db, provider_key, model_id, display_name, [], context_window=window
        )
    except (ValueError, TypeError) as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, "Model added. Set its capabilities in Capability Categories.")
    return _redirect(request, "/ai/catalog")


@dashboard_router.post("/ai/models/{model_id}/toggle")
async def ai_toggle_model(
    request: Request,
    model_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    enabled: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    await catalog.set_model_enabled(db, model_id, enabled in {"on", "true", "1"})
    return _redirect(request, "/ai/catalog")


@dashboard_router.post("/ai/models/{model_id}/capabilities")
async def ai_save_capabilities(
    request: Request,
    model_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    capabilities: Annotated[list[str], Form()] = [],
):
    _guard(request, csrf_token)
    selected = set(capabilities)
    overrides = {key: key in selected for key in CAPABILITIES}
    if not await catalog.set_model_capabilities(db, model_id, overrides):
        raise HTTPException(status_code=404, detail="Model not found.")
    flash(request, "Capability overrides saved.")
    return _redirect(request, "/ai/capabilities")


@dashboard_router.post("/ai/models/{model_id}/variants")
async def ai_save_variants(
    request: Request,
    model_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    variant_id: Annotated[list[str], Form()] = [],
    variant_label: Annotated[list[str], Form()] = [],
    variant_params: Annotated[list[str], Form()] = [],
):
    """Replace a model's varieties from parallel repeatable form fields.

    Each row is ``id | label | optional JSON params``. Names are stored exactly
    as entered — nothing is validated against a fixed list.
    """

    _guard(request, csrf_token)
    variants: list[dict[str, Any]] = []
    for index, raw_id in enumerate(variant_id):
        vid = str(raw_id or "").strip()
        if not vid:
            continue
        label = str(variant_label[index] if index < len(variant_label) else "").strip()
        raw_params = str(variant_params[index] if index < len(variant_params) else "").strip()
        params: dict[str, Any] = {}
        if raw_params:
            import json as _json

            try:
                parsed = _json.loads(raw_params)
                params = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                flash(request, f"Variant '{vid}' params were not valid JSON; saved without params.", "warning")
        variants.append({"id": vid, "label": label or vid, "params": params})
    if not await catalog.set_model_variants(db, model_id, variants):
        raise HTTPException(status_code=404, detail="Model not found.")
    flash(request, f"Saved {len(variants)} variety name(s) for this model.")
    return _redirect(request, "/ai/catalog")


# ── MCP instances ───────────────────────────────────────────────────────────


@dashboard_router.post("/ai/instances")
async def ai_create_instance(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    name: Annotated[str, Form()],
    instance_type: Annotated[str, Form()],
    slug: Annotated[str, Form()] = "",
    description: Annotated[str, Form()] = "",
    provider_key: Annotated[str, Form()] = "",
    provider_keys: Annotated[list[str], Form()] = [],
    routing_policy: Annotated[str, Form()] = "priority",
):
    _guard(request, csrf_token)
    try:
        record = await catalog.create_instance(
            db,
            name=name,
            slug=slug,
            description=description,
            instance_type=instance_type,
            provider_key=provider_key or None,
            provider_keys=provider_keys,
            routing_policy=routing_policy if routing_policy in ROUTING_POLICIES else "priority",
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, f"MCP instance '{record.slug}' created at /AI/{record.slug}/MCP.")
    return _redirect(request, "/ai/instances")


@dashboard_router.post("/ai/instances/{instance_id}/update")
async def ai_update_instance(
    request: Request,
    instance_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    name: Annotated[str, Form()] = "",
    description: Annotated[str, Form()] = "",
    enabled: Annotated[str, Form()] = "",
    routing_policy: Annotated[str, Form()] = "priority",
    provider_keys: Annotated[list[str], Form()] = [],
    credential_rotation: Annotated[str, Form()] = "round_robin",
    max_attempts: Annotated[str, Form()] = "3",
    timeout_seconds: Annotated[str, Form()] = "45",
    cross_provider_failover: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    current = await catalog.get_instance(db, instance_id)
    if current is None:
        raise HTTPException(status_code=404, detail="MCP instance not found.")
    config = catalog.loads(current.config_json, {})
    config.update(
        {
            "credential_rotation": (
                credential_rotation if credential_rotation in CREDENTIAL_ROTATIONS else "round_robin"
            ),
            "max_attempts": max(1, min(int(max_attempts or 3), 10)),
            "timeout_seconds": max(1, min(int(timeout_seconds or 45), 300)),
            "allow_cross_provider_failover": cross_provider_failover in {"on", "true", "1"},
        }
    )
    try:
        await catalog.update_instance(
            db,
            instance_id,
            name=name,
            description=description,
            enabled=enabled in {"on", "true", "1"},
            routing_policy=routing_policy if routing_policy in ROUTING_POLICIES else "priority",
            provider_keys=provider_keys,
            config=config,
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, "MCP instance updated.")
    return _redirect(request, f"/ai/instances/detail/{instance_id}")


@dashboard_router.post("/ai/instances/{instance_id}/delete")
async def ai_delete_instance(
    request: Request,
    instance_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    _guard(request, csrf_token)
    await catalog.delete_instance(db, instance_id)
    flash(request, "MCP instance removed.")
    return _redirect(request, "/ai/instances")


@dashboard_router.post("/ai/instances/{instance_id}/duplicate")
async def ai_duplicate_instance(
    request: Request,
    instance_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    new_slug: Annotated[str, Form()] = "",
    new_name: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    try:
        record = await catalog.duplicate_instance(
            db, instance_id, new_slug=new_slug, new_name=new_name
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
        return _redirect(request, "/ai/instances")
    flash(
        request,
        f"Duplicated as '{record.slug}'. Swap in the new model — it is live and ready to test.",
    )
    return _redirect(request, f"/ai/instances/detail/{record.id}")


_TEST_OPERATIONS = ("chat", "complete", "embed", "tool_call")


@dashboard_router.post("/ai/instances/{instance_id}/test")
async def ai_test_instance(
    request: Request,
    instance_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    operation: Annotated[str, Form()] = "chat",
    prompt: Annotated[str, Form()] = "",
    model: Annotated[str, Form()] = "",
    variant: Annotated[str, Form()] = "",
):
    """Run one real request against an instance so the setup can be verified."""

    _guard(request, csrf_token)
    instance = await catalog.get_instance(db, instance_id)
    if instance is None:
        raise HTTPException(status_code=404, detail="MCP instance not found.")
    operation = operation if operation in _TEST_OPERATIONS else "chat"
    payload: dict[str, Any]
    if operation == "embed":
        payload = {"input": prompt}
    else:
        payload = {"prompt": prompt, "messages": []}
    try:
        routed = await execute(
            db,
            instance,
            operation,
            payload,
            requested_model=model,
            variant=variant,
        )
        result: dict[str, Any] = {
            "ok": True,
            "operation": operation,
            "provider": routed.provider_key,
            "model": routed.model_id,
            "alias": routed.alias,
            "credential_id": routed.credential_id,
            "text": (routed.response.text or "")[:4000],
            "attempts": len(routed.attempts),
            "usage": routed.response.usage,
        }
    except RoutingError as exc:
        result = {"ok": False, "operation": operation, "error": exc.message, "code": exc.code}
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("AI instance test failed")
        result = {"ok": False, "operation": operation, "error": str(exc), "code": "unexpected"}
    request.session["_ai_test_result"] = result
    return _redirect(request, f"/ai/instances/detail/{instance_id}")


@dashboard_router.post("/ai/instances/{instance_id}/models")
async def ai_assign_model(
    request: Request,
    instance_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    model_id: Annotated[str, Form()],
    priority: Annotated[str, Form()] = "100",
    alias: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    try:
        await catalog.assign_model(
            db, instance_id, model_id, priority=int(priority or 100), alias=alias
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, "Model assigned to this MCP instance.")
    return _redirect(request, f"/ai/instances/detail/{instance_id}")


@dashboard_router.post("/ai/instances/{instance_id}/models/{assignment_id}/toggle")
async def ai_toggle_assignment(
    request: Request,
    instance_id: str,
    assignment_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    enabled: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    await catalog.set_instance_model_enabled(
        db, assignment_id, enabled in {"on", "true", "1"}
    )
    return _redirect(request, f"/ai/instances/detail/{instance_id}")


@dashboard_router.post("/ai/instances/{instance_id}/models/{assignment_id}/delete")
async def ai_remove_assignment(
    request: Request,
    instance_id: str,
    assignment_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    _guard(request, csrf_token)
    await catalog.remove_instance_model(db, assignment_id)
    return _redirect(request, f"/ai/instances/detail/{instance_id}")


# ── Universal mappings ──────────────────────────────────────────────────────


@dashboard_router.post("/ai/aliases")
async def ai_create_alias(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    alias: Annotated[str, Form()],
    description: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    try:
        await catalog.create_alias(db, alias, description)
    except ValueError as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, f"Universal model '{alias}' created.")
    return _redirect(request, "/ai/mappings")


@dashboard_router.post("/ai/aliases/{alias_id}/delete")
async def ai_delete_alias(
    request: Request,
    alias_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    _guard(request, csrf_token)
    await catalog.delete_alias(db, alias_id)
    flash(request, "Universal model mapping removed.")
    return _redirect(request, "/ai/mappings")


@dashboard_router.post("/ai/aliases/{alias_id}/models")
async def ai_add_implementation(
    request: Request,
    alias_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    model_id: Annotated[str, Form()],
    priority: Annotated[str, Form()] = "100",
    note: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    try:
        await catalog.add_implementation(
            db, alias_id, model_id, priority=int(priority or 100), note=note
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, "Implementation linked to the logical model.")
    return _redirect(request, "/ai/mappings")


@dashboard_router.post("/ai/aliases/{alias_id}/implementations/{implementation_id}/toggle")
async def ai_toggle_implementation(
    request: Request,
    alias_id: str,
    implementation_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    enabled: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    await catalog.set_implementation_enabled(
        db, implementation_id, enabled in {"on", "true", "1"}
    )
    return _redirect(request, "/ai/mappings")


@dashboard_router.post("/ai/aliases/{alias_id}/implementations/{implementation_id}/delete")
async def ai_delete_implementation(
    request: Request,
    alias_id: str,
    implementation_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    _guard(request, csrf_token)
    await catalog.delete_implementation(db, implementation_id)
    return _redirect(request, "/ai/mappings")


@dashboard_router.post("/ai/aliases/suggest")
async def ai_suggest_aliases(request: Request, db: DbDep, csrf_token: Annotated[str, Form()]):
    _guard(request, csrf_token)
    suggestions = suggest_alias_groups([catalog.public_model(row) for row in await catalog.list_models(db)])
    created = 0
    for item in suggestions:
        try:
            alias = await catalog.create_alias(db, item["alias"], item["reason"])
        except ValueError:
            continue
        for member in item["models"]:
            model = next(
                (
                    row
                    for row in await catalog.list_models(db, member["provider_key"])
                    if row.provider_model_id == member["model_id"]
                ),
                None,
            )
            if model is not None:
                await catalog.add_implementation(db, alias.id, model.id)
        created += 1
    flash(request, f"Created {created} suggested universal mappings from metadata.")
    return _redirect(request, "/ai/mappings")


@dashboard_router.post("/ai/health/check")
async def ai_check_health(request: Request, db: DbDep, csrf_token: Annotated[str, Form()]):
    _guard(request, csrf_token)
    checked = ok = 0
    for credential in await catalog.list_credentials(db):
        if not credential.enabled:
            continue
        checked += 1
        valid, _ = await check_credential(db, credential)
        ok += int(valid)
    for instance in await catalog.list_instances(db):
        instance.health_status = "healthy" if ok else "degraded"
        from app.models import utcnow

        instance.last_checked_at = utcnow()
    await db.commit()
    flash(request, f"Health check complete: {ok}/{checked} keys validated.")
    return _redirect(request, "/ai/health")


# ── Machine-facing API ──────────────────────────────────────────────────────


class AIExecuteRequest(BaseModel):
    operation: str
    model: str = ""
    variant: str = ""
    arguments: dict[str, Any] = {}


@api_router.get("/instances")
async def api_ai_instances(db: DbDep) -> dict[str, Any]:
    return {"instances": [catalog.public_instance(row) for row in await catalog.list_instances(db)]}


@api_router.get("/models")
async def api_ai_models(db: DbDep, provider: str = "", capability: str = "") -> dict[str, Any]:
    models = [catalog.public_model(row) for row in await catalog.list_models(db, provider or None)]
    if capability:
        models = [row for row in models if capability in row["capabilities"]]
    return {"models": models}


@api_router.get("/capabilities")
async def api_ai_capabilities() -> dict[str, Any]:
    return {
        "sections": CAPABILITY_SECTIONS,
        "operations": OPERATION_CAPABILITIES,
    }


@api_router.get("/providers")
async def api_ai_providers(db: DbDep) -> dict[str, Any]:
    providers = [
        {
            "key": spec.key,
            "name": spec.name,
            "adapter": spec.adapter,
            "operations": list(spec.operations),
            "custom": False,
        }
        for spec in PROVIDERS.values()
    ]
    providers += [
        {
            "key": row.provider_key,
            "name": row.name,
            "adapter": row.adapter,
            "operations": catalog.loads(row.operations_json, []),
            "custom": True,
        }
        for row in await catalog.list_custom_providers(db)
    ]
    return {"providers": providers}


@api_router.post("/instances/{slug}/execute")
async def api_ai_execute(slug: str, body: AIExecuteRequest, db: DbDep) -> dict[str, Any]:
    instance: MCPInstance | None = await catalog.get_instance_by_slug(db, slug)
    if instance is None:
        raise HTTPException(status_code=404, detail="AI MCP instance not found.")
    try:
        routed = await execute(
            db,
            instance,
            body.operation,
            body.arguments,
            requested_model=body.model,
            variant=body.variant,
        )
    except RoutingError as exc:
        raise HTTPException(status_code=422, detail={"code": exc.code, "message": exc.message})
    return {
        "ok": True,
        "provider": routed.provider_key,
        "model": routed.model_id,
        "alias": routed.alias,
        "variant": body.variant,
        "operation": body.operation,
        "text": routed.response.text,
        "content": routed.response.content,
        "tool_calls": routed.response.tool_calls,
        "usage": routed.response.usage,
        "method": routed.response.method,
        "attempts": routed.attempts,
    }
