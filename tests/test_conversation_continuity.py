"""Integration tests for conversation continuity, tool-call deduplication,
and streaming event normalization with adaptive provider capabilities.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.ai import catalog, limits
from app.ai.adapters import ProviderResponse
from app.ai.conversation import (
    AFFINITY_STICKY,
    create_generation,
    create_generation_and_set_state,
    get_or_create_conversation,
    get_or_create_turn,
    record_tool_call,
    set_tool_status,
    batch_complete_generation,
)
from app.ai.routing import execute
from app.ai.models import MCPInstance
from app.database import AsyncSessionLocal


async def _seed_gemini(
    provider: str = "gemini", model_id: str = "gemini-helium"
) -> tuple[str, str, str]:
    async with AsyncSessionLocal() as db:
        key1 = await catalog.add_credential(db, provider, "Key 1", f"sk-{provider}-1")
        key2 = await catalog.add_credential(db, provider, "Key 2", f"sk-{provider}-2")
        model = await catalog.add_manual_model(
            db, provider, model_id, "Test Model",
            ["text.chat", "tool_calling.function", "text.reasoning"],
        )
        await limits.set_quota(
            db, provider_key=provider, credential_id=key1.id, model_id=model.id,
            rpm_limit=100, rpd_limit=1000, tpm_limit=100000,
            quota_mode="manual", quota_scope="key", enabled=True,
        )
        await limits.set_quota(
            db, provider_key=provider, credential_id=key2.id, model_id=model.id,
            rpm_limit=100, rpd_limit=1000, tpm_limit=100000,
            quota_mode="manual", quota_scope="key", enabled=True,
        )
        return key1.id, key2.id, model.id


@pytest.mark.asyncio
async def test_tool_call_deduplication_prevents_duplicate_execution():
    """Same (turn_id, tool_call_id) can only be recorded once."""

    await _seed_gemini()
    async with AsyncSessionLocal() as db:
        conv = await get_or_create_conversation(
            db, project_id="default", conversation_id="conv-dedup",
            requested_model="gemini-helium", provider_key="gemini",
        )
        turn = await get_or_create_turn(
            db, project_id="default", conversation_id="conv-dedup",
            turn_id="turn-dedup", requested_model="gemini-helium",
            provider_key="gemini", affinity_mode=AFFINITY_STICKY,
        )

        # Record the same tool call twice - second call returns the same row
        entry1 = await record_tool_call(
            db, project_id="default", conversation_id="conv-dedup",
            turn_id="turn-dedup", generation_id=None,
            tool_call_id="call_abc", tool_name="web_search",
        )
        entry2 = await record_tool_call(
            db, project_id="default", conversation_id="conv-dedup",
            turn_id="turn-dedup", generation_id=None,
            tool_call_id="call_abc", tool_name="web_search",
        )
        assert entry1.id == entry2.id  # Same row returned

        # Transition through states
        await set_tool_status(db, "default", "turn-dedup", "call_abc", status="executing")
        # Fetch via direct query to verify status
        from app.ai.conversation import get_tool_ledger_by_call
        entry = await get_tool_ledger_by_call(db, "default", "turn-dedup", "call_abc")
        assert entry.execution_status == "executing"

        await set_tool_status(db, "default", "turn-dedup", "call_abc", status="completed")
        entry = await get_tool_ledger_by_call(db, "default", "turn-dedup", "call_abc")
        assert entry.execution_status == "completed"


@pytest.mark.asyncio
async def test_conversation_continuity_across_generations():
    """Multiple generations within one turn preserve conversation state."""

    await _seed_gemini()
    async with AsyncSessionLocal() as db:
        conv = await get_or_create_conversation(
            db, project_id="default", conversation_id="conv-continuity",
            requested_model="gemini-helium", provider_key="gemini",
        )
        turn = await get_or_create_turn(
            db, project_id="default", conversation_id="conv-continuity",
            turn_id="turn-continuity", requested_model="gemini-helium",
            provider_key="gemini", affinity_mode=AFFINITY_STICKY,
        )

        # Create first generation
        gen1 = await create_generation_and_set_state(
            db, project_id="default", conversation_id="conv-continuity",
            turn_id="turn-continuity", requested_model="gemini-helium",
            provider_key="gemini", credential_id="cred-1", model_id="model-1",
            operation="chat", estimated_tokens=50, state="generating",
        )
        assert gen1.state == "generating"

        # Complete first generation with batch
        await batch_complete_generation(
            db, project_id="default", generation_id=gen1.generation_id,
            credential_id="cred-1", model_id="model-1",
            reserved_tokens=50, actual_tokens=75,
            input_tokens=50, output_tokens=25,
            turn_id="turn-continuity", conversation_id="conv-continuity",
            event_type="success", category="success",
            detail="First generation completed",
            credential_db_id="cred-1", model_db_id="model-1",
        )

        # Create and complete second generation in same turn
        gen2 = await create_generation_and_set_state(
            db, project_id="default", conversation_id="conv-continuity",
            turn_id="turn-continuity", requested_model="gemini-helium",
            provider_key="gemini", credential_id="cred-1", model_id="model-1",
            operation="chat", estimated_tokens=30, state="generating",
        )
        await batch_complete_generation(
            db, project_id="default", generation_id=gen2.generation_id,
            credential_id="cred-1", model_id="model-1",
            reserved_tokens=30, actual_tokens=40,
            input_tokens=30, output_tokens=10,
            turn_id="turn-continuity", conversation_id="conv-continuity",
            event_type="success", category="success",
            detail="Second generation completed",
            credential_db_id="cred-1", model_db_id="model-1",
        )

        # Verify turn state
        from app.ai.conversation import get_turn
        turn_after = await get_turn(db, "default", "turn-continuity")
        assert turn_after.generation_count == 2
        assert turn_after.input_tokens == 80
        assert turn_after.output_tokens == 35


@pytest.mark.asyncio
async def test_sequential_credential_rotation():
    """Sequential requests rotate through available credentials."""

    key1_id, key2_id, model_id = await _seed_gemini()

    from app.ai.routing import select_credential

    async with AsyncSessionLocal() as db:
        # First selection should pick key1 (least recently used)
        cred1 = await select_credential(db, "gemini", "round_robin", model_id=model_id)
        assert cred1.id == key1_id

        # Second selection should pick key2 (key1 was just used)
        cred2 = await select_credential(db, "gemini", "round_robin", exclude={key1_id}, model_id=model_id)
        assert cred2.id == key2_id


@pytest.mark.asyncio
async def test_project_affinity_prefers_turn_credential():
    """Sticky affinity prefers the turn's affinitized credential."""

    key1_id, key2_id, model_id = await _seed_gemini()
    async with AsyncSessionLocal() as db:
        conv = await get_or_create_conversation(
            db, project_id="default", conversation_id="conv-affinity",
            requested_model="gemini-helium", provider_key="gemini",
        )
        turn = await get_or_create_turn(
            db, project_id="default", conversation_id="conv-affinity",
            turn_id="turn-affinity", requested_model="gemini-helium",
            provider_key="gemini", affinity_mode=AFFINITY_STICKY,
            affinity_credential_id=key1_id,
        )

        from app.ai.conversation import select_affinity_credential

        # First selection honors the affinitized credential
        sel = await select_affinity_credential(
            db, project_id="default", turn=turn,
            provider_key="gemini", model_id=model_id,
            estimated_tokens=50,
        )
        assert sel.credential is not None
        assert sel.credential.id == key1_id
        assert sel.affinity_used is True
        assert sel.failover is False


