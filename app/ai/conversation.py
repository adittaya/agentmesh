"""Stateful conversation routing and quota-aware load balancing.

Layers on top of :mod:`app.ai.limits` (quota reservation/reconciliation) and
:mod:`app.ai.routing` (credential selection/failover) without replacing them.

Three identifiers are tracked for every client conversation:

* ``conversation_id`` — the entire conversation (stable client-visible id).
* ``turn_id`` — one logical user task, including its full tool-call cycle.
* ``generation_id`` — one individual provider generation request.

Project/credential affinity is a *preference* (sticky routing), never a hard
restriction: quota eligibility and provider health always take priority, and a
failed generation fails over to another eligible project while preserving
conversation and tool-call continuity.

Nothing here writes image bytes or other large media to the database; media is
forwarded strictly in memory by the provider adapters.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import limits, routing
from app.ai.models import (
    AIConversation,
    AIConversationTurn,
    AIGeneration,
    AIProviderCredential,
    AIRoutingEvent,
    AIToolExecutionLedger,
)
from app.models import new_uuid, utcnow

# ── Generation lifecycle states ───────────────────────────────────────────────
GENERATION_PENDING = "pending"
GENERATION_RESERVED = "reserved"
GENERATION_GENERATING = "generating"
GENERATION_STREAMING = "streaming"
GENERATION_TOOL_CALL_PENDING = "tool_call_pending"
GENERATION_WAITING_FOR_TOOL_RESULT = "waiting_for_tool_result"
GENERATION_CONTINUING = "continuing"
GENERATION_COMPLETED = "completed"
GENERATION_FAILED = "failed"
GENERATION_INTERRUPTED = "interrupted"

GENERATION_STATES = frozenset({
    GENERATION_PENDING, GENERATION_RESERVED, GENERATION_GENERATING,
    GENERATION_STREAMING, GENERATION_TOOL_CALL_PENDING,
    GENERATION_WAITING_FOR_TOOL_RESULT, GENERATION_CONTINUING,
    GENERATION_COMPLETED, GENERATION_FAILED, GENERATION_INTERRUPTED,
})

# ── Tool ledger states ────────────────────────────────────────────────────────
LEDGER_PENDING = "pending"
LEDGER_EXECUTING = "executing"
LEDGER_COMPLETED = "completed"
LEDGER_FAILED = "failed"
LEDGER_UNKNOWN = "unknown"

LEDGER_STATES = frozenset({
    LEDGER_PENDING, LEDGER_EXECUTING, LEDGER_COMPLETED, LEDGER_FAILED, LEDGER_UNKNOWN,
})

# ── Turn / affinity modes ─────────────────────────────────────────────────────
AFFINITY_STICKY = "sticky"
AFFINITY_FLOATING = "floating"
AFFINITY_MANUAL = "manual"
AFFINITY_MODES = frozenset({AFFINITY_STICKY, AFFINITY_FLOATING, AFFINITY_MANUAL})

# ── Turn states ───────────────────────────────────────────────────────────────
TURN_PENDING = "pending"
TURN_CONTINUING = "continuing"
TURN_COMPLETED = "completed"
TURN_INTERRUPTED = "interrupted"
TURN_FAILED = "failed"

# ── Routing event types ───────────────────────────────────────────────────────
EVENT_SELECTION = "selection"
EVENT_FAILOVER = "failover"
EVENT_COOLDOWN = "cooldown"
EVENT_QUOTA_EXHAUSTED = "quota_exhausted"
EVENT_RETRY = "retry"
EVENT_SUCCESS = "success"

DEFAULT_AFFINITY_TTL_SECONDS = 30 * 60  # affinity survives 30 minutes of inactivity


def _conversation_id() -> str:
    return f"conv_{uuid4().hex}"


def _turn_id() -> str:
    return f"turn_{uuid4().hex}"


def _generation_id() -> str:
    return f"gen_{uuid4().hex}"


@dataclass
class GenerationContext:
    """Everything needed to dispatch one generation within a turn."""

    conversation_id: str
    turn_id: str
    generation_id: str
    project_id: str
    requested_model: str
    provider_key: str
    operation: str = "chat"
    estimated_tokens: int = 0


@dataclass
class TurnSelection:
    """Result of selecting a serving project/credential for a turn."""

    credential: AIProviderCredential | None
    model_id: str
    affinity_used: bool
    failover: bool
    reason: str


async def _lock_row(db: AsyncSession, table: Any, row_id: str) -> Any:
    """Fetch one row for update (Postgres) or plain (SQLite serializes writers)."""
    stmt = select(table).where(table.id == row_id)
    try:
        dialect = db.get_bind().dialect.name
    except Exception:
        dialect = ""
    if dialect in {"postgresql", "postgres"}:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


# ── Conversation ──────────────────────────────────────────────────────────────

async def get_or_create_conversation(
    db: AsyncSession,
    *,
    project_id: str,
    conversation_id: str | None = None,
    requested_model: str = "",
    provider_key: str = "",
    title: str = "",
) -> AIConversation:
    """Return the conversation for ``conversation_id``, creating it if needed.

    The client-facing ``conversation_id`` is stable: OpenCode addresses the same
    model id throughout, and the backend only changes the serving project under
    the hood.
    """

    conversation_id = conversation_id or _conversation_id()
    stmt = select(AIConversation).where(
        AIConversation.project_id == project_id,
        AIConversation.conversation_id == conversation_id,
    )
    row = await db.scalar(stmt)
    if row is not None:
        if requested_model:
            row.requested_model = requested_model
        if provider_key:
            row.provider_key = provider_key
        row.updated_at = utcnow()
        await db.commit()
        return row

    row = AIConversation(
        id=new_uuid(),
        conversation_id=conversation_id,
        project_id=project_id,
        requested_model=requested_model,
        provider_key=provider_key,
        title=title or f"Conversation {conversation_id[:8]}",
        state="open",
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def get_conversation(
    db: AsyncSession, project_id: str, conversation_id: str
) -> AIConversation | None:
    stmt = select(AIConversation).where(
        AIConversation.project_id == project_id,
        AIConversation.conversation_id == conversation_id,
    )
    return await db.scalar(stmt)


# ── Turn ──────────────────────────────────────────────────────────────────────

async def get_or_create_turn(
    db: AsyncSession,
    *,
    project_id: str,
    conversation_id: str,
    turn_id: str | None = None,
    requested_model: str = "",
    provider_key: str = "",
    affinity_mode: str = AFFINITY_STICKY,
    affinity_credential_id: str | None = None,
) -> AIConversationTurn:
    """Return the turn for ``turn_id``, creating it within its conversation.

    Sticky affinity defaults on: all generations in the turn prefer the same
    serving project unless quota or health forces a switch.
    """

    conversation = await get_or_create_conversation(
        db,
        project_id=project_id,
        conversation_id=conversation_id,
        requested_model=requested_model,
        provider_key=provider_key,
    )

    turn_id = turn_id or _turn_id()
    stmt = select(AIConversationTurn).where(
        AIConversationTurn.project_id == project_id,
        AIConversationTurn.turn_id == turn_id,
    )
    row = await db.scalar(stmt)
    if row is not None:
        row.updated_at = utcnow()
        if requested_model and not row.served_model_id:
            row.served_model_id = requested_model
        if provider_key:
            row.provider_key = provider_key
        if affinity_credential_id:
            row.affinity_credential_id = affinity_credential_id
        await db.commit()
        return row

    if affinity_mode not in AFFINITY_MODES:
        affinity_mode = AFFINITY_STICKY
    row = AIConversationTurn(
        id=new_uuid(),
        turn_id=turn_id,
        conversation_id=conversation_id,
        project_id=project_id,
        requested_model=requested_model,
        served_model_id=requested_model or None,
        provider_key=provider_key,
        affinity_mode=affinity_mode,
        affinity_credential_id=affinity_credential_id,
        state=TURN_PENDING,
        provider_metadata_json="{}",
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)

    conversation.last_turn_id = turn_id
    conversation.updated_at = utcnow()
    await db.commit()
    return row


async def get_turn(db: AsyncSession, project_id: str, turn_id: str) -> AIConversationTurn | None:
    stmt = select(AIConversationTurn).where(
        AIConversationTurn.project_id == project_id,
        AIConversationTurn.turn_id == turn_id,
    )
    return await db.scalar(stmt)


async def complete_turn(
    db: AsyncSession, project_id: str, turn_id: str, state: str = TURN_COMPLETED
) -> None:
    """Mark a turn done and release its project affinity."""
    row = await get_turn(db, project_id, turn_id)
    if row is None:
        return
    row.state = state
    row.completed_at = utcnow()
    row.updated_at = utcnow()
    # Release affinity after the logical turn completes (preference, not lock).
    row.affinity_credential_id = None
    await db.commit()


# ── Generation ────────────────────────────────────────────────────────────────

async def create_generation(
    db: AsyncSession,
    *,
    project_id: str,
    conversation_id: str,
    turn_id: str,
    generation_id: str | None = None,
    requested_model: str = "",
    provider_key: str = "",
    credential_id: str | None = None,
    model_id: str | None = None,
    operation: str = "chat",
    estimated_tokens: int = 0,
) -> AIGeneration:
    """Create one generation row in the RESERVED state, ready for dispatch."""

    generation_id = generation_id or _generation_id()
    row = AIGeneration(
        id=new_uuid(),
        generation_id=generation_id,
        turn_id=turn_id,
        conversation_id=conversation_id,
        project_id=project_id,
        credential_id=credential_id,
        model_id=model_id,
        requested_model=requested_model,
        provider_key=provider_key,
        operation=operation,
        state=GENERATION_RESERVED,
        input_tokens_est=max(0, int(estimated_tokens or 0)),
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def get_generation(
    db: AsyncSession, project_id: str, generation_id: str
) -> AIGeneration | None:
    stmt = select(AIGeneration).where(
        AIGeneration.project_id == project_id,
        AIGeneration.generation_id == generation_id,
    )
    return await db.scalar(stmt)


async def set_generation_state(
    db: AsyncSession,
    project_id: str,
    generation_id: str,
    *,
    state: str,
    provider_request_id: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    delivered_chars: int | None = None,
    tool_call_count: int | None = None,
    interrupted: bool | None = None,
    retry_count: int | None = None,
    completed: bool = False,
) -> AIGeneration | None:
    """Update generation lifecycle state and telemetry."""

    row = await get_generation(db, project_id, generation_id)
    if row is None:
        return None
    if state not in GENERATION_STATES:
        raise ValueError(f"Unknown generation state: {state}")
    row.state = state
    if provider_request_id is not None:
        row.provider_request_id = provider_request_id
    if input_tokens is not None:
        row.input_tokens = max(0, int(input_tokens))
    if output_tokens is not None:
        row.output_tokens = max(0, int(output_tokens))
    if delivered_chars is not None:
        row.delivered_chars = max(0, int(delivered_chars))
    if tool_call_count is not None:
        row.tool_call_count = max(0, int(tool_call_count))
    if interrupted is not None:
        row.interrupted = bool(interrupted)
    if retry_count is not None:
        row.retry_count = max(0, int(retry_count))
    if completed:
        row.completed_at = utcnow()
        row.state = GENERATION_COMPLETED
    row.updated_at = utcnow()
    await db.commit()
    return row


async def reconcile_generation(
    db: AsyncSession,
    *,
    project_id: str,
    generation_id: str,
    credential_id: str,
    model_id: str,
    reserved_tokens: int = 0,
    actual_tokens: int | None = None,
    release_concurrency: bool = True,
    response_headers: dict[str, str] | None = None,
    succeeded: bool = True,
    rate_limited: bool = False,
) -> None:
    """Release a generation's quota reservation and reconcile actual usage.

    Mirrors :func:`app.ai.limits.reconcile_quota` but is keyed by generation so
    streaming interruptions can release only the in-flight reservation without
    touching completed generations.
    """

    await limits.reconcile_quota(
        db,
        credential_id,
        model_id,
        reserved_tokens=max(0, int(reserved_tokens or 0)),
        actual_tokens=actual_tokens,
        release_concurrency=release_concurrency,
        response_headers=response_headers,
        succeeded=succeeded,
        rate_limited=rate_limited,
    )
    row = await get_generation(db, project_id, generation_id)
    if row is None:
        return
    if actual_tokens is not None:
        # Split the reported total into input/output heuristically when the
        # provider only reports a total; prefer explicit fields where present.
        if response_headers is not None and isinstance(response_headers, dict):
            pass  # caller may set input_tokens/output_tokens via set_generation_state
        row.output_tokens = max(0, row.output_tokens)
    row.updated_at = utcnow()
    await db.commit()


async def batch_complete_generation(
    db: AsyncSession,
    *,
    project_id: str,
    generation_id: str,
    credential_id: str,
    model_id: str,
    reserved_tokens: int = 0,
    actual_tokens: int | None = None,
    release_concurrency: bool = True,
    response_headers: dict[str, str] | None = None,
    succeeded: bool = True,
    rate_limited: bool = False,
    input_tokens: int = 0,
    output_tokens: int = 0,
    turn_id: str | None = None,
    conversation_id: str | None = None,
    event_type: str = "success",
    category: str = "success",
    detail: str = "",
    credential_db_id: str | None = None,
    model_db_id: str | None = None,
) -> None:
    """Complete a generation in a single DB transaction.

    Combines reconcile_generation + record_turn_tokens + record_routing_event
    into one commit, reducing DB round-trips from 3 to 1. Called after a
    successful generation to release quota, accumulate turn telemetry, and
    record the routing event atomically.
    """

    # Release quota + reconcile generation state.
    await limits.reconcile_quota(
        db,
        credential_id,
        model_id,
        reserved_tokens=max(0, int(reserved_tokens or 0)),
        actual_tokens=actual_tokens,
        release_concurrency=release_concurrency,
        response_headers=response_headers,
        succeeded=succeeded,
        rate_limited=rate_limited,
    )
    gen = await get_generation(db, project_id, generation_id)
    if gen is not None:
        if actual_tokens is not None:
            gen.output_tokens = max(0, gen.output_tokens)
        gen.updated_at = utcnow()

    # Accumulate turn tokens.
    if turn_id:
        turn = await get_turn(db, project_id, turn_id)
        if turn is not None:
            turn.input_tokens = max(0, turn.input_tokens + max(0, int(input_tokens)))
            turn.output_tokens = max(0, turn.output_tokens + max(0, int(output_tokens)))
            turn.generation_count = max(0, turn.generation_count) + 1
            turn.updated_at = utcnow()

    # Record routing event.
    if conversation_id or turn_id:
        db.add(
            AIRoutingEvent(
                id=new_uuid(),
                turn_id=turn_id,
                conversation_id=conversation_id,
                project_id=project_id,
                credential_id=credential_db_id,
                model_id=model_db_id,
                event_type=event_type,
                category=category,
                detail=detail[:2000],
            )
        )

    await db.commit()


async def create_generation_and_set_state(
    db: AsyncSession,
    *,
    project_id: str,
    conversation_id: str,
    turn_id: str,
    generation_id: str | None = None,
    requested_model: str = "",
    provider_key: str = "",
    credential_id: str | None = None,
    model_id: str | None = None,
    operation: str = "chat",
    estimated_tokens: int = 0,
    state: str = GENERATION_GENERATING,
) -> AIGeneration:
    """Create a generation row and set its state in one transaction.

    Reduces DB round-trips from 2 to 1. Called when dispatching a generation
    to a credential.
    """

    generation_id = generation_id or _generation_id()
    row = AIGeneration(
        id=new_uuid(),
        generation_id=generation_id,
        turn_id=turn_id,
        conversation_id=conversation_id,
        project_id=project_id,
        credential_id=credential_id,
        model_id=model_id,
        requested_model=requested_model,
        provider_key=provider_key,
        operation=operation,
        state=state,
        input_tokens_est=max(0, int(estimated_tokens or 0)),
    )
    db.add(row)
    await db.flush()
    await db.refresh(row)
    await db.commit()
    return row

async def record_tool_call(
    db: AsyncSession,
    *,
    project_id: str,
    conversation_id: str,
    turn_id: str,
    generation_id: str | None,
    tool_call_id: str,
    tool_name: str,
    idempotency_key: str | None = None,
) -> AIToolExecutionLedger:
    """Record one tool call intent (PENDING). OpenCode executes the tool itself.

    A unique (turn_id, tool_call_id) constraint plus the optional idempotency
    key prevent accidental duplicate execution of side-effecting tools.
    """

    existing = await get_tool_ledger_by_call(db, project_id, turn_id, tool_call_id)
    if existing is not None:
        return existing

    row = AIToolExecutionLedger(
        id=new_uuid(),
        turn_id=turn_id,
        generation_id=generation_id,
        conversation_id=conversation_id,
        project_id=project_id,
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        execution_status=LEDGER_PENDING,
        idempotency_key=idempotency_key,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def get_tool_ledger_by_call(
    db: AsyncSession, project_id: str, turn_id: str, tool_call_id: str
) -> AIToolExecutionLedger | None:
    stmt = select(AIToolExecutionLedger).where(
        AIToolExecutionLedger.project_id == project_id,
        AIToolExecutionLedger.turn_id == turn_id,
        AIToolExecutionLedger.tool_call_id == tool_call_id,
    )
    return await db.scalar(stmt)


async def set_tool_status(
    db: AsyncSession,
    project_id: str,
    turn_id: str,
    tool_call_id: str,
    *,
    status: str,
    result_reference: str | None = None,
    generation_id: str | None = None,
) -> AIToolExecutionLedger | None:
    """Transition one ledger entry through PENDING -> EXECUTING -> COMPLETED/FAILED/UNKNOWN."""

    if status not in LEDGER_STATES:
        raise ValueError(f"Unknown ledger status: {status}")
    row = await get_tool_ledger_by_call(db, project_id, turn_id, tool_call_id)
    if row is None:
        return None
    row.execution_status = status
    if result_reference is not None:
        row.result_reference = result_reference
    if generation_id is not None:
        row.generation_id = generation_id
    if status in {LEDGER_COMPLETED, LEDGER_FAILED, LEDGER_UNKNOWN}:
        row.completed_at = utcnow()
    row.updated_at = utcnow()
    await db.commit()
    return row


async def list_tool_ledger(
    db: AsyncSession, project_id: str, turn_id: str
) -> list[AIToolExecutionLedger]:
    stmt = (
        select(AIToolExecutionLedger)
        .where(
            AIToolExecutionLedger.project_id == project_id,
            AIToolExecutionLedger.turn_id == turn_id,
        )
        .order_by(AIToolExecutionLedger.created_at)
    )
    return list((await db.scalars(stmt)).all())


async def list_tool_ledger_for_turns(
    db: AsyncSession, project_id: str, turn_ids: list[str]
) -> dict[str, list[AIToolExecutionLedger]]:
    """Batch-fetch ledger rows for many turns (avoids per-turn N+1 queries)."""

    grouped: dict[str, list[AIToolExecutionLedger]] = {turn_id: [] for turn_id in turn_ids}
    if not turn_ids:
        return grouped
    stmt = (
        select(AIToolExecutionLedger)
        .where(
            AIToolExecutionLedger.project_id == project_id,
            AIToolExecutionLedger.turn_id.in_(turn_ids),
        )
        .order_by(AIToolExecutionLedger.created_at)
    )
    for row in (await db.scalars(stmt)).all():
        grouped.setdefault(row.turn_id, []).append(row)
    return grouped


# ── Routing events (dashboard observability) ──────────────────────────────────

async def record_routing_event(
    db: AsyncSession,
    *,
    project_id: str,
    event_type: str,
    category: str = "",
    detail: str = "",
    turn_id: str | None = None,
    conversation_id: str | None = None,
    credential_id: str | None = None,
    model_id: str | None = None,
) -> None:
    """Record one routing/failover/quota decision for dashboard visibility."""

    row = AIRoutingEvent(
        id=new_uuid(),
        turn_id=turn_id,
        conversation_id=conversation_id,
        project_id=project_id,
        credential_id=credential_id,
        model_id=model_id,
        event_type=event_type,
        category=category,
        detail=detail[:2000],
    )
    db.add(row)
    await db.commit()


# ── Sticky project / credential affinity ──────────────────────────────────────

async def select_affinity_credential(
    db: AsyncSession,
    *,
    project_id: str,
    turn: AIConversationTurn,
    provider_key: str,
    model_id: str,
    exclude: set[str] | None = None,
    estimated_tokens: int = 0,
    rotation: str = "round_robin",
    provider_project_id: str | None = None,
) -> TurnSelection:
    """Pick a serving credential for a generation, honouring sticky affinity.

    Preference order:

    1. The turn's affinitized credential, if still eligible and quota allows.
    2. Any other eligible credential (round-robin / health-based).
    3. None (exhausted) — the caller fails over or surfaces quota_exhausted.

    Affinity is a preference, not a restriction: if the affinitized credential
    lacks quota or is paused, another eligible credential is chosen and becomes
    the new affinity for the turn.

    ``provider_project_id`` restricts selection to credentials belonging to the
    profile's active provider project. The affinitized credential must also
    match; otherwise it is skipped.
    """

    exclude = exclude or set()
    now = utcnow()

    async def _reserve_with_wait(cred: AIProviderCredential) -> tuple[bool, str]:
        """Reserve quota for one key; wait out RPM/TPM/concurrency windows.

        RPM/TPM throttles and concurrency are waited on the same key and never
        rotate. Only ``rpd`` (daily successful budget exhausted) returns
        ``(False, "rpd")`` so the caller rotates to the next key.
        """

        wait_rounds = 0
        while True:
            reserved, reason = await limits.reserve_quota(
                db, cred.id, model_id, estimated_tokens=estimated_tokens
            )
            if reserved:
                return True, ""
            if reason not in ("rpm", "tpm", "concurrency") or wait_rounds >= 3:
                return False, reason or "quota_exhausted"
            wait_rounds += 1
            wait_for = await limits.quota_retry_after_seconds(db, cred.id, model_id, reason)
            wait_for = min(max(float(wait_for), 0.05), 65.0)
            before_wait = time.monotonic()
            await asyncio.sleep(wait_for)
            if (
                time.monotonic() - before_wait < min(wait_for, 0.05)
                and wait_for > 0.05
            ):
                # Sleep may be stubbed to a no-op in tests; avoid spinning.
                return False, reason

    # 1. Try the turn's affinitized credential first (sticky routing).
    if turn.affinity_mode == AFFINITY_STICKY and turn.affinity_credential_id:
        if turn.affinity_credential_id not in exclude:
            cred = await db.get(AIProviderCredential, turn.affinity_credential_id)
            if (
                cred is not None
                and cred.project_id == project_id
                and cred.provider_key == provider_key
                and routing.is_credential_available(cred)
                and (
                    provider_project_id is None
                    or cred.provider_project_id == provider_project_id
                )
            ):
                reserved, reason = await _reserve_with_wait(cred)
                if reserved:
                    return TurnSelection(
                        credential=cred, model_id=model_id, affinity_used=True,
                        failover=False, reason="affinity",
                    )
                if reason != "rpd" and reason != "disabled":
                    # RPM/TPM/concurrency exhausted after waiting: do not rotate.
                    return TurnSelection(
                        credential=None, model_id=model_id, affinity_used=False,
                        failover=False, reason=reason,
                    )
                # Explicit RPD exhaustion rotates to the next key.
                exclude.add(cred.id)

    # 2. Pool selection via the existing credential selector. Keep trying the
    # pool only when an explicit RPD rotation condition is met.
    while True:
        try:
            cred = await routing.select_credential(
                db, provider_key, rotation, exclude=exclude, model_id=model_id,
                provider_project_id=provider_project_id,
            )
        except routing.RoutingError:
            return TurnSelection(
                credential=None, model_id=model_id, affinity_used=False, failover=True,
                reason="no_eligible_credential",
            )

        reserved, reason = await _reserve_with_wait(cred)
        if reserved:
            break
        if reason in ("rpd", "disabled"):
            exclude.add(cred.id)
            continue
        return TurnSelection(
            credential=None, model_id=model_id, affinity_used=False, failover=False,
            reason=reason or "quota_exhausted",
        )

    # This credential becomes the turn's new affinity (preference, not lock).
    turn.affinity_credential_id = cred.id
    turn.updated_at = now
    await db.commit()

    return TurnSelection(
        credential=cred, model_id=model_id, affinity_used=False, failover=True,
        reason="selected",
    )


async def release_affinity(db: AsyncSession, project_id: str, turn_id: str) -> None:
    """Release a turn's project affinity (called when the logical turn completes)."""

    row = await get_turn(db, project_id, turn_id)
    if row is not None:
        row.affinity_credential_id = None
        row.updated_at = utcnow()
        await db.commit()


# ── Turn telemetry ────────────────────────────────────────────────────────────

async def record_turn_tokens(
    db: AsyncSession, project_id: str, turn_id: str,
    input_tokens: int = 0, output_tokens: int = 0,
) -> None:
    """Accumulate input/output tokens across a turn's generations."""

    row = await get_turn(db, project_id, turn_id)
    if row is None:
        return
    row.input_tokens = max(0, row.input_tokens + max(0, int(input_tokens)))
    row.output_tokens = max(0, row.output_tokens + max(0, int(output_tokens)))
    row.generation_count = max(0, row.generation_count) + 1
    row.updated_at = utcnow()
    await db.commit()


async def increment_failover(db: AsyncSession, project_id: str, turn_id: str) -> None:
    row = await get_turn(db, project_id, turn_id)
    if row is None:
        return
    row.failover_count = max(0, row.failover_count) + 1
    row.updated_at = utcnow()
    await db.commit()
