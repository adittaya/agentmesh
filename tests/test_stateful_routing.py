"""Tests for stateful conversation routing and quota-aware load balancing.

Uses mocked providers and deterministic quota state — no real API quotas are
consumed.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.ai import catalog, limits
from app.ai.conversation import (
    AFFINITY_STICKY,
    create_generation,
    get_conversation,
    get_or_create_conversation,
    get_or_create_turn,
    get_tool_ledger_by_call,
    get_turn,
    list_tool_ledger,
    record_routing_event,
    record_tool_call,
    select_affinity_credential,
    set_generation_state,
    set_tool_status,
)
from app.ai.models import AIRoutingEvent
from app.database import AsyncSessionLocal


async def _seed(provider: str = "gemini", model_id: str = "gemini-helium"):
    async with AsyncSessionLocal() as db:
        key1 = await catalog.add_credential(db, provider, "Key 1", f"sk-{provider}-1")
        key2 = await catalog.add_credential(db, provider, "Key 2", f"sk-{provider}-2")
        model = await catalog.add_manual_model(db, provider, model_id, "Test Model", ["text.chat"])
        return key1.id, key2.id, model.id


async def _set_quota(db, provider_key, credential_id, model_id, **kwargs):
    return await limits.set_quota(
        db,
        provider_key=provider_key,
        credential_id=credential_id,
        model_id=model_id,
        quota_mode="manual",
        quota_scope="key",
        enabled=True,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_conversation_and_turn_lifecycle():
    async with AsyncSessionLocal() as db:
        conv = await get_or_create_conversation(
            db,
            project_id="default",
            conversation_id="conv-1",
            requested_model="gemini-helium",
            provider_key="gemini",
        )
        assert conv.conversation_id == "conv-1"
        assert conv.state == "open"

        # Same id returns the existing row.
        conv2 = await get_or_create_conversation(
            db, project_id="default", conversation_id="conv-1"
        )
        assert conv2.id == conv.id

        turn = await get_or_create_turn(
            db,
            project_id="default",
            conversation_id="conv-1",
            turn_id="turn-1",
            requested_model="gemini-helium",
            provider_key="gemini",
            affinity_mode=AFFINITY_STICKY,
        )
        assert turn.turn_id == "turn-1"
        assert turn.affinity_mode == AFFINITY_STICKY
        assert turn.state == "pending"

        fetched = await get_conversation(db, "default", "conv-1")
        assert fetched is not None and fetched.last_turn_id == "turn-1"

        fetched_turn = await get_turn(db, "default", "turn-1")
        assert fetched_turn is not None and fetched_turn.turn_id == "turn-1"

        # Idempotent re-get of the same turn.
        turn2 = await get_or_create_turn(
            db,
            project_id="default",
            conversation_id="conv-1",
            turn_id="turn-1",
        )
        assert turn2.id == turn.id


@pytest.mark.asyncio
async def test_sticky_affinity_prefers_turn_credential():
    key1_id, key2_id, model_id = await _seed()
    async with AsyncSessionLocal() as db:
        await _set_quota(
            db, "gemini", key1_id, model_id, rpm_limit=10, rpd_limit=100, tpm_limit=10000
        )
        await _set_quota(
            db, "gemini", key2_id, model_id, rpm_limit=10, rpd_limit=100, tpm_limit=10000
        )

        _conv = await get_or_create_conversation(
            db,
            project_id="default",
            conversation_id="conv-aff",
            requested_model="gemini-helium",
        )
        turn = await get_or_create_turn(
            db,
            project_id="default",
            conversation_id="conv-aff",
            turn_id="turn-aff",
            requested_model="gemini-helium",
            provider_key="gemini",
            affinity_mode=AFFINITY_STICKY,
            affinity_credential_id=key1_id,
        )

        # First selection honors the affinitized credential.
        sel = await select_affinity_credential(
            db,
            project_id="default",
            turn=turn,
            provider_key="gemini",
            model_id=model_id,
            estimated_tokens=100,
        )
        assert sel.credential is not None
        assert sel.credential.id == key1_id
        assert sel.affinity_used is True
        assert sel.failover is False

        # Excluding the affinitized credential falls back to the pool (key2).
        sel2 = await select_affinity_credential(
            db,
            project_id="default",
            turn=turn,
            provider_key="gemini",
            model_id=model_id,
            exclude={key1_id},
            estimated_tokens=100,
        )
        assert sel2.credential is not None
        assert sel2.credential.id == key2_id
        assert sel2.affinity_used is False
        assert sel2.failover is True


@pytest.mark.asyncio
async def test_quota_exhaustion_triggers_failover():
    key1_id, key2_id, model_id = await _seed()
    async with AsyncSessionLocal() as db:
        await _set_quota(db, "gemini", key1_id, model_id, rpm_limit=100, rpd_limit=1, tpm_limit=10000)
        await _set_quota(db, "gemini", key2_id, model_id, rpm_limit=100, rpd_limit=100, tpm_limit=10000)

        _conv = await get_or_create_conversation(
            db,
            project_id="default",
            conversation_id="conv-fail",
            requested_model="gemini-helium",
        )
        turn = await get_or_create_turn(
            db,
            project_id="default",
            conversation_id="conv-fail",
            turn_id="turn-fail",
            requested_model="gemini-helium",
            provider_key="gemini",
            affinity_mode=AFFINITY_STICKY,
            affinity_credential_id=key1_id,
        )

        # Consume key1's single successful RPD (the only rotation trigger).
        ok, _ = await limits.reserve_quota(db, key1_id, model_id, estimated_tokens=10)
        assert ok is True

        # Affinity (key1) has exhausted its daily budget -> fail over to key2.
        sel = await select_affinity_credential(
            db,
            project_id="default",
            turn=turn,
            provider_key="gemini",
            model_id=model_id,
            estimated_tokens=10,
        )
        assert sel.credential is not None
        assert sel.credential.id == key2_id
        assert sel.failover is True
        assert sel.reason == "selected"


@pytest.mark.asyncio
async def test_generation_and_tool_ledger_states():
    key1_id, _key2_id, model_id = await _seed()
    async with AsyncSessionLocal() as db:
        _conv = await get_or_create_conversation(
            db,
            project_id="default",
            conversation_id="conv-ledger",
            requested_model="gemini-helium",
        )
        _turn = await get_or_create_turn(
            db,
            project_id="default",
            conversation_id="conv-ledger",
            turn_id="turn-ledger",
            requested_model="gemini-helium",
            provider_key="gemini",
        )

        gen = await create_generation(
            db,
            project_id="default",
            conversation_id="conv-ledger",
            turn_id="turn-ledger",
            requested_model="gemini-helium",
            provider_key="gemini",
            credential_id=key1_id,
            model_id=model_id,
            estimated_tokens=50,
        )
        assert gen.state == "reserved"
        assert gen.input_tokens_est == 50

        await set_generation_state(
            db, "default", gen.generation_id, state="streaming", delivered_chars=120
        )

        # Record a tool call (PENDING) then transition through executing to completed.
        entry = await record_tool_call(
            db,
            project_id="default",
            conversation_id="conv-ledger",
            turn_id="turn-ledger",
            generation_id=gen.generation_id,
            tool_call_id="call_1",
            tool_name="web_search",
        )
        assert entry.execution_status == "pending"
        assert entry.tool_call_id == "call_1"

        await set_tool_status(db, "default", "turn-ledger", "call_1", status="executing")
        entry = await get_tool_ledger_by_call(db, "default", "turn-ledger", "call_1")
        assert entry.execution_status == "executing"

        await set_tool_status(
            db, "default", "turn-ledger", "call_1", status="completed", result_reference="ref-1"
        )
        entry = await get_tool_ledger_by_call(db, "default", "turn-ledger", "call_1")
        assert entry.execution_status == "completed"
        assert entry.result_reference == "ref-1"

        # Duplicate (turn_id, tool_call_id) is idempotent.
        dup = await record_tool_call(
            db,
            project_id="default",
            conversation_id="conv-ledger",
            turn_id="turn-ledger",
            generation_id=gen.generation_id,
            tool_call_id="call_1",
            tool_name="web_search",
        )
        assert dup.id == entry.id

        ledger = await list_tool_ledger(db, "default", "turn-ledger")
        assert len(ledger) == 1


@pytest.mark.asyncio
async def test_routing_event_recorded():
    async with AsyncSessionLocal() as db:
        await record_routing_event(
            db,
            project_id="default",
            event_type="failover",
            category="quota_exhausted",
            detail="key1 exhausted, moved to key2",
            conversation_id="conv-1",
            turn_id="turn-1",
            credential_id="cred-1",
            model_id="model-1",
        )

        stmt = select(AIRoutingEvent).where(AIRoutingEvent.event_type == "failover")
        rows = list((await db.scalars(stmt)).all())
        assert len(rows) >= 1
        assert rows[0].category == "quota_exhausted"
        assert rows[0].detail == "key1 exhausted, moved to key2"
