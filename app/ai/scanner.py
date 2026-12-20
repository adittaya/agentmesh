"""The five-stage discovery pipeline and its orchestration.

Stages, in order:

1. **Discovery** — a provider adapter fetches raw model entries (with
   pagination); raw responses are never rewritten here.
2. **Enrichment** — each raw entry is normalized: modalities, parameters,
   reasoning configuration, endpoints, variants, limits, pricing, family.
3. **Capability normalization** — the four-state engine derives supported /
   unsupported / unknown / conditional states with evidence records.
4. **Verification** — administrator overrides are re-applied so they always win
   and are never erased by a rescan. Runtime verification is *explicit only*:
   routine scans never make inference calls.
5. **Synchronization** — catalog upsert (deduplicated by provider model id),
   incremental change detection, and the discovery-run record.

Modes: ``full`` (rescan everything), ``incremental`` (update only entries
whose raw payload changed), ``refresh`` (single-model re-fetch) and
``scheduled`` (opt-in per provider via its config). Every run is recorded in
``ai_discovery_runs`` with per-stage counts and errors.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import catalog
from app.ai.discovery import (
    DiscoveryError,
    adapter_for,
    normalize_discovered_model,
)
from app.security import decrypt_secret

logger = logging.getLogger(__name__)

SCAN_MODES = ("full", "incremental", "refresh", "scheduled")


def _raw_model_id(raw: dict[str, Any]) -> str:
    return str(raw.get("id") or raw.get("name") or "").strip()


async def scan_provider(
    db: AsyncSession,
    provider_key: str,
    *,
    api_key: str | None = None,
    mode: str = "full",
    only_model: str = "",
) -> dict[str, Any]:
    """Run the full pipeline for one provider and record the outcome.

    Returns a report dict (also persisted as an ``ai_discovery_runs`` row):
    status, counts, per-stage report and errors. Never raises for provider
    failures — they are captured in the report so the UI can show them.
    """

    if mode not in SCAN_MODES:
        mode = "full"
    spec = await catalog.resolve_provider(db, provider_key)
    if spec is None:
        raise ValueError(f"Unknown provider: {provider_key}")
    base_url, discovery_url = await catalog.effective_urls(db, provider_key)

    # Credential selection: an explicit key wins; otherwise use the first
    # enabled stored credential (decrypted in memory only).
    credential_label = ""
    secret = api_key or ""
    if not secret:
        for credential in await catalog.list_credentials(db, provider_key):
            if credential.enabled:
                secret = decrypt_secret(credential.secret_encrypted)
                credential_label = credential.label
                break
    if not secret:
        raise ValueError("No API key available for this provider. Add one first.")

    run = await catalog.create_discovery_run(db, provider_key, mode, credential_label)
    stages: dict[str, Any] = {}
    errors: list[str] = []
    report: dict[str, Any] = {
        "run_id": run.id,
        "provider_key": provider_key,
        "mode": mode,
        "status": "running",
        "stages": stages,
        "errors": errors,
        "models_found": 0,
        "models_added": 0,
        "models_updated": 0,
        "models_unchanged": 0,
    }

    try:
        # ── Stage 1: discovery ──────────────────────────────────────────
        adapter = adapter_for(provider_key)
        raw_models = await adapter.fetch_raw_models(
            spec, secret, base_url=base_url, discovery_url=discovery_url
        )
        stages["discovery"] = {"adapter": adapter.key, "found": len(raw_models)}
        report["models_found"] = len(raw_models)

        if only_model:
            raw_models = [item for item in raw_models if _raw_model_id(item) == only_model]
            if not raw_models:
                errors.append(f"Model '{only_model}' was not returned by {spec.name}.")
                raise DiscoveryError(f"Model '{only_model}' not found for {spec.name}.")

        # ── Stages 2 & 3: enrichment + capability normalization ─────────
        enriched: list[dict[str, Any]] = []
        for raw in raw_models:
            item = normalize_discovered_model(provider_key, raw, adapter=adapter.key)
            if item is not None:
                enriched.append(item)
        states_total = sum(len(item["capability_states"]) for item in enriched)
        stages["enrichment"] = {"normalized": len(enriched)}
        stages["normalization"] = {"capabilities_with_state": states_total}

        # ── Stages 4 & 5: verification + synchronization ────────────────
        sync = await catalog.upsert_discovered_models(db, provider_key, enriched, mode=mode)
        stages["verification"] = {
            "policy": "administrator overrides re-applied; runtime verification is explicit-only",
        }
        stages["synchronization"] = sync
        report["models_added"] = sync["added"]
        report["models_updated"] = sync["updated"]
        report["models_unchanged"] = sync["unchanged"]
        report["status"] = "success" if not errors else "partial"
    except Exception as exc:  # captured, never swallowed silently
        errors.append(str(exc))
        report["status"] = "failed"
        logger.warning("AI discovery failed for %s (%s): %s", provider_key, mode, exc)

    await catalog.finish_discovery_run(
        db,
        run.id,
        status=report["status"],
        counts={
            "models_found": report["models_found"],
            "models_added": report["models_added"],
            "models_updated": report["models_updated"],
            "models_unchanged": report["models_unchanged"],
        },
        errors=errors,
        stages=stages,
    )
    return report


async def run_due_scheduled_scans() -> list[dict[str, Any]]:
    """Scan providers whose configuration opts into scheduled synchronization.

    A provider opts in with ``config_json.scan_interval_hours`` (a positive
    number). Providers without it are never scanned automatically — scheduled
    sync is strictly opt-in so a deploy can never trigger unbounded API calls.
    """

    from datetime import timedelta

    from app.database import AsyncSessionLocal
    from app.models import utcnow

    results: list[dict[str, Any]] = []
    async with AsyncSessionLocal() as db:
        configs = await catalog.list_provider_configs(db)
        for config in configs:
            interval = config.config.get("scan_interval_hours")
            if not isinstance(interval, (int, float)) or interval <= 0:
                continue
            last_runs = await catalog.list_discovery_runs(
                db, config.provider_key, limit=1
            )
            now = utcnow()
            if last_runs:
                last_start = last_runs[0].get("started_at")
                if isinstance(last_start, str):
                    try:
                        from datetime import datetime

                        parsed = datetime.fromisoformat(last_start)
                        if parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=now.tzinfo)
                        if now - parsed < timedelta(hours=float(interval)):
                            continue
                    except ValueError:
                        pass
            try:
                report = await scan_provider(db, config.provider_key, mode="scheduled")
                results.append(report)
            except Exception as exc:
                logger.warning("Scheduled scan failed for %s: %s", config.provider_key, exc)
    return results