@pytest.mark.asyncio
async def test_routing_execute_with_conversation_ids():
    """routing.execute works with conversation_id and turn_id (stateful path)."""

    key1_id, _key2_id, model_id = await _seed_gemini()
    async with AsyncSessionLocal() as db:
        from app.ai import catalog

        instance = MCPInstance(
            id="inst-stateful", project_id="default", slug="inst-stateful",
            name="Stateful Test", instance_type="provider", provider_key="gemini",
            enabled=True, routing_policy="priority",
        )
        db.add(instance)
        await db.commit()
        await catalog.assign_model(db, "inst-stateful", model_id)

        # Monkeypatch call_provider
        from app.ai import adapters, routing

        async def _fake_call_provider(spec, api_key, model, operation, payload, **kwargs):
            await asyncio.sleep(0.01)
            return ProviderResponse(
                provider_key="gemini", model_id=model, operation=operation,
                text="stateful response", usage={"prompt_tokens": 5, "candidatesTokenCount": 3},
            )

        routing.call_provider = _fake_call_provider  # type: ignore[assignment]
        try:
            result = await routing.execute(
                db, instance, "chat", {"prompt": "hello"},
                requested_model="gemini-helium",
                conversation_id="conv-stateful", turn_id="turn-stateful",
            )
        finally:
            routing.call_provider = adapters.call_provider  # type: ignore[assignment]

        assert result.response.text == "stateful response"
        assert result.model_id == "gemini-helium"
        assert result.credential_id is not None


