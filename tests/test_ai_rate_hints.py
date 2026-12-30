"""Model-level RPM/RPD rotation hints and one-step profile duplication."""

from __future__ import annotations

import inspect
import re
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.ai import catalog, discovery, limits, quota, routing
from app.ai.models import AICredentialModelQuota, AIModel, AIModelProfile, AIProviderCredential, utcnow
from app.database import AsyncSessionLocal
from tests.test_ai_bridge import _mock_bridge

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
    client.portal.call(lambda: _set_model_hints(model_id, 5, 2))

    async def _reserve(cred: str) -> None:
        async with AsyncSessionLocal() as db:
            ok, reason = await limits.reserve_quota(db, cred, model_id)
            assert (ok, reason) == (True, "")

    # Account 1 exhausts its hinted daily (RPD) budget; selection moves to
    # Account 2 even though both accounts still have RPM headroom.
    for _ in range(2):
        client.portal.call(lambda c=first: _reserve(c))

    async def _pick() -> str:
        async with AsyncSessionLocal() as db:
            chosen = await routing.select_credential(db, "gemini", "round_robin", model_id=model_id)
            return chosen.id

    assert client.portal.call(_pick) == second

    # Even when both accounts are past their hints, selection still succeeds:
    # AgentMesh does not synthesize a 429 and lets the provider respond.
    for _ in range(3):
        client.portal.call(lambda c=second: _reserve(c))
    assert client.portal.call(_pick) in {first, second}


def test_gateway_rotates_across_accounts_using_model_hints(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "key-1", "Account 1"))
    client.portal.call(lambda: _add_key("gemini", "key-2", "Account 2"))
    model_id = client.portal.call(lambda: _add_model("gemini", "gemini-helium"))
    client.portal.call(lambda: _set_model_hints(model_id, 5, 2))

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
    for _ in range(3):
        resp = client.post("/v1/chat/completions", json=body)
        assert resp.status_code == 200, resp.text
    # The same hinted account stays sticky until its daily/RPD hint is spent;
    # only then does selection move to the other account. No local 429 is
    # synthesised once both are over the hint.
    assert seen_keys == ["key-1", "key-1", "key-2"]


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


def _gemini_quota_429() -> httpx.Response:
    return httpx.Response(
        429,
        json={
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": (
                    "Quota exceeded for metric: "
                    "generativelanguage.googleapis.com/generate_content_requests_per_minute, "
                    "limit: 5, model: gemini-helium"
                ),
            }
        },
    )


def _gemini_daily_429() -> httpx.Response:
    return httpx.Response(
        429,
        json={
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": (
                    "Quota exceeded for metric: "
                    "generativelanguage.googleapis.com/generate_content_requests_per_day, "
                    "limit: 20, model: gemini-helium"
                ),
            }
        },
    )


def _chat_ok() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "cmpl-ok",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        },
    )


async def _credential_state(credential_id: str) -> tuple[str, str, Any, Any]:
    from app.models import as_utc

    async with AsyncSessionLocal() as db:
        row = await db.get(AIProviderCredential, credential_id)
        assert row is not None
        return (
            row.status,
            row.unavailable_reason,
            as_utc(row.cooldown_until) if row.cooldown_until else None,
            as_utc(row.quota_reset_at) if row.quota_reset_at else None,
        )


