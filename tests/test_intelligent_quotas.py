"""Tests for intelligent API key rotation, TPM tracking, concurrency, modes & scopes."""

from __future__ import annotations

import asyncio

import pytest

from app.ai import catalog, limits, quota, routing
from app.ai.adapters import ProviderCallError
from app.database import AsyncSessionLocal


async def _seed_provider(provider: str = "openai", model_id: str = "gpt-test"):
    async with AsyncSessionLocal() as db:
        key1 = await catalog.add_credential(db, provider, "Key 1", f"sk-{provider}-1")
        key2 = await catalog.add_credential(db, provider, "Key 2", f"sk-{provider}-2")
        model = await catalog.add_manual_model(db, provider, model_id, "Test Model", ["text.chat"])
        return key1.id, key2.id, model.id


@pytest.mark.asyncio
async def test_rpm_rpd_tpm_concurrency_exhaustion_and_reconcile() -> None:
    key1_id, _key2_id, model_id = await _seed_provider("openai", "gpt-limits")
    async with AsyncSessionLocal() as db:
        await limits.set_quota(
            db,
            provider_key="openai",
            credential_id=key1_id,
            model_id=model_id,
            rpm_limit=2,
            rpd_limit=3,
            tpm_limit=100,
            concurrency_limit=1,
            quota_mode="manual",
            quota_scope="key",
        )
        ok, reason = await limits.reserve_quota(db, key1_id, model_id, estimated_tokens=60)
        assert ok is True and reason == ""

        # Concurrency limit blocks a second simultaneous request.
        ok, reason = await limits.reserve_quota(db, key1_id, model_id, estimated_tokens=10)
        assert ok is False and reason == "concurrency"

        # Reconcile actual tokens (50) and release concurrency.
        await limits.reconcile_quota(
            db,
            key1_id,
            model_id,
            reserved_tokens=60,
            actual_tokens=50,
            release_concurrency=True,
            succeeded=True,
        )

        # TPM limit blocks a request that would exceed 100 (50 used + 60 > 100).
        ok, reason = await limits.reserve_quota(db, key1_id, model_id, estimated_tokens=60)
        assert ok is False and reason == "tpm"

        # Request fitting TPM & RPM succeeds.
        ok, reason = await limits.reserve_quota(db, key1_id, model_id, estimated_tokens=40)
        assert ok is True and reason == ""
        await limits.reconcile_quota(
            db,
            key1_id,
            model_id,
            reserved_tokens=40,
            actual_tokens=30,
            release_concurrency=True,
            succeeded=True,
        )

        # RPM limit (2) now exhausted.
        ok, reason = await limits.reserve_quota(db, key1_id, model_id, estimated_tokens=5)
        assert ok is False and reason == "rpm"

        view = limits.quota_view(await limits.get_quota(db, key1_id, model_id))
        assert view["rpm_usage"] == 2
        assert view["rpm_remaining"] == 0
        assert view["tpm_usage"] == 80
        assert view["tpm_remaining"] == 20
        assert view["active_concurrency"] == 0
        assert view["quota_scope"] == "key"


@pytest.mark.asyncio
async def test_automatic_mode_updates_limits_from_headers() -> None:
    key1_id, _key2_id, model_id = await _seed_provider("groq", "llama-auto")
    async with AsyncSessionLocal() as db:
        await limits.set_quota(
            db,
            provider_key="groq",
            credential_id=key1_id,
            model_id=model_id,
            quota_mode="automatic",
            quota_scope="organization",
        )
        ok, _ = await limits.reserve_quota(db, key1_id, model_id, estimated_tokens=100)
        assert ok is True
        await limits.reconcile_quota(
            db,
            key1_id,
            model_id,
            reserved_tokens=100,
            actual_tokens=120,
            response_headers={
                "x-ratelimit-limit-requests": "30",
                "x-ratelimit-limit-tokens": "6000",
            },
            succeeded=True,
        )
        row = await limits.get_quota(db, key1_id, model_id)
        assert row is not None
        assert row.rpm_limit == 30
        assert row.tpm_limit == 6000
        assert row.quota_scope == "organization"


