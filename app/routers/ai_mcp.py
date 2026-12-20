"""Public MCP endpoints for managed AI instances.

Paths use three segments (``/AI/{slug}/MCP``) so the Cloudflare edge treats
them as ordinary backend routes rather than mistaking the instance slug for a
project id. They require no AgentMesh bearer token: like the other public MCP
endpoints, an instance is gated by its own enabled flag and by credentials
configured through the authenticated website.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import catalog
from app.ai.mcp import dispatch
from app.database import get_db
from app.routers.mcp_public import JsonRpcRequest

logger = logging.getLogger(__name__)

router = APIRouter(tags=["AI MCP"], include_in_schema=False)
DbDep = Annotated[AsyncSession, Depends(get_db)]


@router.get("/__ai_engine_diag", include_in_schema=False)
async def ai_engine_diag(db: DbDep) -> dict[str, Any]:
    """TEMPORARY: confirm the capability-engine schema. Removed after checking."""
    from sqlalchemy import text

    tables = (
        await db.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_name IN ('ai_discovery_runs', 'ai_capability_definitions') "
                "ORDER BY table_name"
            )
        )
    ).scalars().all()
    columns = (
        await db.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'ai_models' AND column_name IN ("
                "'capability_states_json', 'input_modalities_json', 'output_modalities_json', "
                "'endpoints_json', 'reasoning_json', 'parameters_json', 'max_output_tokens', "
                "'family', 'routing_suffix') ORDER BY column_name"
            )
        )
    ).scalars().all()
    return {"engine_tables": list(tables), "engine_columns": list(columns)}


@router.get("/AI/{slug}/MCP")
async def ai_instance_info(slug: str, db: DbDep) -> dict[str, Any]:
    instance = await catalog.get_instance_by_slug(db, slug)
    if instance is None:
        raise HTTPException(status_code=404, detail="AI MCP instance not found.")
    return {
        "endpoint": f"/AI/{instance.slug}/MCP",
        "instance": instance.slug,
        "name": instance.name,
        "instance_type": instance.instance_type,
        "provider": instance.provider_key,
        "providers": catalog.loads(instance.provider_keys_json, []),
        "enabled": bool(instance.enabled),
        "routing_policy": instance.routing_policy,
        "protocol": "jsonrpc-2.0",
        "methods": ["initialize", "tools/list", "tools/call"],
        "note": "No bearer token required. Enabled models and their capabilities define the tool list.",
    }


@router.post("/AI/{slug}/MCP")
async def ai_instance_mcp(slug: str, body: JsonRpcRequest, db: DbDep) -> dict[str, Any]:
    instance = await catalog.get_instance_by_slug(db, slug)
    if instance is None:
        raise HTTPException(status_code=404, detail="AI MCP instance not found.")
    return await dispatch(body, db, instance)
