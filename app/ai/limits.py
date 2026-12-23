"""Per-(credential, model) RPM/RPD quota management with atomic reservation.

The quota architecture's backend. Limits belong to the **API key + model**
pair — not the key alone, the profile, or the model catalog. A key is the
credential used to reach the provider; the provider may impose different limits
per model, and the same model under a different account has different limits.

Design rules:

* **Opt-in.** A (credential, model) pair with no row — or a NULL limit — is
  unlimited on that dimension. The platform never imposes a quota the
  administrator did not configure.
* **Shared per pair.** Usage counters live on the (credential, model) row, so
  every profile referencing the same key+model shares one budget. Duplicating a
  profile therefore can never multiply the available provider quota.
* **Atomic.** :func:`reserve_quota` locks the row (Postgres ``FOR UPDATE``),
  checks both windows, and increments both only when both fit — concurrent
  requests cannot exceed a configured limit. SQLite serializes writers, so the
  lock is a no-op there.
* **Windows.** RPM is a fixed 60-second window anchored at ``rpm_window_start``;
  RPD is a UTC calendar-day window anchored at ``rpd_window_start`` (resets at
  midnight UTC, matching the daily handling in ``quota.py``).
* **Provider limits stay separate.** This module is the *user-configured*
  ceiling. The provider's own 429/quota handling lives in ``quota.py`` and
  ``routing.py`` and never overwrites these configured values.
* **Model-level hints are advisory.** A model can carry provider-advertised
  RPM/RPD (e.g. from AI Studio's model catalog). Advisory usage rows measure
  each account's consumption against those hints so rotation prefers accounts
  with remaining budget; they never reject a request locally. The real
  provider's 429 is always authoritative and drives ``quota.py`` rotation.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.models import AICredentialModelQuota, AIModel
from app.models import new_uuid, utcnow
from app.project_context import get_project_id

MINUTE_SECONDS = 60


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _start_of_utc_day(now: datetime) -> datetime:
    return now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def _positive_int(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


async def model_rate_hint(db: AsyncSession, model_id: str) -> tuple[int | None, int | None]:
    """Provider-advertised per-account RPM/RPD hints for one catalog model."""

    row = await db.scalar(
        select(AIModel).where(
            AIModel.project_id == get_project_id(db),
            AIModel.id == model_id,
        )
    )
    if row is None:
        return (None, None)
    return (_positive_int(row.rpm_limit), _positive_int(row.rpd_limit))


def minute_window_expired(row: AICredentialModelQuota, now: datetime) -> bool:
    start = _as_utc(row.rpm_window_start)
    return start is None or (now - start) >= timedelta(seconds=MINUTE_SECONDS)


def day_window_expired(row: AICredentialModelQuota, now: datetime) -> bool:
    start = _as_utc(row.rpd_window_start)
    return start is None or start.date() != now.astimezone(timezone.utc).date()


async def get_quota(
    db: AsyncSession, credential_id: str, model_id: str, *, for_update: bool = False
) -> AICredentialModelQuota | None:
    stmt = select(AICredentialModelQuota).where(
        AICredentialModelQuota.project_id == get_project_id(db),
        AICredentialModelQuota.credential_id == credential_id,
        AICredentialModelQuota.model_id == model_id,
    )
    if for_update:
        try:
            dialect = db.get_bind().dialect.name
        except Exception:  # pragma: no cover - defensive
            dialect = ""
        if dialect in {"postgresql", "postgres"}:
            stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def set_quota(
    db: AsyncSession,
    *,
    provider_key: str,
    credential_id: str,
    model_id: str,
    rpm_limit: int | None = None,
    rpd_limit: int | None = None,
    enabled: bool = True,
) -> AICredentialModelQuota:
    """Create or update the *configured* limits for a (credential, model) pair.

    Editing limits never resets the live usage counters — a limit change takes
    effect against the current window. A brand-new row starts at zero usage.
    A non-positive limit is stored as NULL (unlimited).
    """

    from app.ai import catalog

    row = await get_quota(db, credential_id, model_id)
    if row is None:
        row = AICredentialModelQuota(
            id=new_uuid(),
            project_id=get_project_id(db),
            provider_key=catalog.normalized_provider_key(provider_key),
            credential_id=credential_id,
            model_id=model_id,
            created_at=utcnow(),
        )
        db.add(row)
    row.provider_key = catalog.normalized_provider_key(provider_key)
    row.rpm_limit = int(rpm_limit) if rpm_limit and int(rpm_limit) > 0 else None
    row.rpd_limit = int(rpd_limit) if rpd_limit and int(rpd_limit) > 0 else None
    row.enabled = bool(enabled)
    # Configuring a pair promotes any advisory hint-usage row in place, so live
    # usage counters are never lost when an administrator sets a real ceiling.
    row.advisory = False
    row.updated_at = utcnow()
    await db.commit()
    return row


async def delete_quota(db: AsyncSession, quota_id: str) -> bool:
    row = await db.get(AICredentialModelQuota, quota_id)
    if row is None or row.project_id != get_project_id(db):
        return False
    await db.delete(row)
    await db.commit()
    return True


async def list_quotas(
    db: AsyncSession,
    *,
    provider_key: str | None = None,
    credential_id: str | None = None,
    model_id: str | None = None,
    include_advisory: bool = False,
) -> list[dict[str, Any]]:
    from app.ai import catalog

    stmt = select(AICredentialModelQuota).where(
        AICredentialModelQuota.project_id == get_project_id(db)
    )
    if not include_advisory:
        stmt = stmt.where(AICredentialModelQuota.advisory.is_(False))
    if provider_key:
        stmt = stmt.where(AICredentialModelQuota.provider_key == catalog.normalized_provider_key(provider_key))
    if credential_id:
        stmt = stmt.where(AICredentialModelQuota.credential_id == credential_id)
    if model_id:
        stmt = stmt.where(AICredentialModelQuota.model_id == model_id)
    rows = list((await db.scalars(stmt.order_by(AICredentialModelQuota.provider_key))).all())
    return [quota_view(row) for row in rows]


def quota_view(row: AICredentialModelQuota, now: datetime | None = None) -> dict[str, Any]:
    """A row as a display dict: live usage, remaining and reset countdown.

    Expired windows are reported as zero usage (the counters reset lazily on the
    next reservation), so the UI never shows a stale, already-cleared count.
    """

    now = now or utcnow()
    rpm_usage = 0 if minute_window_expired(row, now) else row.rpm_usage
    rpd_usage = 0 if day_window_expired(row, now) else row.rpd_usage
    rpm_reset = None
    if row.rpm_limit is not None and not minute_window_expired(row, now):
        start = _as_utc(row.rpm_window_start)
        if start is not None:
            rpm_reset = (start + timedelta(seconds=MINUTE_SECONDS)).isoformat()
    rpd_reset = None
    if row.rpd_limit is not None and not day_window_expired(row, now):
        rpd_reset = _start_of_utc_day(now) + timedelta(days=1)
        rpd_reset = rpd_reset.isoformat()
    return {
        "id": row.id,
        "provider_key": row.provider_key,
        "credential_id": row.credential_id,
        "model_id": row.model_id,
        "rpm_limit": row.rpm_limit,
        "rpd_limit": row.rpd_limit,
        "rpm_usage": rpm_usage,
        "rpd_usage": rpd_usage,
        "rpm_remaining": None if row.rpm_limit is None else max(0, row.rpm_limit - rpm_usage),
        "rpd_remaining": None if row.rpd_limit is None else max(0, row.rpd_limit - rpd_usage),
        "rpm_reset_at": rpm_reset,
        "rpd_reset_at": rpd_reset,
        "enabled": bool(row.enabled),
        "advisory": bool(row.advisory),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


async def reserve_quota(
    db: AsyncSession, credential_id: str, model_id: str
) -> tuple[bool, str]:
    """Atomically check and consume one unit of a (credential, model) quota.

    Returns ``(ok, reason)``. ``reason`` is ``""`` on success, otherwise
    ``"rpm"``, ``"rpd"`` or ``"disabled"``. A pair with no configured quota is
    always allowed (unlimited): if the model has provider-advertised hints,
    an advisory row tracks usage for rotation without ever rejecting a request.

    Both windows are evaluated before anything is written: the reservation is
    committed only when the request fits under *both* limits, so a request that
    would exceed the daily cap never burns a minute slot either.
    """

    row = await get_quota(db, credential_id, model_id, for_update=True)
    if row is not None and not row.advisory:
        return await _reserve_configured(db, row)
    return await _track_hint_usage(db, row, credential_id, model_id)


async def _reserve_configured(
    db: AsyncSession, row: AICredentialModelQuota
) -> tuple[bool, str]:
    if not row.enabled:
        return (False, "disabled")
    now = utcnow()
    rpm_reset = minute_window_expired(row, now)
    rpd_reset = day_window_expired(row, now)
    rpm_usage = 0 if rpm_reset else row.rpm_usage
    rpd_usage = 0 if rpd_reset else row.rpd_usage

    # Rejection paths change nothing, so there is deliberately no commit or
    # rollback here: rolling back mid-request would reset the caller's session
    # state (and expire unrelated ORM objects). The row lock, on databases that
    # use one, is released by the caller's next transaction boundary.
    if row.rpm_limit is not None and rpm_usage >= row.rpm_limit:
        return (False, "rpm")
    if row.rpd_limit is not None and rpd_usage >= row.rpd_limit:
        return (False, "rpd")

    if row.rpm_limit is not None:
        if rpm_reset:
            row.rpm_window_start = now
            row.rpm_usage = 1
        else:
            row.rpm_usage = rpm_usage + 1
    if row.rpd_limit is not None:
        if rpd_reset:
            row.rpd_window_start = _start_of_utc_day(now)
            row.rpd_usage = 1
        else:
            row.rpd_usage = rpd_usage + 1
    row.updated_at = now
    await db.commit()
    return (True, "")


async def _track_hint_usage(
    db: AsyncSession,
    row: AICredentialModelQuota | None,
    credential_id: str,
    model_id: str,
) -> tuple[bool, str]:
    """Count a request against the model's advertised RPM/RPD, never rejecting."""

    from app.ai import catalog

    rpm_hint, rpd_hint = await model_rate_hint(db, model_id)
    if rpm_hint is None and rpd_hint is None:
        if row is not None and row.advisory:
            await db.delete(row)
            await db.commit()
        return (True, "")
    now = utcnow()
    if row is None:
        model = await db.get(AIModel, model_id)
        row = AICredentialModelQuota(
            id=new_uuid(),
            project_id=get_project_id(db),
            provider_key=catalog.normalized_provider_key(model.provider_key if model else ""),
            credential_id=credential_id,
            model_id=model_id,
            rpm_limit=rpm_hint,
            rpd_limit=rpd_hint,
            enabled=True,
            advisory=True,
            created_at=now,
        )
        db.add(row)
        await db.flush()
    else:
        row.advisory = True
        row.enabled = True
        row.rpm_limit = rpm_hint
        row.rpd_limit = rpd_hint
    rpm_reset = minute_window_expired(row, now)
    rpd_reset = day_window_expired(row, now)
    rpm_usage = 0 if rpm_reset else row.rpm_usage
    rpd_usage = 0 if rpd_reset else row.rpd_usage
    if row.rpm_limit is not None:
        if rpm_reset:
            row.rpm_window_start = now
        row.rpm_usage = rpm_usage + 1
    if row.rpd_limit is not None:
        if rpd_reset:
            row.rpd_window_start = _start_of_utc_day(now)
        row.rpd_usage = rpd_usage + 1
    row.updated_at = now
    await db.commit()
    return (True, "")