def test_gateway_rotates_and_parks_until_daily_reset(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    first = client.portal.call(lambda: _add_key("gemini", "key-1", "Account 1"))
    client.portal.call(lambda: _add_key("gemini", "key-2", "Account 2"))
    model_id = client.portal.call(lambda: _add_model("gemini", "gemini-helium"))
    client.portal.call(lambda: _set_model_hints(model_id, 5, 20))

    seen: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-goog-api-key") or ""
        seen.append(key)
        return _gemini_daily_429() if key == "key-1" else _chat_ok()

    _mock_provider(monkeypatch, _handler)
    resp = client.post(
        "/v1/chat/completions",
        json={"model": "gemini-helium", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 200, resp.text
    # Daily/RPD exhaustion is the rotation trigger: no extra verification call.
    assert seen == ["key-1", "key-2"]

    status, reason, cooldown, reset_at = client.portal.call(lambda: _credential_state(first))
    expected = utcnow() + timedelta(hours=24)
    assert status == "quota_exhausted"
    assert reason == "daily"
    assert cooldown is not None and abs((cooldown - expected).total_seconds()) < 10
    assert reset_at is not None and abs((reset_at - expected).total_seconds()) < 10


def test_gateway_retries_same_key_on_rpm_429_and_keeps_it_healthy(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    first = client.portal.call(lambda: _add_key("gemini", "key-1", "Account 1"))
    model_id = client.portal.call(lambda: _add_model("gemini", "gemini-helium"))
    client.portal.call(lambda: _set_model_hints(model_id, 5, 20))

    seen: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-goog-api-key") or "")
        return _gemini_quota_429() if len(seen) == 1 else _chat_ok()

    _mock_provider(monkeypatch, _handler)
    resp = client.post(
        "/v1/chat/completions",
        json={"model": "gemini-helium", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 200, resp.text
    assert seen == ["key-1", "key-1"]
    status, reason, cooldown, _ = client.portal.call(lambda: _credential_state(first))
    assert status == "healthy"
    assert cooldown is None
    assert reason == ""


async def _create_routing_instance(provider: str, model_id: str) -> str:
    async with AsyncSessionLocal() as db:
        instance = await catalog.create_instance(
            db,
            name="Rate hints instance",
            slug="rate-hints-instance",
            description="test instance",
            instance_type="provider",
            provider_key=provider,
            provider_keys=[],
            routing_policy="priority",
        )
        await catalog.assign_model(db, instance.id, model_id)
        return instance.id


def test_mcp_routing_rotates_and_parks_on_daily_exhaustion(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr("app.ai.routing.asyncio.sleep", _instant)
    _signin(client)
    first = client.portal.call(lambda: _add_key("gemini", "key-1", "Account 1"))
    client.portal.call(lambda: _add_key("gemini", "key-2", "Account 2"))
    model_id = client.portal.call(lambda: _add_model("gemini", "gemini-helium"))
    client.portal.call(lambda: _set_model_hints(model_id, 5, 20))
    instance_id = client.portal.call(lambda: _create_routing_instance("gemini", model_id))

    seen: list[str] = []

    async def _capture(spec, api_key, model_, operation, payload=None, **kwargs):
        seen.append(api_key)
        if api_key == "key-1":
            from app.ai.adapters import ProviderCallError

            raise ProviderCallError(
                "Quota exceeded for metric: "
                "generativelanguage.googleapis.com/generate_content_requests_per_day, "
                "limit: 20, model: gemini-helium",
                code="http_429",
                status_code=429,
            )
        from app.ai.adapters import ProviderResponse

        return ProviderResponse(provider_key=spec.key, model_id=model_, operation=operation, text="ok")

    monkeypatch.setattr("app.ai.routing.call_provider", _capture)

    async def _run() -> Any:
        async with AsyncSessionLocal() as db:
            instance = await catalog.get_instance(db, instance_id)
            assert instance is not None
            return await routing.execute(db, instance, "chat", {"prompt": "hi"})

    # Daily/RPD exhaustion rotates immediately to key-2.
    result = client.portal.call(_run)
    assert result.response.text == "ok"
    assert result.credential_id != first
    assert seen == ["key-1", "key-2"]

    status, reason, cooldown, _ = client.portal.call(lambda: _credential_state(first))
    assert status == "quota_exhausted"
    assert reason == "daily"
    assert cooldown is not None and cooldown > utcnow()


def test_gateway_honours_profile_pinned_key_then_rotates_to_pool(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    first = client.portal.call(lambda: _add_key("gemini", "key-1", "Account 1"))
    client.portal.call(lambda: _add_key("gemini", "key-2", "Account 2"))
    model_id = client.portal.call(lambda: _add_model("gemini", "gemini-helium"))
    profile_id = client.portal.call(
        lambda: _add_profile("gemini", model_id, "Pinned profile", credential_id=first)
    )

    seen: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-goog-api-key") or ""
        seen.append(key)
        return _gemini_daily_429() if key == "key-1" else _chat_ok()

    _mock_provider(monkeypatch, _handler)

    async def _run() -> Any:
        from app.routers.ai_gateway import _route_and_call

        async with AsyncSessionLocal() as db:
            profile = await catalog.get_profile(db, profile_id)
            model = await catalog.get_model(db, model_id)
            assert profile is not None and model is not None
            return await _route_and_call(
                db,
                [model],
                {"messages": [{"role": "user", "content": "hi"}]},
                profile=catalog.public_profile(profile, model, None),
            )

    _, served = client.portal.call(_run)
    assert served.id == model_id
    assert seen == ["key-1", "key-2"]


def test_gateway_retries_same_key_on_persistent_503_without_rotating(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr("app.routers.ai_gateway.asyncio.sleep", _instant)
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "key-1", "Account 1"))
    client.portal.call(lambda: _add_key("gemini", "key-2", "Account 2"))
    model_id = client.portal.call(lambda: _add_model("gemini", "gemini-helium"))

    seen: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-goog-api-key") or ""
        seen.append(key)
        if key == "key-1":
            return httpx.Response(503, json={"error": "This model is currently experiencing high demand."})
        return _chat_ok()

    _mock_provider(monkeypatch, _handler)

    async def _run() -> Any:
        from app.routers.ai_gateway import GatewayError, _route_and_call

        async with AsyncSessionLocal() as db:
            model = await catalog.get_model(db, model_id)
            assert model is not None
            try:
                await _route_and_call(
                    db, [model], {"messages": [{"role": "user", "content": "hi"}]}
                )
            except GatewayError as exc:
                return exc
            raise AssertionError("expected overload failure")

    err = client.portal.call(_run)
    assert err.status == 502 and err.code == "provider_unavailable"
    # Temporary overload stays on the same key; key-2 is never rotated in.
    assert set(seen) == {"key-1"}
    assert len(seen) >= 2


def test_mcp_routing_retries_same_key_on_persistent_503_without_rotating(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr("app.ai.routing.asyncio.sleep", _instant)
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "key-1", "Account 1"))
    client.portal.call(lambda: _add_key("gemini", "key-2", "Account 2"))
    model_id = client.portal.call(lambda: _add_model("gemini", "gemini-helium"))
    instance_id = client.portal.call(lambda: _create_routing_instance("gemini", model_id))

    seen: list[str] = []

    async def _capture(spec, api_key, model_, operation, payload=None, **kwargs):
        seen.append(api_key)
        if api_key == "key-1":
            from app.ai.adapters import ProviderCallError

            raise ProviderCallError(
                "This model is currently experiencing high demand.",
                code="provider_unavailable",
                status_code=503,
            )
        from app.ai.adapters import ProviderResponse

        return ProviderResponse(provider_key=spec.key, model_id=model_, operation=operation, text="ok")

    monkeypatch.setattr("app.ai.routing.call_provider", _capture)

    async def _run() -> Any:
        async with AsyncSessionLocal() as db:
            instance = await catalog.get_instance(db, instance_id)
            assert instance is not None
            try:
                await routing.execute(db, instance, "chat", {"prompt": "hi"})
            except routing.RoutingError as exc:
                return exc
            raise AssertionError("expected overload failure")

    err = client.portal.call(_run)
    assert "high demand" in err.message
    # Temporary overload stays on the same key: key-2 is never rotated in.
    assert set(seen) == {"key-1"}
    assert len(seen) >= 2


def test_bridge_rotates_and_parks_on_daily_exhaustion(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    first = client.portal.call(lambda: _add_key("gemini", "key-1", "Account 1"))
    client.portal.call(lambda: _add_key("gemini", "key-2", "Account 2"))
    model_id = client.portal.call(lambda: _add_model("gemini", "gemini-4-helium"))
    client.portal.call(lambda: _set_model_hints(model_id, 5, 20))

    seen: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-goog-api-key") or ""
        seen.append(key)
        return _gemini_daily_429() if key == "key-1" else httpx.Response(200, json={"ok": True})

    _mock_bridge(monkeypatch, _handler)
    resp = client.post(
        "/v1/bridge/gemini/v1beta/models/gemini-4-helium:generateContent",
        json={"contents": [{"parts": [{"text": "hi"}]}]},
    )
    # Daily/RPD exhaustion rotates immediately to key-2.
    assert resp.status_code == 200, resp.text
    assert seen == ["key-1", "key-2"]

    status, reason, cooldown, _ = client.portal.call(lambda: _credential_state(first))
    assert status == "quota_exhausted"
    assert reason == "daily"
    assert cooldown is not None and cooldown > utcnow()
