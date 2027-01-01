"""Website management UI and admin API for the AI infrastructure.

Human routes require the existing site session and protect every mutation with
the shared CSRF token. Machine routes reuse the project-scoped
``/api/v1/*`` conventions and the ``admin`` API scope.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import catalog, conversation, limits, profile_tokens, scanner
from app.ai.capabilities import (
    CAPABILITIES,
    CAPABILITY_CATEGORIES,
    CAPABILITY_SECTIONS,
    OPERATION_CAPABILITIES,
    USE_CASES,
    capability_sections,
)
from app.ai.discovery import discover_models, suggest_alias_groups
from app.ai.models import (
    AIConversation,
    AIConversationTurn,
    AICredentialModelQuota,
    AIModelProfile,
    AIGeneration,
    AIRoutingEvent,
    MCPInstance,
)
from app.ai.provider_defaults import infer_provider_config
from app.ai.registry import PROVIDERS
from app.ai.routing import (
    CREDENTIAL_ROTATIONS,
    ROUTING_POLICIES,
    RoutingError,
    check_credential,
    execute,
)
from app.database import get_db
from app.project_context import get_project_id
from app.routers.ai_gateway import clear_model_cache
from app.security import decrypt_secret, require_api_scope, require_site_auth, validate_csrf
from app.templating import flash, get_api_base_url, get_base_url, render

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
    instance_profiles = (
        await catalog.list_instance_profiles(db, instance_id) if instance_id else []
    )
    providers = await catalog.list_provider_configs(db)
    custom_provider_rows = await catalog.list_custom_providers(db)
    custom_providers = [catalog.public_custom_provider(row) for row in custom_provider_rows]
    models = catalog.public_models(await catalog.list_models(db))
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
    profiles = await catalog.list_profiles(db)

    # Per-(account, model) quota monitoring rows, joined with model + account
    # names for the provider overview. Status reflects the configured quota,
    # independent of the provider's own rate-limit state.
    quota_rows = await limits.list_quotas(db, include_advisory=True)
    _model_by_id = {m["id"]: m for m in models}
    _cred_by_id = {c["id"]: c for c in credentials}
    quota_monitoring: list[dict[str, Any]] = []
    for q in quota_rows:
        _model = _model_by_id.get(q["model_id"], {})
        _cred = _cred_by_id.get(q["credential_id"], {})
        if q["advisory"]:
            status = "rotation_hint"
        elif not q["enabled"]:
            status = "disabled"
        elif q["rpm_remaining"] is not None and q["rpm_remaining"] <= 0:
            status = "rpm_exhausted"
        elif q["rpd_remaining"] is not None and q["rpd_remaining"] <= 0:
            status = "rpd_exhausted"
        else:
            status = "available"
        quota_monitoring.append(
            {
                "credential_id": q["credential_id"],
                "credential_label": _cred.get("label", q["credential_id"]),
                "provider_key": q["provider_key"],
                "model_id": q["model_id"],
                "model_name": _model.get("name", q["model_id"]),
                "rpm_usage": q["rpm_usage"],
                "rpm_limit": q["rpm_limit"],
                "rpd_usage": q["rpd_usage"],
                "rpd_limit": q["rpd_limit"],
                "advisory": q["advisory"],
                "status": status,
            }
        )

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

    profile_quota = None
    profile_quotas: dict[str, dict[str, Any]] = {}
    profile_token_rows: list[dict[str, Any]] = []
    if section == "profile-detail":
        profile_id = str(extra.get("profile_id") or "")
        selected_profile = next((item for item in profiles if item["id"] == profile_id), None)
        profile_token_rows = profile_tokens.token_rows(
            await profile_tokens.list_profile_tokens(db, profile_id)
        )
        if selected_profile and selected_profile.get("model_id"):
            # Quotas are always stored per (API key, model). For the profile
            # detail page expose every provider key's row for this model so
            # each key can be configured and monitored independently.
            for q in quota_rows:
                if not q["advisory"] and q["model_id"] == selected_profile["model_id"]:
                    profile_quotas[q["credential_id"]] = q
            if selected_profile.get("credential_id"):
                profile_quota = profile_quotas.get(selected_profile["credential_id"])

    return render(
        request,
        "ai.html",
        current_page="ai",
        mcp_base=get_base_url(request),
        api_base=get_api_base_url(request),
        section=section,
        active_tab=_SECTION_TAB.get(section, section),
        sections=SECTIONS,
        instances=[catalog.public_instance(item) for item in instances],
        instance=catalog.public_instance(selected_instance) if selected_instance else None,
        assignments=assignments,
        instance_profiles=instance_profiles,
        providers=provider_models,
        custom_providers=custom_providers,
        credentials=credentials,
        key_health=key_health,
        key_pool=key_pool,
        models=models,
        aliases=aliases,
        profiles=profiles,
        quota_monitoring=quota_monitoring,
        profile_quota=profile_quota,
        profile_quotas=profile_quotas,
        profile_tokens=profile_token_rows,
        new_profile_token=request.session.pop("_ai_profile_token_created", None),
        capability_sections=capability_sections([]),
        capability_labels=CAPABILITIES,
        capability_categories=CAPABILITY_CATEGORIES,
        use_cases=USE_CASES,
        discovery_runs=await catalog.list_discovery_runs(db, limit=8),
        routing_policies=ROUTING_POLICIES,
        credential_rotations=CREDENTIAL_ROTATIONS,
        provider_options=provider_options,
        adapters=catalog.ADAPTERS,
        usage=await catalog.recent_usage(db, 80),
        errors=await catalog.recent_errors(db, 80),
        summary=await catalog.usage_summary(db),
        **extra,
    )


# The seven primary navigation areas. Advanced configuration lives inside the
# relevant detail pages or expandable panels rather than as top-level tabs.
SECTIONS: list[dict[str, str]] = [
    {"key": "overview", "label": "Overview", "path": "/ai", "hint": "Operational dashboard"},
    {"key": "providers", "label": "Providers & Accounts", "path": "/ai/providers", "hint": "Providers, accounts and scanning"},
    {"key": "catalog", "label": "Model Catalog", "path": "/ai/catalog", "hint": "Discovered models"},
    {"key": "profiles", "label": "Profiles", "path": "/ai/profiles", "hint": "Reusable model configurations"},
    {"key": "gateway", "label": "Gateway & Routing", "path": "/ai/gateway", "hint": "Your platform API and routing"},
    {"key": "analytics", "label": "Analytics", "path": "/ai/analytics", "hint": "Usage, health and errors"},
    {"key": "integrations", "label": "Integrations (MCP)", "path": "/ai/integrations", "hint": "MCP endpoints and aliases"},
    {"key": "settings", "label": "Settings", "path": "/ai/settings", "hint": "Defaults and security"},
]

# Maps section keys used by detail views and legacy links onto the primary tab
# that should highlight, so deep links keep their navigation context.
_SECTION_TAB = {
    "provider-detail": "providers",
    "profile-detail": "profiles",
    "endpoint-detail": "integrations",
    "instances": "integrations",
    "provider-instances": "integrations",
    "universal-instances": "integrations",
    "endpoints": "integrations",
    "universal": "integrations",
    "credentials": "providers",
    "capabilities": "catalog",
    "mappings": "integrations",
    "routing": "gateway",
    "health": "analytics",
    "errors": "analytics",
}


# ── Pages ───────────────────────────────────────────────────────────────────


@dashboard_router.get("/ai")
async def ai_overview(request: Request, db: DbDep):
    return await _page(request, db, "overview")


@dashboard_router.get("/ai/providers")
async def ai_providers(request: Request, db: DbDep):
    return await _page(request, db, "providers")


@dashboard_router.get("/ai/providers/{provider_key}")
async def ai_provider_detail(request: Request, provider_key: str, db: DbDep):
    if await catalog.resolve_provider(db, provider_key) is None:
        raise HTTPException(status_code=404, detail="Provider not found.")
    return await _page(
        request, db, "provider-detail", provider_key=catalog.normalized_provider_key(provider_key)
    )


@dashboard_router.get("/ai/catalog")
async def ai_catalog_page(request: Request, db: DbDep):
    return await _page(request, db, "catalog")


@dashboard_router.get("/ai/profiles")
async def ai_profiles(request: Request, db: DbDep):
    return await _page(request, db, "profiles")


@dashboard_router.get("/ai/profiles/detail/{profile_id}")
async def ai_profile_detail(request: Request, profile_id: str, db: DbDep):
    if await catalog.get_profile(db, profile_id) is None:
        raise HTTPException(status_code=404, detail="Model profile not found.")
    return await _page(request, db, "profile-detail", profile_id=profile_id)


@dashboard_router.get("/ai/integrations")
async def ai_integrations(request: Request, db: DbDep):
    return await _page(request, db, "integrations")


@dashboard_router.get("/ai/gateway")
async def ai_gateway(request: Request, db: DbDep):
    return await _page(request, db, "gateway")


@dashboard_router.get("/ai/diagnostics")
async def ai_diagnostics(request: Request):
    return render(request, "ai_diagnostics.html", current_page="ai")


@dashboard_router.get("/ai/analytics")
async def ai_analytics(request: Request, db: DbDep):
    return await _page(request, db, "analytics")


@dashboard_router.get("/ai/endpoints")
async def ai_endpoints(request: Request):
    # MCP management merged into the Integrations section.
    return RedirectResponse("/ai/integrations", status_code=303)


@dashboard_router.get("/ai/endpoints/detail/{instance_id}")
async def ai_endpoint_detail(request: Request, instance_id: str, db: DbDep):
    if await catalog.get_instance(db, instance_id) is None:
        raise HTTPException(status_code=404, detail="MCP endpoint not found.")
    test_result = request.session.pop("_ai_test_result", None)
    return await _page(
        request, db, "endpoint-detail", instance_id=instance_id, test_result=test_result
    )


@dashboard_router.get("/ai/universal")
async def ai_universal(request: Request):
    # Universal MCPs live in the same Integrations section now.
    return RedirectResponse("/ai/integrations", status_code=303)


@dashboard_router.get("/ai/settings")
async def ai_settings(request: Request, db: DbDep):
    return await _page(request, db, "settings")


# ── Legacy URLs keep working so old links and bookmarks do not break ────────


@dashboard_router.get("/ai/instances")
async def ai_legacy_instances(request: Request):
    return RedirectResponse("/ai/integrations", status_code=303)


@dashboard_router.get("/ai/instances/provider")
async def ai_legacy_provider_instances(request: Request):
    return RedirectResponse("/ai/integrations", status_code=303)


@dashboard_router.get("/ai/instances/universal")
async def ai_legacy_universal_instances(request: Request):
    return RedirectResponse("/ai/integrations", status_code=303)


@dashboard_router.get("/ai/instances/detail/{instance_id}")
async def ai_legacy_instance_detail(request: Request, instance_id: str):
    return RedirectResponse(f"/ai/endpoints/detail/{instance_id}", status_code=303)


@dashboard_router.get("/ai/credentials")
async def ai_legacy_credentials(request: Request):
    return RedirectResponse("/ai/providers", status_code=303)


@dashboard_router.get("/ai/capabilities")
async def ai_legacy_capabilities(request: Request):
    return RedirectResponse("/ai/catalog", status_code=303)


@dashboard_router.get("/ai/mappings")
async def ai_legacy_mappings(request: Request):
    return RedirectResponse("/ai/integrations", status_code=303)


@dashboard_router.get("/ai/routing")
async def ai_legacy_routing(request: Request):
    return RedirectResponse("/ai/gateway", status_code=303)


@dashboard_router.get("/ai/health")
async def ai_legacy_health(request: Request):
    return RedirectResponse("/ai/analytics", status_code=303)


@dashboard_router.get("/ai/errors")
async def ai_legacy_errors(request: Request):
    return RedirectResponse("/ai/analytics", status_code=303)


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
    fallback_providers: Annotated[str, Form()] = "",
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
            fallback_providers=fallback_providers,
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, f"{provider_key} configuration saved.")
    return _redirect(request, "/ai/providers")


@dashboard_router.post("/ai/providers/{provider_key}/model-limits")
async def ai_save_provider_model_limits(
    request: Request,
    provider_key: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    """Save provider-advertised model-level RPM/RPD rotation hints in bulk.

    Limits declared by a provider's model catalog, or entered from its
    dashboard, apply per account/key to that model. Recording them once here
    lets credential rotation prefer accounts with remaining budget for built-in
    and custom providers; they never cause AgentMesh to reject a request.
    """

    _guard(request, csrf_token)
    if await catalog.resolve_provider(db, provider_key) is None:
        raise HTTPException(status_code=404, detail="Provider not found.")
    form = await request.form()
    updates: dict[str, tuple[int | None, int | None]] = {}
    for name, value in form.multi_items():
        if name.startswith("rpm_") or name.startswith("rpd_"):
            model_id = name[4:]
            if not model_id:
                continue
            rpm, rpd = updates.get(model_id, (None, None))
            parsed = _parse_limit(value if isinstance(value, str) else str(value))
            updates[model_id] = (
                parsed if name.startswith("rpm_") else rpm,
                parsed if name.startswith("rpd_") else rpd,
            )
    changed = await catalog.set_model_rate_limits(db, provider_key, updates)
    flash(request, f"Saved model-level rate-limit hints ({changed} changed).")
    return _redirect(request, f"/ai/providers/{catalog.normalized_provider_key(provider_key)}")


@dashboard_router.post("/ai/providers/{provider_key}/credentials")
async def ai_add_credential(
    request: Request,
    provider_key: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    label: Annotated[str, Form()] = "",
    api_key: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    try:
        await catalog.add_credential(db, provider_key, label, api_key)
    except (ValueError, TypeError) as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, f"Encrypted {provider_key} key stored. Validate it from Health Monitoring.")
    # Profile pages add keys from their own context; only bounce back inside /ai.
    if next.startswith("/ai/"):
        return _redirect(request, next)
    return _redirect(request, "/ai/credentials")


@dashboard_router.post("/ai/providers/{provider_key}/discover")
async def ai_discover(
    request: Request,
    provider_key: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    mode: Annotated[str, Form()] = "full",
):
    """Run the five-stage discovery pipeline for one provider.

    ``mode`` selects a full rescan, an incremental sync (only entries whose
    raw payload changed) or a single-model refresh. Every run is recorded.
    """
    _guard(request, csrf_token)
    spec = await catalog.resolve_provider(db, provider_key)
    if spec is None:
        raise HTTPException(status_code=404, detail="Unknown provider.")
    if mode not in scanner.SCAN_MODES or mode == "scheduled":
        mode = "full"
    try:
        report = await scanner.scan_provider(db, provider_key, mode=mode)
    except ValueError as exc:
        flash(request, str(exc), "error")
        return _redirect(request, f"/ai/providers/{provider_key}")
    if report["status"] == "failed":
        detail = report["errors"][0] if report["errors"] else "unknown error"
        flash(request, f"Scan failed: {detail}", "error")
    else:
        flash(
            request,
            f"{spec.name}: {report['models_found']} found, {report['models_added']} added, "
            f"{report['models_updated']} refreshed, {report['models_unchanged']} unchanged.",
            "success" if report["status"] == "success" else "warning",
        )
    return _redirect(request, "/ai/catalog")


# ── Custom providers ────────────────────────────────────────────────────────


@dashboard_router.get("/ai/providers/infer-config")
async def ai_infer_provider_config(request: Request, base_url: Annotated[str, Query()] = "", name: Annotated[str, Query()] = ""):
    """JSON helper for the custom-provider form: infer adapter/auth/path/etc.

    The form calls this as the base URL is typed so the technical fields can be
    auto-filled and hidden instead of asked for.
    """
    return infer_provider_config(base_url, name)


@dashboard_router.post("/ai/providers/custom")
async def ai_create_custom_provider(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    provider_key: Annotated[str, Form()] = "",
    name: Annotated[str, Form()] = "",
    adapter: Annotated[str, Form()] = "",
    base_url: Annotated[str, Form()] = "",
    models_path: Annotated[str, Form()] = "",
    auth_header: Annotated[str, Form()] = "",
    auth_scheme: Annotated[str, Form()] = "",
    notes: Annotated[str, Form()] = "",
    key_label: Annotated[str, Form()] = "",
    api_key: Annotated[str, Form()] = "",
    scan: Annotated[str, Form()] = "",
):
    """Create a custom provider, optionally storing a first key and scanning.

    The provider id is optional — it is derived from the display name when the
    form leaves it blank. Technical fields the form did not fill are taken from
    the inferred configuration for the base URL, so nothing is hardcoded and
    nothing needs to be guessed by the administrator.
    """
    _guard(request, csrf_token)
    resolved_key = (provider_key or "").strip() or catalog.normalize_provider_key(name)
    inferred = infer_provider_config(base_url, name)
    resolved_adapter = (adapter or "").strip() or inferred["adapter"]
    resolved_path = (models_path or "").strip() or inferred["models_path"]
    resolved_auth_header = (auth_header or "").strip() or inferred["auth_header"]
    try:
        record = await catalog.save_custom_provider(
            db,
            provider_key=resolved_key,
            name=name,
            adapter=resolved_adapter,
            base_url=base_url,
            models_path=resolved_path,
            auth_header=resolved_auth_header,
            auth_scheme=auth_scheme,
            operations=list(inferred["operations"]),
            default_capabilities=[],
            streaming=True,
            notes=notes,
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
        return _redirect(request, "/ai/providers")

    # Store the first key when supplied, then scan if asked ("Add and scan").
    if api_key.strip():
        try:
            await catalog.add_credential(db, record.provider_key, key_label, api_key)
        except (ValueError, TypeError) as exc:
            flash(request, f"Provider added but the key was rejected: {exc}", "error")
            return _redirect(request, "/ai/providers")
        if scan:
            try:
                report = await scanner.scan_provider(db, record.provider_key, mode="full")
            except ValueError as exc:
                flash(request, f"Provider added, but the scan could not run: {exc}", "warning")
                return _redirect(request, "/ai/providers")
            if report["status"] == "failed":
                detail = report["errors"][0] if report["errors"] else "unknown error"
                flash(request, f"Provider added, but the scan failed: {detail}", "warning")
            else:
                flash(
                    request,
                    f"Provider '{record.provider_key}' added and scanned: "
                    f"{report['models_found']} models found, {report['models_added']} added.",
                )
            return _redirect(request, "/ai/catalog")
        flash(request, f"Custom provider '{record.provider_key}' added with a key. Scan it when ready.")
        return _redirect(request, "/ai/providers")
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
    enabled: Annotated[str, Form()] = "",
    notes: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    try:
        existing = await db.get(catalog.AICustomProvider, provider_id)
        if existing is None or existing.project_id != get_project_id(db):
            raise ValueError("Custom provider not found.")
        inferred = infer_provider_config(base_url, name)
        operations = catalog.loads(existing.operations_json, [])
        if not operations:
            operations = list(inferred["operations"])
        default_capabilities = catalog.loads(existing.default_capabilities_json, [])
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
            operations=operations,
            default_capabilities=default_capabilities,
            streaming=bool(existing.streaming),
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


@dashboard_router.post("/ai/credentials/bulk-delete")
async def ai_bulk_delete_credentials(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    next: Annotated[str, Form()] = "",
):
    """Delete several credentials at once (select-all from /ai/providers).

    Cascades to the credential's per-model quotas and unlinks any model
    profiles that referenced the deleted credentials (they keep their config
    and fall back to instance/default routing instead of dangling).
    """
    _guard(request, csrf_token)
    form = await request.form()
    credential_ids = [cid for cid in form.getlist("credential_ids") if cid]
    removed = 0
    for credential_id in credential_ids:
        # Drop the (account, model) quotas tied to the credential.
        await db.execute(
            delete(AICredentialModelQuota).where(
                AICredentialModelQuota.credential_id == credential_id,
                AICredentialModelQuota.project_id == get_project_id(db),
            )
        )
        # Unlink profiles that used the credential; they stay intact without
        # a pinned account rather than dangling.
        await db.execute(
            update(AIModelProfile).where(
                AIModelProfile.credential_id == credential_id,
                AIModelProfile.project_id == get_project_id(db),
            ).values(credential_id=None)
        )
        if await catalog.delete_credential(db, credential_id):
            removed += 1
    flash(request, f"{removed} credential(s) removed." if removed else "No credentials selected.")
    if next.startswith("/ai/"):
        return _redirect(request, next)
    return _redirect(request, "/ai/providers")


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


# ── Account (credential) detail + per-model quotas ──────────────────────────


def _parse_limit(value: str) -> int | None:
    """A blank, zero or invalid limit means unlimited (None)."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        parsed = int(text)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