@pytest.mark.asyncio
async def test_adaptive_mode_backs_off_and_recovers() -> None:
    key1_id, _key2_id, model_id = await _seed_provider("mistral", "mistral-adapt")
    async with AsyncSessionLocal() as db:
        await limits.set_quota(
            db,
            provider_key="mistral",
            credential_id=key1_id,
            model_id=model_id,
            quota_mode="adaptive",
        )
        await limits.reserve_quota(db, key1_id, model_id, estimated_tokens=500)
        await limits.reconcile_quota(
            db,
            key1_id,
            model_id,
            reserved_tokens=500,
            actual_tokens=2000,
            succeeded=False,
            rate_limited=True,
        )
        row = await limits.get_quota(db, key1_id, model_id)
        assert row is not None
        assert row.adaptive_rpm_limit is not None and row.adaptive_rpm_limit >= 1
        prev_rpm = row.adaptive_rpm_limit
        prev_tpm = row.adaptive_tpm_limit
        assert prev_tpm is not None and prev_tpm < 2000

        await limits.reconcile_quota(
            db,
            key1_id,
            model_id,
            reserved_tokens=0,
            actual_tokens=100,
            succeeded=True,
            rate_limited=False,
        )
        row = await limits.get_quota(db, key1_id, model_id)
        assert row.adaptive_rpm_limit == prev_rpm + 1
        assert row.adaptive_tpm_limit > prev_tpm


@pytest.mark.asyncio
async def test_unknown_quotas_and_rotation_with_cooldown() -> None:
    key1_id, key2_id, model_id = await _seed_provider("deepseek", "ds-unknown")
    async with AsyncSessionLocal() as db:
        # All quota fields unknown — requests are allowed without inventing limits.
        ok, _ = await limits.reserve_quota(db, key1_id, model_id, estimated_tokens=1000)
        assert ok is True
        exhausted = await limits.exhausted_credential_ids(db, "deepseek", model_id)
        assert exhausted == set()

        # RPM throttles never rotate or park the key: it stays sticky and
        # healthy so the same key is reused once its minute window reopens.
        cred1 = await catalog.get_credential(db, key1_id)
        rpm_err = ProviderCallError(
            "Rate limited", code="rate_limited", status_code=429, retryable=True, retry_after=60
        )
        rpm_decision = quota.classify_error(rpm_err)
        assert rpm_decision.rotate is False and rpm_decision.pause is None
        await routing.apply_quota_state(
            db, cred1, rpm_decision, rpm_err, instance_id=None, model_id=model_id
        )
        chosen = await routing.select_credential(db, "deepseek", model_id=model_id)
        assert chosen.id == key1_id

        # Only daily/RPD exhaustion rotates and parks the key.
        daily_err = ProviderCallError(
            "Quota exceeded for metric: generate_content_requests_per_day, limit: 20",
            code="rate_limited", status_code=429, retryable=True,
        )
        daily_decision = quota.classify_error(daily_err)
        assert daily_decision.category == quota.DAILY and daily_decision.rotate is True
        await routing.apply_quota_state(
            db, cred1, daily_decision, daily_err, instance_id=None, model_id=model_id
        )
        chosen = await routing.select_credential(db, "deepseek", model_id=model_id)
        assert chosen.id == key2_id


@pytest.mark.asyncio
async def test_token_estimation_and_usage_extraction() -> None:
    payload = {
        "messages": [
            {"role": "system", "content": "You are helpful."},
            {"role": "user", "content": "a" * 350},
        ],
        "tools": [{"name": "search", "description": "Find docs"}],
    }
    est = limits.estimate_tokens(payload)
    assert est > 100
    assert limits.usage_total_tokens({"prompt_tokens": 120, "completion_tokens": 30}) == 150
    assert limits.usage_total_tokens({"input_tokens": 80, "output_tokens": 20}) == 100
    assert limits.usage_total_tokens({"promptTokenCount": 50, "candidatesTokenCount": 25}) == 75
    assert limits.usage_total_tokens({"total_tokens": 999}) == 999
    assert limits.usage_total_tokens({}) is None


@pytest.mark.asyncio
async def test_concurrent_reservation_does_not_oversubscribe() -> None:
    key1_id, _key2_id, model_id = await _seed_provider("xai", "grok-conc")
    async with AsyncSessionLocal() as db:
        await limits.set_quota(
            db,
            provider_key="xai",
            credential_id=key1_id,
            model_id=model_id,
            rpm_limit=2,
            tpm_limit=100,
        )

    async def _try_reserve() -> bool:
        async with AsyncSessionLocal() as db:
            ok, _ = await limits.reserve_quota(db, key1_id, model_id, estimated_tokens=40)
            return ok

    results = await asyncio.gather(*[_try_reserve() for _ in range(5)])
    assert sum(1 for r in results if r) <= 2
