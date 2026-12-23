"""Model-level RPM/RPD rotation hints and one-step profile duplication."""

from __future__ import annotations

import inspect
import re
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.ai import catalog, discovery, limits, routing
from app.ai.models import AICredentialModelQuota, AIModel, AIModelProfile
from app.database import AsyncSessionLocal

_RealClient = httpx.AsyncClient


def _csrf(client: TestClient, path: str) -> str:
    page = client.get(path)
    assert page.status_code == 200, page.text
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match
    return match.group(1)


def _signin(client: TestClient) -> None:
    client.cookies.clear()
    response = client.post(
        "/signup",
        data={
            "csrf_token": _csrf(client, "/signup"),
            "email": "rate-hints@example.com",
            "password": "correct-horse-battery",
            "confirm_password": "correct-horse-battery",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


async def _add_key(provider: str, secret: str, label: str = "Key") -> str:
    async with AsyncSessionLocal() as db:
        row = await catalog.add_credential(db, provider, label, secret, 100)
        return row.id


async def _add_model(provider: str, model_id: str) -> str:
    async with AsyncSessionLocal() as db:
        row = await catalog.add_manual_model(
            db, provider, model_id, model_id, ["text.chat"], context_window=8192
        )
        return row.id


async def _add_profile(provider: str, model_id: str, name: str, credential_id: str = "") -> str:
    async with AsyncSessionLocal() as db:
        row = await catalog.create_profile(
            db,
            provider_key=provider,
            name=name,
            model_id=model_id,
            credential_id=credential_id or None,
        )
        return row.id


async def _set_model_hints(model_id: str, rpm: int | None, rpd: int | None) -> None:
    async with AsyncSessionLocal() as db:
        row = await db.get(AIModel, model_id)
        assert row is not None
        row.rpm_limit = rpm
        row.rpd_limit = rpd
        await db.commit()


def _mock_provider(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    calls: list[httpx.Request] = []

    async def _wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        result = handler(request)
        if inspect.isawaitable(result):
            result = await result
        return result

    monkeypatch.setattr(
        "app.ai.adapters.httpx.AsyncClient",
        lambda **kwargs: _RealClient(transport=httpx.MockTransport(_wrapped), **kwargs),
    )
    return calls


def test_extract_rate_limits_reads_only_unambiguous_provider_fields() -> None:
    assert discovery.extract_rate_limits({"rpm": 5, "rpd": 20}) == {"rpm": 5, "rpd": 20}
    assert discovery.extract_rate_limits(
        {"rate_limits": {"requests_per_minute": "10", "requestsPerDay": 100}}
    ) == {"rpm": 10, "rpd": 100}
    assert discovery.extract_rate_limits({"limits": [{"rpm_limit": 30, "rpd_limit": 300}]}) == {
        "rpm": 30,
        "rpd": 300,
    }
    # Tiered maps are ambiguous without knowing the account's tier — stay unknown.
    assert discovery.extract_rate_limits(
        {"rateLimits": {"free": {"rpm": 5, "rpd": 20}, "tier1": {"rpm": 150, "rpd": 5000}}}
    ) is None
    assert discovery.extract_rate_limits({"contextWindow": 1048576}) is None
    assert discovery.extract_rate_limits({"rpm": 0, "rpd": -1}) is None

    normalized = discovery.normalize_discovered_model("gemini", {"id": "gemini-helium", "rpm": 5, "rpd": 20})
    assert normalized is not None
    assert normalized["rate_limits"] == {"rpm": 5, "rpd": 20}


def test_advisory_usage_tracks_hints_without_rejecting_and_configured_row_wins(
    client: TestClient,
) -> None:
    _signin(client)
    cred = client.portal.call(lambda: _add_key("gemini", "gemini-key"))
    model_id = client.portal.call(lambda: _add_model("gemini", "gemini-helium"))
    client.portal.call(lambda: _set_model_hints(model_id, 5, 20))

    async def _reserve() -> tuple[bool, str]:
        async with AsyncSessionLocal() as db:
            return await limits.reserve_quota(db, cred, model_id)

    # Beyond the advertised 5 RPM / 20 RPD, no local rejection is ever issued.
    for _ in range(7):
        assert client.portal.call(_reserve) == (True, "")

    async def _usage() -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            by_cred = await limits.usage_by_credential(db, "gemini", model_id)
            return by_cred[cred]

    usage = client.portal.call(_usage)
    assert usage["advisory"] is True
    assert usage["rpm_limit"] == 5 and usage["rpd_limit"] == 20
    assert usage["rpm_usage"] == 7 and usage["rpd_usage"] == 7

    async def _exhausted() -> set[str]:
        async with AsyncSessionLocal() as db:
            return await limits.exhausted_credential_ids(db, "gemini", model_id)

    # Advisory rows never mark a credential as locally exhausted.
    assert client.portal.call(_exhausted) == set()

    # Setting a real configured quota promotes the advisory row and keeps usage.
    async def _configure() -> None:
        async with AsyncSessionLocal() as db:
            await limits.set_quota(
                db, provider_key="gemini", credential_id=cred, model_id=model_id,
                rpm_limit=2, rpd_limit=10,
            )

    client.portal.call(_configure)
    assert client.portal.call(_reserve) == (False, "rpm")
    promoted = client.portal.call(_usage)
    assert promoted["advisory"] is False
    assert promoted["rpm_usage"] == 7

    async def _count_rows() -> int:
        async with AsyncSessionLocal() as db:
            rows = (await db.scalars(select(AICredentialModelQuota))).all()
            return len(rows)

    assert client.portal.call(_count_rows) == 1


def test_rotation_prefers_accounts_with_remaining_model_budget(client: TestClient) -> None:
    _signin(client)
    first = client.portal.call(lambda: _add_key("gemini", "key-1", "Account 1"))
    second = client.portal.call(lambda: _add_key("gemini", "key-2", "Account 2"))
    model_id = client.portal.call(lambda: _add_model("gemini", "gemini-helium"))
    client.portal.call(lambda: _set_model_hints(model_id, 5, 20))

    async def _reserve(cred: str) -> None:
        async with AsyncSessionLocal() as db:
            ok, reason = await limits.reserve_quota(db, cred, model_id)
            assert (ok, reason) == (True, "")

    # Account 1 exhausts its hinted 5 RPM; rotation must switch to Account 2.
    for _ in range(5):
        client.portal.call(lambda c=first: _reserve(c))

    async def _pick() -> str:
        async with AsyncSessionLocal() as db:
            chosen = await routing.select_credential(db, "gemini", "round_robin", model_id=model_id)
            return chosen.id

    assert client.portal.call(_pick) == second

    # Even when both accounts are past their hints, selection still succeeds:
    # AgentMesh does not synthesize a 429 and lets the provider respond.
    for _ in range(6):
        client.portal.call(lambda c=second: _reserve(c))
    assert client.portal.call(_pick) in {first, second}


def test_gateway_rotates_across_accounts_using_model_hints(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "key-1", "Account 1"))
    client.portal.call(lambda: _add_key("gemini", "key-2", "Account 2"))
    model_id = client.portal.call(lambda: _add_model("gemini", "gemini-helium"))
    client.portal.call(lambda: _set_model_hints(model_id, 2, 20))

    seen_keys: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_keys.append(request.headers.get("x-goog-api-key") or "")
        return httpx.Response(
            200,
            json={
                "id": "cmpl-ok",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    _mock_provider(monkeypatch, _handler)
    body = {"model": "gemini-helium", "messages": [{"role": "user", "content": "hi"}]}
    for _ in range(4):
        resp = client.post("/v1/chat/completions", json=body)
        assert resp.status_code == 200, resp.text
    # Each hinted 2 RPM account serves two requests before rotation spreads to
    # the other; no local 429 is synthesised once both are over the hint.
    assert seen_keys.count("key-1") == 2 and seen_keys.count("key-2") == 2


def test_provider_model_limits_form_and_one_step_duplicate_profile(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    cred_id = client.portal.call(lambda: _add_key("gemini", "gemini-key", "Shared account"))
    helium_id = client.portal.call(lambda: _add_model("gemini", "gemini-helium"))
    hydrogen_id = client.portal.call(lambda: _add_model("gemini", "gemini-4-hydrogen"))
    profile_id = client.portal.call(
        lambda: _add_profile("gemini", helium_id, "Helium", cred_id)
    )
    client.portal.call(lambda: _set_model_hints(hydrogen_id, 10, 50))
    detail_path = f"/ai/profiles/detail/{profile_id}"

    # Admin records provider-advertised model-level RPM/RPD once for all keys.
    provider_path = "/ai/providers/gemini"
    assert (
        client.post(
            "/ai/providers/gemini/model-limits",
            data={"csrf_token": "bad", f"rpm_{helium_id}": "5"},
        ).status_code
        == 400
    )
    saved = client.post(
        "/ai/providers/gemini/model-limits",
        data={
            "csrf_token": _csrf(client, provider_path),
            f"rpm_{helium_id}": "5",
            f"rpd_{helium_id}": "20",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    page = client.get(provider_path)
    assert "Model-level RPM / RPD (rotation hints)" in page.text
    assert f'name="rpm_{helium_id}"' in page.text
    assert 'value="5"' in page.text and 'value="20"' in page.text

    # Duplicate in one step: new model, its working base URL, RPM/RPD, same key.
    dup = client.post(
        f"/ai/profiles/{profile_id}/duplicate",
        data={
            "csrf_token": _csrf(client, detail_path),
            "new_name": "Hydrogen copy",
            "model_id": hydrogen_id,
            "credential_id": "",
            "base_url_override": "https://generativelanguage.googleapis.com/v1beta",
            "rpm_limit": "10",
            "rpd_limit": "50",
        },
        follow_redirects=False,
    )
    assert dup.status_code == 303

    async def _copy_state() -> tuple[Any, ...]:
        async with AsyncSessionLocal() as db:
            profile = await db.scalar(
                select(AIModelProfile).where(AIModelProfile.name == "Hydrogen copy")
            )
            assert profile is not None
            quota = await limits.get_quota(db, profile.credential_id or "", profile.model_id or "")
            return (
                profile.provider_key,
                profile.model_id,
                profile.credential_id,
                profile.base_url_override,
                quota,
            )

    provider_key, model_id, credential_id, base_url, quota = client.portal.call(_copy_state)
    assert provider_key == "gemini"
    assert model_id == hydrogen_id
    assert credential_id == cred_id
    assert base_url == "https://generativelanguage.googleapis.com/v1beta"
    assert quota is not None and quota.rpm_limit == 10 and quota.rpd_limit == 50
    assert quota.advisory is False

    # The duplicate form surfaces model, base URL and limit fields.
    dup_page = client.get(detail_path)
    for field in (
        'name="model_id"',
        'name="base_url_override"',
        'name="rpm_limit"',
        'name="rpd_limit"',
    ):
        assert field in dup_page.text