@dashboard_router.get("/ai/credentials/{credential_id}")
async def ai_credential_detail(request: Request, credential_id: str, db: DbDep):
    """One account's page: every model it can serve, with its RPM/RPD quota.

    This is the central quota-management area. Limits belong to the
    (account, model) pair; the provider's own rate limits are tracked separately
    and never overwrite what is configured here.
    """

    credential = await catalog.get_credential(db, credential_id)
    if credential is None:
        raise HTTPException(status_code=404, detail="Credential not found.")
    provider = await catalog.resolve_provider(db, credential.provider_key)
    models = catalog.public_models(await catalog.list_models(db, credential.provider_key))
    quotas = {
        row["model_id"]: row
        for row in await limits.list_quotas(db, credential_id=credential_id, include_advisory=True)
    }
    return render(
        request,
        "ai_credential_detail.html",
        current_page="ai",
        mcp_base=get_base_url(request),
        section="credential-detail",
        active_tab="providers",
        sections=SECTIONS,
        credential=catalog.public_credential(credential),
        provider_name=provider.name if provider else credential.provider_key,
        models=models,
        quotas=quotas,
    )


@dashboard_router.post("/ai/credentials/{credential_id}/quotas")
async def ai_set_credential_quota(
    request: Request,
    credential_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    model_id: Annotated[str, Form()],
    rpm_limit: Annotated[str, Form()] = "",
    rpd_limit: Annotated[str, Form()] = "",
    tpm_limit: Annotated[str, Form()] = "",
    concurrency_limit: Annotated[str, Form()] = "",
    quota_mode: Annotated[str, Form()] = "manual",
    quota_scope: Annotated[str, Form()] = "key",
    enabled: Annotated[str, Form()] = "on",
    next: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    credential = await catalog.get_credential(db, credential_id)
    if credential is None:
        raise HTTPException(status_code=404, detail="Credential not found.")
    model = await catalog.get_model(db, model_id)
    if model is None or model.provider_key != credential.provider_key:
        flash(request, "That model does not belong to this account's provider.", "error")
        return _redirect(request, f"/ai/credentials/{credential_id}")
    await limits.set_quota(
        db,
        provider_key=credential.provider_key,
        credential_id=credential_id,
        model_id=model_id,
        rpm_limit=_parse_limit(rpm_limit),
        rpd_limit=_parse_limit(rpd_limit),
        tpm_limit=_parse_limit(tpm_limit),
        concurrency_limit=_parse_limit(concurrency_limit),
        quota_mode=quota_mode if quota_mode in limits.QUOTA_MODES else "manual",
        quota_scope=quota_scope if quota_scope in limits.QUOTA_SCOPES else "key",
        enabled=enabled in {"on", "true", "1"},
    )
    flash(request, f"Quota saved for {model.display_name or model.provider_model_id}.")
    if next.startswith("/ai/"):
        return _redirect(request, next)
    return _redirect(request, f"/ai/credentials/{credential_id}")


@dashboard_router.post("/ai/quotas/{quota_id}/delete")
async def ai_delete_quota(
    request: Request,
    quota_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    credential_id: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    removed = await limits.delete_quota(db, quota_id)
    flash(
        request,
        "Quota removed — this model is now unlimited on this account."
        if removed
        else "Quota not found.",
        "success" if removed else "error",
    )
    target = f"/ai/credentials/{credential_id}" if credential_id else "/ai/credentials"
    return _redirect(request, target)


# ── Model catalog ───────────────────────────────────────────────────────────


@dashboard_router.post("/ai/models/manual")
async def ai_add_manual_model(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    provider_key: Annotated[str, Form()],
    model_id: Annotated[str, Form()],
    display_name: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    try:
        await catalog.add_manual_model(db, provider_key, model_id, display_name, [])
    except (ValueError, TypeError) as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, "Model added to the catalog.")
    clear_model_cache()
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
    clear_model_cache()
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
    clear_model_cache()
    flash(request, "Capability overrides saved. They win over every future rescan.")
    return _redirect(request, f"/ai/models/{model_id}")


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
    clear_model_cache()
    flash(request, f"Saved {len(variants)} variety name(s) for this model.")
    return _redirect(request, "/ai/catalog")


@dashboard_router.get("/ai/models/{model_id}")
async def ai_model_detail(request: Request, model_id: str, db: DbDep):
    """Per-model page: overview, capabilities, variants, parameters,
    endpoints, pricing, technical metadata and discovery evidence."""

    record = await catalog.get_model(db, model_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Model not found.")
    models = catalog.public_models(await catalog.list_models(db))
    model = next((item for item in models if item["id"] == model_id), None)
    siblings = [
        item
        for item in models
        if item["provider_key"] == record.provider_key
        and item.get("family")
        and item["family"] == (record.family or record.provider_model_id)
    ]
    runs = await catalog.list_discovery_runs(db, record.provider_key, limit=10)
    return render(
        request,
        "ai_model_detail.html",
        current_page="ai",
        mcp_base=get_base_url(request),
        api_base=get_api_base_url(request),
        section="model-detail",
        active_tab="catalog",
        sections=SECTIONS,
        model=model,
        # Raw provider payload is only loaded for the single-model page.
        raw_metadata=catalog.loads(record.metadata_json, {}),
        model_family=siblings,
        discovery_runs=runs,
        capability_categories=CAPABILITY_CATEGORIES,
        capability_labels=CAPABILITIES,
        use_cases=USE_CASES,
        provider_options=[
            {"key": spec.key, "name": spec.name} for spec in PROVIDERS.values()
        ]
        + [
            {"key": row.provider_key, "name": row.name}
            for row in await catalog.list_custom_providers(db)
        ],
    )


@dashboard_router.post("/ai/models/{model_id}/refresh")
async def ai_refresh_model(
    request: Request,
    model_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    """Single-model refresh: re-fetch just this entry from its provider."""

    _guard(request, csrf_token)
    record = await catalog.get_model(db, model_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Model not found.")
    try:
        report = await scanner.scan_provider(
            db, record.provider_key, mode="refresh", only_model=record.provider_model_id
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
        return _redirect(request, f"/ai/models/{model_id}")
    if report["status"] == "failed":
        flash(request, f"Refresh failed: {report['errors'][0] if report['errors'] else 'unknown error'}", "error")
    elif report["models_updated"] or report["models_added"]:
        flash(request, f"Refreshed {record.provider_model_id} from {record.provider_key}.")
    else:
        flash(request, f"{record.provider_model_id} is already up to date.")
    clear_model_cache()
    return _redirect(request, f"/ai/models/{model_id}")


@dashboard_router.post("/ai/capabilities")
async def ai_register_capability(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    capability_key: Annotated[str, Form()],
    category: Annotated[str, Form()] = "advanced",
    label: Annotated[str, Form()] = "",
    description: Annotated[str, Form()] = "",
):
    """Register a new capability at runtime — no schema change required."""

    _guard(request, csrf_token)
    record = await catalog.register_capability_definition(
        db,
        capability_key=capability_key,
        category=category,
        label=label,
        description=description,
    )
    if record is None:
        flash(
            request,
            "Capability key must look like 'category.name' and not already exist.",
            "error",
        )
    else:
        flash(request, f"Capability '{record.capability_key}' registered. It is now available everywhere.")
    return _redirect(request, "/ai/catalog")


# ── Model profiles ──────────────────────────────────────────────────────────


@dashboard_router.get("/ai/profiles/suggest-slug")
async def ai_suggest_profile_slug(request: Request, db: DbDep, name: Annotated[str, Query()] = ""):
    """Live preview of the slug a profile name would produce (clash-aware).

    Returns the id that will actually be used, so the form can show the user
    e.g. "primary-assistant-2" when "primary-assistant" is already taken — instead of the
    surprise of a random hash after the fact.
    """
    return {"slug": await catalog.suggest_profile_slug(db, name)}


@dashboard_router.post("/ai/profiles")
async def ai_create_profile(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    provider_key: Annotated[str, Form()],
    name: Annotated[str, Form()],
    model_id: Annotated[str, Form()],
    credential_id: Annotated[str, Form()] = "",
    credential_rotation: Annotated[str, Form()] = "round_robin",
    base_url_override: Annotated[str, Form()] = "",
    priority: Annotated[str, Form()] = "100",
    slug: Annotated[str, Form()] = "",
    rpm_limit: Annotated[str, Form()] = "",
    rpd_limit: Annotated[str, Form()] = "",
    tpm_limit: Annotated[str, Form()] = "",
    concurrency_limit: Annotated[str, Form()] = "",
    quota_mode: Annotated[str, Form()] = "manual",
    quota_scope: Annotated[str, Form()] = "key",
):
    _guard(request, csrf_token)
    try:
        record = await catalog.create_profile(
            db,
            provider_key=provider_key,
            name=name,
            model_id=model_id,
            credential_id=credential_id or None,
            credential_rotation=(
                credential_rotation if credential_rotation in CREDENTIAL_ROTATIONS else "round_robin"
            ),
            variant="",
            base_url_override=base_url_override,
            priority=int(priority or 100),
            slug=slug,
        )
        if record and record.model_id:
            parsed_rpm = _parse_limit(rpm_limit)
            parsed_rpd = _parse_limit(rpd_limit)
            parsed_tpm = _parse_limit(tpm_limit)
            parsed_conc = _parse_limit(concurrency_limit)
            parsed_mode = quota_mode if quota_mode in limits.QUOTA_MODES else "manual"
            parsed_scope = quota_scope if quota_scope in limits.QUOTA_SCOPES else "key"
            has_limit_input = bool(
                rpm_limit.strip()
                or rpd_limit.strip()
                or tpm_limit.strip()
                or concurrency_limit.strip()
                or parsed_mode != "manual"
                or parsed_scope != "key"
            )
            if has_limit_input:
                if record.credential_id:
                    # Limits belong to the selected API key + model, never to
                    # the profile. Other keys keep their own independent rows.
                    await limits.set_quota(
                        db,
                        provider_key=record.provider_key,
                        credential_id=record.credential_id,
                        model_id=record.model_id,
                        rpm_limit=parsed_rpm,
                        rpd_limit=parsed_rpd,
                        tpm_limit=parsed_tpm,
                        concurrency_limit=parsed_conc,
                        quota_mode=parsed_mode,
                        quota_scope=parsed_scope,
                    )
    except (ValueError, TypeError) as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, f"Model profile '{record.name}' created.")
    return _redirect(request, "/ai/profiles")


@dashboard_router.post("/ai/profiles/{profile_id}/update")
async def ai_update_profile(
    request: Request,
    profile_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    name: Annotated[str, Form()] = "",
    model_id: Annotated[str, Form()] = "",
    credential_id: Annotated[str, Form()] = "",
    credential_rotation: Annotated[str, Form()] = "round_robin",
    base_url_override: Annotated[str, Form()] = "",
    priority: Annotated[str, Form()] = "100",
    enabled: Annotated[str, Form()] = "",
    rpm_limit: Annotated[str, Form()] = "",
    rpd_limit: Annotated[str, Form()] = "",
    tpm_limit: Annotated[str, Form()] = "",
    concurrency_limit: Annotated[str, Form()] = "",
    quota_mode: Annotated[str, Form()] = "manual",
    quota_scope: Annotated[str, Form()] = "key",
):
    _guard(request, csrf_token)
    try:
        record = await catalog.update_profile(
            db,
            profile_id,
            name=name,
            model_id=model_id,
            credential_id=credential_id,
            credential_rotation=(
                credential_rotation if credential_rotation in CREDENTIAL_ROTATIONS else "round_robin"
            ),
            variant="",
            base_url_override=base_url_override,
            priority=int(priority or 100),
            enabled=enabled in {"on", "true", "1"},
        )
        if record and record.model_id:
            parsed_rpm = _parse_limit(rpm_limit)
            parsed_rpd = _parse_limit(rpd_limit)
            parsed_tpm = _parse_limit(tpm_limit)
            parsed_conc = _parse_limit(concurrency_limit)
            parsed_mode = quota_mode if quota_mode in limits.QUOTA_MODES else "manual"
            parsed_scope = quota_scope if quota_scope in limits.QUOTA_SCOPES else "key"
            has_limit_input = bool(
                rpm_limit.strip()
                or rpd_limit.strip()
                or tpm_limit.strip()
                or concurrency_limit.strip()
                or parsed_mode != "manual"
                or parsed_scope != "key"
            )
            if record.credential_id:
                credential = await catalog.get_credential(db, record.credential_id)
                model = await catalog.get_model(db, record.model_id)
                if (
                    credential
                    and model
                    and credential.provider_key == record.provider_key
                    and model.provider_key == record.provider_key
                ):
                    existing_quota = await limits.get_quota(db, record.credential_id, record.model_id)
                    if has_limit_input or existing_quota is not None:
                        await limits.set_quota(
                            db,
                            provider_key=record.provider_key,
                            credential_id=record.credential_id,
                            model_id=record.model_id,
                            rpm_limit=parsed_rpm,
                            rpd_limit=parsed_rpd,
                            tpm_limit=parsed_tpm,
                            concurrency_limit=parsed_conc,
                            quota_mode=parsed_mode,
                            quota_scope=parsed_scope,
                        )
            # Automatic-rotation profiles never carry quota settings: limits
            # are configured per API key + model on each key's own form.
    except (ValueError, TypeError) as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, "Model profile updated.")
    return _redirect(request, f"/ai/profiles/detail/{profile_id}")


@dashboard_router.post("/ai/profiles/{profile_id}/toggle")
async def ai_toggle_profile(
    request: Request,
    profile_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    enabled: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    record = await catalog.get_profile(db, profile_id)
    if record is not None:
        await catalog.update_profile(db, profile_id, enabled=enabled in {"on", "true", "1"})
    return _redirect(request, "/ai/profiles")


@dashboard_router.post("/ai/profiles/{profile_id}/delete")
async def ai_delete_profile(
    request: Request,
    profile_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    _guard(request, csrf_token)
    removed = await catalog.delete_profile(db, profile_id)
    flash(
        request,
        "Model profile removed." if removed else "Model profile not found.",
        "success" if removed else "error",
    )
    return _redirect(request, "/ai/profiles")


@dashboard_router.post("/ai/profiles/{profile_id}/tokens")
async def ai_create_profile_token(
    request: Request,
    profile_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    name: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    profile = await catalog.get_profile(db, profile_id)
    if (
        profile is None
        or not profile.enabled
        or not profile.model_id
        or not profile.provider_key
    ):
        flash(request, "Configure and enable a model before creating a bearer token.", "error")
        return _redirect(request, f"/ai/profiles/detail/{profile_id}")
    record, raw = await profile_tokens.create_profile_token(db, profile.id, name=name)
    # Shown exactly once on the detail page after the redirect; never stored in
    # plaintext anywhere else.
    request.session["_ai_profile_token_created"] = {"name": record.name, "raw": raw}
    flash(request, "Bearer token created. Copy it now — it won't be shown again.")
    return _redirect(request, f"/ai/profiles/detail/{profile.id}")


@dashboard_router.post("/ai/profiles/{profile_id}/tokens/{token_id}/delete")
async def ai_delete_profile_token(
    request: Request,
    profile_id: str,
    token_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    _guard(request, csrf_token)
    removed = await profile_tokens.delete_profile_token(db, profile_id, token_id)
    flash(
        request,
        "Bearer token deleted." if removed else "Bearer token not found.",
        "success" if removed else "error",
    )
    return _redirect(request, f"/ai/profiles/detail/{profile_id}")


@dashboard_router.post("/ai/profiles/{profile_id}/duplicate")
async def ai_duplicate_profile(
    request: Request,
    profile_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    new_name: Annotated[str, Form()] = "",
    new_slug: Annotated[str, Form()] = "",
    model_id: Annotated[str, Form()] = "",
    credential_id: Annotated[str, Form()] = "",
    variant: Annotated[str, Form()] = "",
    base_url_override: Annotated[str, Form()] = "",
    priority: Annotated[str, Form()] = "",
    rpm_limit: Annotated[str, Form()] = "",
    rpd_limit: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    try:
        record = await catalog.duplicate_profile(
            db,
            profile_id,
            new_name=new_name,
            new_slug=new_slug,
            model_id=model_id,
            credential_id=credential_id or None,
            variant=variant or None,
            base_url_override=base_url_override or None,
            priority=int(priority) if priority.strip() else None,
        )
    except (ValueError, TypeError) as exc:
        flash(request, str(exc), "error")
        return _redirect(request, "/ai/profiles")
    # Simplified-form quota semantics: write the (credential, model) pair only
    # when the copy has a pinned credential and at least one non-blank limit.
    parsed_rpm = _parse_limit(rpm_limit)
    parsed_rpd = _parse_limit(rpd_limit)
    if record.credential_id and record.model_id and (parsed_rpm is not None or parsed_rpd is not None):
        await limits.set_quota(
            db,
            provider_key=record.provider_key or "",
            credential_id=record.credential_id,
            model_id=record.model_id,
            rpm_limit=parsed_rpm,
            rpd_limit=parsed_rpd,
        )
    flash(request, f"Duplicated as '{record.name}' with the same API key and your chosen model settings.")
    return _redirect(request, f"/ai/profiles/detail/{record.id}")


@dashboard_router.post("/ai/profiles/{profile_id}/complete-setup")
async def ai_complete_profile_setup(
    request: Request,
    profile_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    provider_key: Annotated[str, Form()],
    model_id: Annotated[str, Form()],
):
    """Bind a bare profile (the "Default" one) to a provider and model."""

    _guard(request, csrf_token)
    try:
        record = await catalog.complete_profile_setup(db, profile_id, provider_key, model_id)
    except ValueError as exc:
        flash(request, str(exc), "error")
        return _redirect(request, f"/ai/profiles/detail/{profile_id}")
    if record is None:
        raise HTTPException(status_code=404, detail="Model profile not found.")
    flash(request, f"Profile '{record.name}' is set up and ready to use.")
    return _redirect(request, f"/ai/profiles/detail/{record.id}")


# ── Guided profile creation wizard ──────────────────────────────────────────
#
# Five steps, in this exact order:
#   1 Profile Information    — name (+ optional custom id)
#   2 Select Provider        — built-in, an existing custom provider, or a
#                              new custom endpoint
#   3 Connect Account        — pick an existing account or add a new key.
#                              This comes before discovery because scanning
#                              needs a key.
#   4 Discover & Select Model — the existing catalog is reused whenever the
#                              provider already has models; scanning is an
#                              explicit action that only runs when needed.
#   5 Review & Create        — every selection is editable before creating.
#
# Progress lives in the session as {name, slug, provider_key, credential_id,
# model_id}. Each GET re-derives its data from the database, so Back is a
# plain link, and nothing is written until the account step (provider +
# credential) or the final confirm (the profile itself).

_WIZARD_SESSION_KEY = "_ai_profile_wizard"

_WIZARD_STEPS: list[dict[str, Any]] = [
    {"num": 1, "key": "info", "label": "Profile info", "path": "/ai/profiles/new"},
    {"num": 2, "key": "provider", "label": "Provider", "path": "/ai/profiles/new/provider"},
    {"num": 3, "key": "account", "label": "Account", "path": "/ai/profiles/new/account"},
    {"num": 4, "key": "model", "label": "Model", "path": "/ai/profiles/new/model"},
    {"num": 5, "key": "review", "label": "Review", "path": "/ai/profiles/new/review"},
]

# Maps each step onto the session field that proves it is complete.
_WIZARD_STEP_FIELDS = {"info": "name", "provider": "provider_key", "account": "credential_id", "model": "model_id"}


def _wizard_context(request: Request, *, step_key: str, **extra: Any) -> dict[str, Any]:
    step_num = next(item["num"] for item in _WIZARD_STEPS if item["key"] == step_key)
    context: dict[str, Any] = {
        "current_page": "ai",
        "mcp_base": get_base_url(request),
        "api_base": get_api_base_url(request),
        "step": step_key,
        "step_num": step_num,
        "wizard_steps": _WIZARD_STEPS,
        "sections": SECTIONS,
        "active_tab": "profiles",
        "use_cases": USE_CASES,
        "capability_labels": CAPABILITIES,
        "adapters": catalog.ADAPTERS,
    }
    context.update(extra)
    return context


async def _wizard_provider_options(db: AsyncSession) -> list[dict[str, str]]:
    options = [{"key": spec.key, "name": spec.name} for spec in PROVIDERS.values()]
    options += [
        {"key": row.provider_key, "name": row.name}
        for row in await catalog.list_custom_providers(db)
    ]
    return options


def _wizard_session(request: Request) -> dict[str, Any] | None:
    return request.session.get(_WIZARD_SESSION_KEY)


def _wizard_gate(request: Request, *required: str) -> dict[str, Any] | None:
    """Return the session wizard once every *required* field is filled."""

    wizard = _wizard_session(request)
    if wizard and all(wizard.get(field) for field in required):
        return wizard
    return None


def _wizard_first_missing(wizard: dict[str, Any] | None) -> str:
    """The first step the wizard has not completed yet."""

    wizard = wizard or {}
    for item in _WIZARD_STEPS:
        field = _WIZARD_STEP_FIELDS.get(item["key"])
        if field and not wizard.get(field):
            return item["path"]
    return _WIZARD_STEPS[-1]["path"]


def _wizard_redirect(request: Request, wizard: dict[str, Any] | None) -> RedirectResponse | None:
    """Send an out-of-order visitor back to the first unfinished step."""

    if wizard:
        return None
    flash(request, "Let's finish the earlier steps first.", "error")
    return _redirect(request, _wizard_first_missing(_wizard_session(request)))


@dashboard_router.get("/ai/profiles/new")
async def ai_profile_wizard(request: Request, db: DbDep):
    """Step 1 — profile information."""

    return render(
        request,
        "ai_profile_wizard.html",
        **_wizard_context(request, step_key="info", wizard=_wizard_session(request) or {}),
    )


@dashboard_router.post("/ai/profiles/new")
async def ai_profile_wizard_info(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    name: Annotated[str, Form()],
    slug: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    name = (name or "").strip()
    if not name:
        flash(request, "Give the profile a name to continue.", "error")
        return _redirect(request, "/ai/profiles/new")
    wizard = _wizard_session(request) or {}
    wizard["name"] = name[:120]
    wizard["slug"] = (slug or "").strip()[:80]
    request.session[_WIZARD_SESSION_KEY] = wizard
    return _redirect(request, "/ai/profiles/new/provider")


@dashboard_router.get("/ai/profiles/new/provider")
async def ai_profile_wizard_provider(request: Request, db: DbDep):
    """Step 2 — select a provider (built-in, existing custom, or new)."""

    wizard = _wizard_gate(request, "name")
    redirect = _wizard_redirect(request, wizard)
    if redirect:
        return redirect
    return render(
        request,
        "ai_profile_wizard.html",
        **_wizard_context(
            request,
            step_key="provider",
            wizard=wizard,
            provider_options=await _wizard_provider_options(db),
        ),
    )


@dashboard_router.post("/ai/profiles/new/provider")
async def ai_profile_wizard_pick_provider(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    provider_key: Annotated[str, Form()],
    custom_provider_key: Annotated[str, Form()] = "",
    custom_provider_name: Annotated[str, Form()] = "",
    custom_base_url: Annotated[str, Form()] = "",
    custom_models_path: Annotated[str, Form()] = "",
    custom_adapter: Annotated[str, Form()] = "",
    custom_auth_header: Annotated[str, Form()] = "",
    custom_auth_scheme: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    wizard = _wizard_gate(request, "name")
    redirect = _wizard_redirect(request, wizard)
    if redirect:
        return redirect
    try:
        if provider_key == "__custom__":
            # The custom provider id is optional: derive it from the display
            # name (or the profile name), and fill any blank technical field
            # from the configuration inferred for the base URL. An id that
            # already exists is rejected, so the flow can never create a
            # duplicate provider — pick the existing one from the dropdown.
            display = (custom_provider_name or "").strip() or wizard["name"].strip()
            derived_id = (custom_provider_key or "").strip() or catalog.normalize_provider_key(display)
            inferred = infer_provider_config(custom_base_url, display)
            record = await catalog.save_custom_provider(
                db,
                provider_key=derived_id,
                name=display or derived_id,
                adapter=(custom_adapter or "").strip() or inferred["adapter"],
                base_url=custom_base_url,
                models_path=(custom_models_path or "").strip() or inferred["models_path"],
                auth_header=(custom_auth_header or "").strip() or inferred["auth_header"],
                auth_scheme=custom_auth_scheme,
                operations=list(inferred["operations"]),
                default_capabilities=[],
                streaming=True,
            )
            resolved_key = record.provider_key
        else:
            resolved_key = catalog.normalized_provider_key(provider_key)
            if await catalog.resolve_provider(db, resolved_key) is None:
                raise ValueError("Unknown provider.")
    except (ValueError, TypeError) as exc:
        flash(request, str(exc), "error")
        return _redirect(request, "/ai/profiles/new/provider")
    if wizard.get("provider_key") != resolved_key:
        # A different provider means the connected account and the chosen
        # model no longer apply; drop them so providers can never be mixed.
        wizard.pop("credential_id", None)
        wizard.pop("model_id", None)
    wizard["provider_key"] = resolved_key
    request.session[_WIZARD_SESSION_KEY] = wizard
    return _redirect(request, "/ai/profiles/new/account")


@dashboard_router.get("/ai/profiles/new/account")
async def ai_profile_wizard_account(request: Request, db: DbDep):
    """Step 3 — connect an account (existing, or a new key)."""

    wizard = _wizard_gate(request, "provider_key")
    redirect = _wizard_redirect(request, wizard)
    if redirect:
        return redirect
    provider_key = wizard["provider_key"]
    spec = await catalog.resolve_provider(db, provider_key)
    accounts = [
        catalog.public_credential(row)
        for row in await catalog.list_credentials(db, provider_key)
    ]
    return render(
        request,
        "ai_profile_wizard.html",
        **_wizard_context(
            request,
            step_key="account",
            wizard=wizard,
            provider_name=spec.name if spec else provider_key,
            accounts=accounts,
        ),
    )


@dashboard_router.post("/ai/profiles/new/account")
async def ai_profile_wizard_connect_account(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    credential_id: Annotated[str, Form()] = "",
    key_label: Annotated[str, Form()] = "",
    api_key: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    wizard = _wizard_gate(request, "provider_key")
    redirect = _wizard_redirect(request, wizard)
    if redirect:
        return redirect
    provider_key = wizard["provider_key"]
    try:
        if (api_key or "").strip():
            # A new key: add_credential checks the provider's fingerprint
            # index, so re-adding an already-stored key can never duplicate.
            record = await catalog.add_credential(
                db, provider_key, key_label or "Account", api_key
            )
            wizard["credential_id"] = record.id
        elif credential_id:
            record = await catalog.get_credential(db, credential_id)
            if record is None or record.provider_key != provider_key:
                raise ValueError("That account does not belong to this provider.")
            wizard["credential_id"] = record.id
        else:
            raise ValueError("Choose an existing account or add a new API key.")
    except (ValueError, TypeError) as exc:
        flash(request, str(exc), "error")
        return _redirect(request, "/ai/profiles/new/account")
    request.session[_WIZARD_SESSION_KEY] = wizard
    return _redirect(request, "/ai/profiles/new/model")


@dashboard_router.get("/ai/profiles/new/model")
async def ai_profile_wizard_model(request: Request, db: DbDep):
    """Step 4 — discover & select a model, reusing the catalog when possible."""

    wizard = _wizard_gate(request, "credential_id")
    redirect = _wizard_redirect(request, wizard)
    if redirect:
        return redirect
    provider_key = wizard["provider_key"]
    spec = await catalog.resolve_provider(db, provider_key)
    credential_row = await catalog.get_credential(db, wizard["credential_id"])
    # Reuse the catalog whenever the provider already has models — no scan is
    # run here. Scanning is an explicit POST below, used only when needed.
    models = [
        catalog.public_model(row)
        for row in await catalog.list_models(db, provider_key)
    ]
    return render(
        request,
        "ai_profile_wizard.html",
        **_wizard_context(
            request,
            step_key="model",
            wizard=wizard,
            models=models,
            provider_name=spec.name if spec else provider_key,
            account_label=credential_row.label if credential_row else "",
        ),
    )


@dashboard_router.post("/ai/profiles/new/scan")
async def ai_profile_wizard_scan(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    """Run discovery for the selected provider with the connected account."""

    _guard(request, csrf_token)
    wizard = _wizard_gate(request, "credential_id")
    redirect = _wizard_redirect(request, wizard)
    if redirect:
        return redirect
    provider_key = wizard["provider_key"]
    try:
        spec = await catalog.resolve_provider(db, provider_key)
        credential = await catalog.get_credential(db, wizard["credential_id"])
        if spec is None or credential is None:
            raise ValueError("The selected provider or account is no longer available.")
        base_url, discovery_url = await catalog.effective_urls(db, provider_key)
        discovered = await discover_models(
            spec,
            decrypt_secret(credential.secret_encrypted),
            base_url=base_url,
            discovery_url=discovery_url,
        )
        await catalog.upsert_discovered_models(db, provider_key, discovered)
    except Exception as exc:  # surfaced to the admin, not swallowed
        flash(request, f"The scan failed: {exc}", "error")
        return _redirect(request, "/ai/profiles/new/model")
    return _redirect(request, "/ai/profiles/new/model")


@dashboard_router.post("/ai/profiles/new/model")
async def ai_profile_wizard_pick_model(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    model_id: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    wizard = _wizard_gate(request, "credential_id")
    redirect = _wizard_redirect(request, wizard)
    if redirect:
        return redirect
    provider_key = wizard["provider_key"]
    # The visible radio is named "_select" for JS styling; the hidden field
    # carries the canonical model_id. Accept either so no-JS submissions work.
    picked = (model_id or "").strip()
    if not picked:
        form = await request.form()
        picked = str(form.get("_select") or "").strip()
    model = await catalog.get_model(db, picked) if picked else None
    if model is None or model.provider_key != provider_key:
        flash(request, "Choose one of the listed models.", "error")
        return _redirect(request, "/ai/profiles/new/model")
    wizard["model_id"] = model.id
    request.session[_WIZARD_SESSION_KEY] = wizard
    return _redirect(request, "/ai/profiles/new/review")


@dashboard_router.get("/ai/profiles/new/review")
async def ai_profile_wizard_review(request: Request, db: DbDep):
    """Step 5 — review every selection and configure serving options."""

    wizard = _wizard_gate(request, "model_id")
    redirect = _wizard_redirect(request, wizard)
    if redirect:
        return redirect
    provider_key = wizard["provider_key"]
    spec = await catalog.resolve_provider(db, provider_key)
    credential_row = await catalog.get_credential(db, wizard["credential_id"])
    model_row = await catalog.get_model(db, wizard["model_id"])
    if spec is None or credential_row is None or model_row is None:
        # Something behind the selections went missing; restart the flow.
        request.session.pop(_WIZARD_SESSION_KEY, None)
        flash(request, "Part of that selection is no longer available. Let's start again.", "error")
        return _redirect(request, "/ai/profiles/new")
    quota = None
    quotas: dict[str, dict[str, Any]] = {}
    for q in await limits.list_quotas(db, include_advisory=True):
        if q["model_id"] == wizard["model_id"] and not q["advisory"]:
            quotas[q["credential_id"]] = q
    quota = quotas.get(wizard["credential_id"])
    accounts = [
        catalog.public_credential(row)
        for row in await catalog.list_credentials(db, provider_key)
    ]
    return render(
        request,
        "ai_profile_wizard.html",
        **_wizard_context(
            request,
            step_key="review",
            wizard=wizard,
            provider_name=spec.name,
            account=catalog.public_credential(credential_row),
            accounts=accounts,
            quotas=quotas,
            model={
                **catalog.public_model(model_row),
                "metadata": catalog.loads(model_row.metadata_json, {}),
            },
            quota=quota,
        ),
    )


@dashboard_router.post("/ai/profiles/new/confirm")
async def ai_profile_wizard_confirm(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    rpm_limit: Annotated[str, Form()] = "",
    rpd_limit: Annotated[str, Form()] = "",
    tpm_limit: Annotated[str, Form()] = "",
    concurrency_limit: Annotated[str, Form()] = "",
    base_url_override: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    wizard = _wizard_gate(request, "model_id")
    redirect = _wizard_redirect(request, wizard)
    if redirect:
        return redirect
    try:
        record = await catalog.create_profile(
            db,
            provider_key=wizard["provider_key"],
            name=wizard["name"],
            slug=wizard.get("slug", ""),
            model_id=wizard["model_id"],
            # A profile is an application configuration package: it reuses
            # the provider's API keys and rotates across them. The key chosen
            # during the wizard is only used for discovery and optional
            # per-key quota configuration.
            credential_id=None,
            base_url_override=base_url_override,
        )
        discovery_credential_id = wizard.get("credential_id")
        has_key_limits = any(
            value.strip()
            for value in (rpm_limit, rpd_limit, tpm_limit, concurrency_limit)
        )
        if discovery_credential_id and has_key_limits:
            await limits.set_quota(
                db,
                provider_key=record.provider_key,
                credential_id=discovery_credential_id,
                model_id=record.model_id,
                rpm_limit=_parse_limit(rpm_limit),
                rpd_limit=_parse_limit(rpd_limit),
                tpm_limit=_parse_limit(tpm_limit),
                concurrency_limit=_parse_limit(concurrency_limit),
            )
    except (ValueError, TypeError) as exc:
        # Keep the session so the administrator can fix the selection.
        flash(request, str(exc), "error")
        return _redirect(request, "/ai/profiles/new/review")
    request.session.pop(_WIZARD_SESSION_KEY, None)
    flash(request, f"Profile '{record.name}' is ready.")
    return _redirect(request, f"/ai/profiles/detail/{record.id}")


@dashboard_router.post("/ai/profiles/new/cancel")
async def ai_profile_wizard_cancel(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    """Discard the in-progress wizard and return to the profiles list."""

    _guard(request, csrf_token)
    request.session.pop(_WIZARD_SESSION_KEY, None)
    return _redirect(request, "/ai/profiles")


# ── Attach profiles to MCP endpoints ────────────────────────────────────────


@dashboard_router.post("/ai/instances/{instance_id}/profiles")
async def ai_attach_profile(
    request: Request,
    instance_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    profile_id: Annotated[str, Form()],
    alias: Annotated[str, Form()] = "",
    priority: Annotated[str, Form()] = "0",
):
    _guard(request, csrf_token)
    try:
        await catalog.attach_profile(
            db, instance_id, profile_id, alias=alias, priority=int(priority or 0)
        )
    except ValueError as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, "Profile attached to this MCP endpoint.")
    return _redirect(request, f"/ai/endpoints/detail/{instance_id}")


@dashboard_router.post("/ai/instance-profiles/{link_id}/toggle")
async def ai_toggle_instance_profile(
    request: Request,
    instance_id: str,
    link_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    enabled: Annotated[str, Form()] = "",
):
    _guard(request, csrf_token)
    await catalog.set_instance_profile_enabled(
        db, link_id, enabled in {"on", "true", "1"}
    )
    return _redirect(request, f"/ai/endpoints/detail/{instance_id}")


@dashboard_router.post("/ai/instance-profiles/{link_id}/delete")
async def ai_detach_profile(
    request: Request,
    instance_id: str,
    link_id: str,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
):
    _guard(request, csrf_token)
    await catalog.detach_profile(db, link_id)
    return _redirect(request, f"/ai/endpoints/detail/{instance_id}")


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
        "context": routed.context,
    }


# ── Stateful conversation routing & quota observability API ───────────────────

def _public_quota_view(row: Any) -> dict[str, Any]:
    """Public, secret-free view of one quota row for the dashboard."""

    return {
        "id": row.id,
        "provider_key": row.provider_key,
        "credential_id": row.credential_id,
        "model_id": row.model_id,
        "rpm_limit": row.rpm_limit,
        "rpd_limit": row.rpd_limit,
        "tpm_limit": row.tpm_limit,
        "concurrency_limit": row.concurrency_limit,
        "quota_mode": row.quota_mode,
        "quota_scope": row.quota_scope,
        "rpm_usage": row.rpm_usage,
        "rpd_usage": row.rpd_usage,
        "tpm_usage": row.tpm_usage,
        "tpm_reserved": row.tpm_reserved,
        "active_concurrency": row.active_concurrency,
        "enabled": bool(row.enabled),
        "advisory": bool(row.advisory),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@api_router.get("/routing/overview")
async def api_ai_routing_overview(db: DbDep) -> dict[str, Any]:
    """Per-project quota state, active affinities and cooldowns for the dashboard.

    Never exposes API keys or secrets — only ids, limits, usage and health.
    """

    project_id = get_project_id(db)
    quota_rows = await limits.list_quotas(db, include_advisory=False)
    credentials = await catalog.list_credentials(db)
    credential_rows = [row for row in credentials if row.project_id == project_id]

    # Cooldowns: credentials paused from rotation.
    from app.models import utcnow as _utcnow

    now = _utcnow()
    cooled = [
        {
            "credential_id": row.id,
            "provider_key": row.provider_key,
            "label": row.label,
            "status": row.status,
            "unavailable_reason": row.unavailable_reason,
            "cooldown_until": row.cooldown_until.isoformat()
            if row.cooldown_until
            else None,
            "quota_reset_at": row.quota_reset_at.isoformat()
            if row.quota_reset_at
            else None,
        }
        for row in credential_rows
        if row.cooldown_until is not None and row.cooldown_until > now
    ]

    # Active affinities from open turns.
    turns = (
        await db.scalars(
            select(AIConversationTurn).where(
                AIConversationTurn.project_id == project_id,
                AIConversationTurn.state.in_({conversation.TURN_PENDING, conversation.TURN_CONTINUING}),
            )
        )
    ).all()
    affinities = [
        {
            "turn_id": row.turn_id,
            "conversation_id": row.conversation_id,
            "served_model_id": row.served_model_id,
            "affinity_mode": row.affinity_mode,
            "affinity_credential_id": row.affinity_credential_id,
            "failover_count": row.failover_count,
            "generation_count": row.generation_count,
            "input_tokens": row.input_tokens,
            "output_tokens": row.output_tokens,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }
        for row in turns
    ]

    return {
        "project_id": project_id,
        "quotas": [_public_quota_view(q) for q in quota_rows],
        "cooldowns": cooled,
        "active_affinities": affinities,
    }


@api_router.get("/routing/conversations")
async def api_ai_conversations(
    db: DbDep, limit: Annotated[int, Query()] = 50
) -> dict[str, Any]:
    """List recent conversations for the current project."""

    project_id = get_project_id(db)
    rows = (
        await db.scalars(
            select(AIConversation)
            .where(AIConversation.project_id == project_id)
            .order_by(AIConversation.updated_at.desc())
            .limit(max(1, min(limit, 200)))
        )
    ).all()
    return {
        "conversations": [
            {
                "id": row.id,
                "conversation_id": row.conversation_id,
                "requested_model": row.requested_model,
                "served_model_id": row.served_model_id,
                "provider_key": row.provider_key,
                "state": row.state,
                "title": row.title,
                "last_turn_id": row.last_turn_id,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }
            for row in rows
        ]
    }


@api_router.get("/routing/conversations/{conversation_id}/turns")
async def api_ai_conversation_turns(
    conversation_id: str, db: DbDep
) -> dict[str, Any]:
    """Turns (and their generations/tool calls) within one conversation."""

    project_id = get_project_id(db)
    conv = await conversation.get_conversation(db, project_id, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    turns = (
        await db.scalars(
            select(AIConversationTurn)
            .where(
                AIConversationTurn.project_id == project_id,
                AIConversationTurn.conversation_id == conversation_id,
            )
            .order_by(AIConversationTurn.created_at.asc())
        )
    ).all()
    turn_ids = [turn.turn_id for turn in turns]
    generations_by_turn: dict[str, list[AIGeneration]] = {turn_id: [] for turn_id in turn_ids}
    if turn_ids:
        for generation in (
            await db.scalars(
                select(AIGeneration)
                .where(
                    AIGeneration.project_id == project_id,
                    AIGeneration.turn_id.in_(turn_ids),
                )
                .order_by(AIGeneration.created_at.asc())
            )
        ).all():
            generations_by_turn.setdefault(generation.turn_id, []).append(generation)
    tool_calls_by_turn = await conversation.list_tool_ledger_for_turns(
        db, project_id, turn_ids
    )
    turn_list = []
    for turn in turns:
        generations = generations_by_turn.get(turn.turn_id, [])
        tool_calls = tool_calls_by_turn.get(turn.turn_id, [])
        turn_list.append(
            {
                "turn_id": turn.turn_id,
                "served_model_id": turn.served_model_id,
                "affinity_mode": turn.affinity_mode,
                "affinity_credential_id": turn.affinity_credential_id,
                "state": turn.state,
                "generation_count": turn.generation_count,
                "failover_count": turn.failover_count,
                "input_tokens": turn.input_tokens,
                "output_tokens": turn.output_tokens,
                "created_at": turn.created_at.isoformat() if turn.created_at else None,
                "completed_at": turn.completed_at.isoformat() if turn.completed_at else None,
                "generations": [
                    {
                        "generation_id": g.generation_id,
                        "credential_id": g.credential_id,
                        "model_id": g.model_id,
                        "state": g.state,
                        "operation": g.operation,
                        "input_tokens": g.input_tokens,
                        "output_tokens": g.output_tokens,
                        "delivered_chars": g.delivered_chars,
                        "tool_call_count": g.tool_call_count,
                        "interrupted": g.interrupted,
                        "retry_count": g.retry_count,
                        "provider_request_id": g.provider_request_id,
                        "created_at": g.created_at.isoformat() if g.created_at else None,
                    }
                    for g in generations
                ],
                "tool_calls": [
                    {
                        "tool_call_id": t.tool_call_id,
                        "tool_name": t.tool_name,
                        "execution_status": t.execution_status,
                        "idempotency_key": t.idempotency_key,
                        "created_at": t.created_at.isoformat() if t.created_at else None,
                        "completed_at": t.completed_at.isoformat() if t.completed_at else None,
                    }
                    for t in tool_calls
                ],
            }
        )
    return {
        "conversation_id": conversation_id,
        "turns": turn_list,
    }


@api_router.get("/routing/events")
async def api_ai_routing_events(
    db: DbDep, limit: Annotated[int, Query()] = 100
) -> dict[str, Any]:
    """Recent routing/failover/quota decisions for observability."""

    project_id = get_project_id(db)
    rows = (
        await db.scalars(
            select(AIRoutingEvent)
            .where(AIRoutingEvent.project_id == project_id)
            .order_by(AIRoutingEvent.created_at.desc())
            .limit(max(1, min(limit, 500)))
        )
    ).all()
    return {
        "events": [
            {
                "id": row.id,
                "turn_id": row.turn_id,
                "conversation_id": row.conversation_id,
                "credential_id": row.credential_id,
                "model_id": row.model_id,
                "event_type": row.event_type,
                "category": row.category,
                "detail": row.detail,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ]
    }