async def exhausted_credential_ids(
    db: AsyncSession, provider_key: str, model_id: str
) -> set[str]:
    """Credential ids of this provider already at their RPM or RPD limit for
    *model_id* — a cheap pre-filter so routing does not keep selecting a key it
    will immediately reject. Authoritative enforcement still happens in
    :func:`reserve_quota` at call time.
    """

    from app.ai import catalog

    now = utcnow()
    stmt = select(AICredentialModelQuota).where(
        AICredentialModelQuota.project_id == get_project_id(db),
        AICredentialModelQuota.provider_key == catalog.normalized_provider_key(provider_key),
        AICredentialModelQuota.model_id == model_id,
    )
    exhausted: set[str] = set()
    for row in (await db.scalars(stmt)).all():
        if row.advisory:
            continue  # hints are never a hard local rejection
        if not row.enabled:
            exhausted.add(row.credential_id)
            continue
        rpm_blocked = (
            row.rpm_limit is not None
            and not minute_window_expired(row, now)
            and row.rpm_usage >= row.rpm_limit
        )
        rpd_blocked = (
            row.rpd_limit is not None
            and not day_window_expired(row, now)
            and row.rpd_usage >= row.rpd_limit
        )
        if rpm_blocked or rpd_blocked:
            exhausted.add(row.credential_id)
    return exhausted


async def usage_by_credential(
    db: AsyncSession, provider_key: str, model_id: str
) -> dict[str, dict[str, Any]]:
    """Live quota/hint usage keyed by credential id for one provider + model."""

    from app.ai import catalog

    stmt = select(AICredentialModelQuota).where(
        AICredentialModelQuota.project_id == get_project_id(db),
        AICredentialModelQuota.provider_key == catalog.normalized_provider_key(provider_key),
        AICredentialModelQuota.model_id == model_id,
    )
    return {row.credential_id: quota_view(row) for row in (await db.scalars(stmt)).all()}