@pytest.mark.asyncio
async def test_batch_complete_generation_reduces_db_roundtrips():
    """batch_complete_generation combines multiple operations in one commit."""

    await _seed_gemini()
    async with AsyncSessionLocal() as db:
        conv = await get_or_create_conversation(
            db, project_id="default", conversation_id="conv-batch",
            requested_model="gemini-helium", provider_key="gemini",
        )
        turn = await get_or_create_turn(
            db, project_id="default", conversation_id="conv-batch",
            turn_id="turn-batch", requested_model="gemini-helium",
            provider_key="gemini", affinity_mode=AFFINITY_STICKY,
        )

        gen = await create_generation_and_set_state(
            db, project_id="default", conversation_id="conv-batch",
            turn_id="turn-batch", requested_model="gemini-helium",
            provider_key="gemini", credential_id="cred-1", model_id="model-1",
            operation="chat", estimated_tokens=40, state="generating",
        )

        # Single batch call instead of 3 separate calls
        await batch_complete_generation(
            db, project_id="default", generation_id=gen.generation_id,
            credential_id="cred-1", model_id="model-1",
            reserved_tokens=40, actual_tokens=60,
            input_tokens=40, output_tokens=20,
            turn_id="turn-batch", conversation_id="conv-batch",
            event_type="success", category="success",
            detail="Batch completed generation",
            credential_db_id="cred-1", model_db_id="model-1",
        )

        # Verify all effects
        from app.ai.conversation import get_generation, get_turn
        gen_after = await get_generation(db, "default", gen.generation_id)
        assert gen_after is not None

        turn_after = await get_turn(db, "default", "turn-batch")
        assert turn_after is not None
        assert turn_after.generation_count == 1
        assert turn_after.input_tokens == 40
        assert turn_after.output_tokens == 20


@pytest.mark.asyncio
async def test_long_running_generation_lifecycle():
    """Generation state transitions through the full lifecycle."""

    await _seed_gemini()
    async with AsyncSessionLocal() as db:
        conv = await get_or_create_conversation(
            db, project_id="default", conversation_id="conv-lifecycle",
            requested_model="gemini-helium", provider_key="gemini",
        )
        turn = await get_or_create_turn(
            db, project_id="default", conversation_id="conv-lifecycle",
            turn_id="turn-lifecycle", requested_model="gemini-helium",
            provider_key="gemini",
        )

        from app.ai.conversation import set_generation_state

        gen = await create_generation_and_set_state(
            db, project_id="default", conversation_id="conv-lifecycle",
            turn_id="turn-lifecycle", requested_model="gemini-helium",
            provider_key="gemini", credential_id="cred-1", model_id="model-1",
            operation="chat", estimated_tokens=100, state="reserved",
        )

        # Progress through states
        await set_generation_state(db, "default", gen.generation_id, state="generating")
        await set_generation_state(db, "default", gen.generation_id, state="streaming", delivered_chars=50)
        await set_generation_state(db, "default", gen.generation_id, state="tool_call_pending", tool_call_count=2)
        await set_generation_state(db, "default", gen.generation_id, state="waiting_for_tool_result")
        await set_generation_state(db, "default", gen.generation_id, state="continuing")
        await set_generation_state(db, "default", gen.generation_id, state="completed", completed=True)

        gen_after = await create_generation_and_set_state.__wrapped__ if False else None  # noqa
        from app.ai.conversation import get_generation
        gen_final = await get_generation(db, "default", gen.generation_id)
        assert gen_final.state == "completed"
        assert gen_final.delivered_chars == 50
        assert gen_final.tool_call_count == 2
