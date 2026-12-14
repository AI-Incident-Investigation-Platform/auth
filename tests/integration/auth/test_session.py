import asyncio
import logging
from datetime import timedelta
from uuid import uuid7

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import cfg
from src.core.db.models import Session, User
from src.main import container
from tests.support.auth import Account, Mailbox, client_with_cookies, error_code, sign_in


@pytest.mark.case(id="AUTH-SESSION-001")
async def test_refresh_rotates_tokens_and_keeps_session(
    client: AsyncClient, db: AsyncSession, account: Account
) -> None:
    old_refresh = client.cookies["refresh_token"]

    response = await client.post("/api/v1/auth/refresh")

    assert response.status_code == 204
    assert set(response.cookies.keys()) == {"access_token", "refresh_token"}
    assert client.cookies["refresh_token"] != old_refresh
    assert (await client.get("/api/v1/auth/me")).status_code == 200
    sessions = (await db.scalars(select(Session))).all()
    assert len(sessions) == 1
    assert sessions[0].revoked_at is None


@pytest.mark.case(id="AUTH-SESSION-002")
async def test_previous_refresh_token_after_grace_revokes_session(
    app: FastAPI, client: AsyncClient, db: AsyncSession, account: Account
) -> None:
    stolen_refresh = client.cookies["refresh_token"]
    assert (await client.post("/api/v1/auth/refresh")).status_code == 204
    await db.execute(update(Session).values(rotated_at=func.now() - timedelta(minutes=1)))
    await db.commit()

    async with client_with_cookies(app, {"refresh_token": stolen_refresh}) as thief:
        reuse = await thief.post("/api/v1/auth/refresh")

    assert reuse.status_code == 401
    assert error_code(reuse) == "auth.refresh_token_reused"
    assert (await client.get("/api/v1/auth/me")).status_code == 401
    assert (await client.post("/api/v1/auth/refresh")).status_code == 401


@pytest.mark.case(id="AUTH-SESSION-008")
async def test_neighbour_tab_refresh_with_previous_token_keeps_session(
    app: FastAPI, client: AsyncClient, account: Account
) -> None:
    shared_refresh = client.cookies["refresh_token"]
    assert (await client.post("/api/v1/auth/refresh")).status_code == 204

    async with client_with_cookies(app, {"refresh_token": shared_refresh}) as late_tab:
        late = await late_tab.post("/api/v1/auth/refresh")
        late_me = await late_tab.get("/api/v1/auth/me")

    assert late.status_code == 204
    assert set(late.cookies.keys()) == {"access_token"}
    assert late_me.status_code == 200
    assert (await client.get("/api/v1/auth/me")).status_code == 200
    assert (await client.post("/api/v1/auth/refresh")).status_code == 204


@pytest.mark.case(id="AUTH-SESSION-013")
async def test_concurrent_refresh_restores_one_revocable_session(
    app: FastAPI, client: AsyncClient, account: Account, db: AsyncSession
) -> None:
    session_id = (await db.scalars(select(Session.id))).one()
    cache = await container.get(Redis)
    key = f"{cfg.cache.key_prefix}session:{session_id}"
    await cache.delete(key)
    shared = client.cookies["refresh_token"]
    async with client_with_cookies(app, {"refresh_token": shared}) as sibling:
        responses = await asyncio.gather(
            client.post("/api/v1/auth/refresh"), sibling.post("/api/v1/auth/refresh")
        )
        assert all(response.status_code == 204 for response in responses)
        rotated = [r.cookies["refresh_token"] for r in responses if "refresh_token" in r.cookies]
        assert len(rotated) == 1 and rotated[0] != shared
        assert 0 < await cache.ttl(key) <= cfg.auth.access_token_ttl_minutes * 60
        for tab in (client, sibling):
            assert (await tab.get("/api/v1/auth/me")).json()["email"] == account.email
        async with client_with_cookies(app, {"refresh_token": rotated[0]}) as owner:
            assert (await owner.post("/api/v1/auth/logout")).status_code == 204
        for tab in (client, sibling):
            assert (await tab.get("/api/v1/auth/me")).status_code == 401


@pytest.mark.case(id="AUTH-SESSION-009")
async def test_refresh_token_older_than_previous_is_theft_even_within_grace(
    app: FastAPI, client: AsyncClient, account: Account
) -> None:
    oldest_refresh = client.cookies["refresh_token"]
    assert (await client.post("/api/v1/auth/refresh")).status_code == 204
    assert (await client.post("/api/v1/auth/refresh")).status_code == 204

    async with client_with_cookies(app, {"refresh_token": oldest_refresh}) as thief:
        reuse = await thief.post("/api/v1/auth/refresh")

    assert error_code(reuse) == "auth.refresh_token_reused"
    assert (await client.get("/api/v1/auth/me")).status_code == 401


@pytest.mark.case(id="AUTH-SESSION-010")
async def test_lost_session_pass_is_restored_by_refresh(
    client: AsyncClient, account: Account
) -> None:
    await (await container.get(Redis)).flushdb()

    assert (await client.get("/api/v1/auth/me")).status_code == 401
    assert (await client.post("/api/v1/auth/refresh")).status_code == 204
    assert (await client.get("/api/v1/auth/me")).status_code == 200


@pytest.mark.case(id="AUTH-SESSION-011")
async def test_sessions_of_different_devices_are_independent(
    app: FastAPI, client: AsyncClient, account: Account, mailbox: Mailbox
) -> None:
    async with client_with_cookies(app, {}) as other_device:
        assert (await sign_in(other_device, mailbox, account.email)).status_code == 200

        assert (await client.post("/api/v1/auth/logout")).status_code == 204

        assert (await other_device.get("/api/v1/auth/me")).status_code == 200
        assert (await other_device.post("/api/v1/auth/refresh")).status_code == 204
    assert (await client.get("/api/v1/auth/me")).status_code == 401


@pytest.mark.case(id="AUTH-SESSION-003")
async def test_refresh_rejects_missing_and_malformed_tokens(
    app: FastAPI, client: AsyncClient
) -> None:
    missing = await client.post("/api/v1/auth/refresh")
    async with client_with_cookies(app, {"refresh_token": "not-a-token"}) as malformed_client:
        malformed = await malformed_client.post("/api/v1/auth/refresh")

    assert missing.status_code == malformed.status_code == 401
    assert error_code(missing) == error_code(malformed) == "auth.invalid_refresh_token"


@pytest.mark.case(id="AUTH-SESSION-004")
async def test_me_requires_authentication(client: AsyncClient) -> None:
    response = await client.get("/api/v1/auth/me")

    assert response.status_code == 401
    assert error_code(response) == "security.not_authenticated"


@pytest.mark.case(id="AUTH-SESSION-005")
async def test_bearer_header_is_accepted_like_cookie(
    app: FastAPI, client: AsyncClient, account: Account
) -> None:
    access = client.cookies["access_token"]

    async with client_with_cookies(app, {}) as service_call:
        response = await service_call.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {access}"}
        )

    assert response.status_code == 200
    assert response.json()["email"] == account.email


@pytest.mark.case(id="AUTH-COOKIE-001")
async def test_auth_cookies_are_http_only_strict_and_scoped(
    client: AsyncClient, account: Account, mailbox: Mailbox
) -> None:
    response = await sign_in(client, mailbox, account.email)

    cookies = {
        header.split("=", 1)[0]: header.lower()
        for header in response.headers.get_list("set-cookie")
    }
    assert set(cookies) == {"access_token", "refresh_token"}
    for header in cookies.values():
        assert "httponly" in header
        assert "samesite=strict" in header
    assert "path=/;" in cookies["access_token"]
    assert "path=/api/v1/auth;" in cookies["refresh_token"]
    assert "token" not in response.text


@pytest.mark.case(id="AUTH-LOGOUT-001")
async def test_logout_revokes_access_token_immediately(
    app: FastAPI, client: AsyncClient, account: Account, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="src")
    access = client.cookies["access_token"]
    refresh = client.cookies["refresh_token"]

    response = await client.post("/api/v1/auth/logout")

    assert response.status_code == 204
    assert "access_token" not in client.cookies
    events = [
        record
        for record in caplog.records
        if record.name == "src.api.auth.services.session_service"
    ]
    assert len(events) == 1
    assert events[0].message == "Сессия отозвана при выходе пользователя"
    assert events[0].__dict__["session_id"] == refresh.split(".", 1)[0]
    async with client_with_cookies(
        app, {"access_token": access, "refresh_token": refresh}
    ) as replay:
        assert (await replay.get("/api/v1/auth/me")).status_code == 401
        assert (await replay.post("/api/v1/auth/refresh")).status_code == 401


@pytest.mark.case(id="AUTH-LOGOUT-002")
async def test_logout_without_session_is_idempotent(client: AsyncClient) -> None:
    response = await client.post("/api/v1/auth/logout")

    assert response.status_code == 204


@pytest.mark.case(id="AUTH-LOGOUT-003")
async def test_logout_with_session_id_but_wrong_secret_revokes_nothing(
    app: FastAPI, client: AsyncClient, account: Account
) -> None:
    session_id = client.cookies["refresh_token"].split(".", 1)[0]

    async with client_with_cookies(app, {"refresh_token": f"{session_id}.forged"}) as attacker:
        assert (await attacker.post("/api/v1/auth/logout")).status_code == 204

    assert (await client.get("/api/v1/auth/me")).status_code == 200
    assert (await client.post("/api/v1/auth/refresh")).status_code == 204


@pytest.mark.case(id="AUTH-SESSION-007")
async def test_deleted_account_is_reported_as_not_found(
    client: AsyncClient, db: AsyncSession, account: Account
) -> None:
    await db.execute(delete(User))
    await db.commit()

    response = await client.get("/api/v1/auth/me")

    assert response.status_code == 401
    assert error_code(response) == "auth.account_not_found"
    assert (await client.post("/api/v1/auth/refresh")).status_code == 401


@pytest.mark.case(id="AUTH-SESSION-012")
async def test_unknown_session_id_in_refresh_token_is_rejected(
    app: FastAPI, client: AsyncClient
) -> None:
    async with client_with_cookies(app, {"refresh_token": f"{uuid7()}.secret"}) as stranger:
        response = await stranger.post("/api/v1/auth/refresh")

    assert response.status_code == 401
    assert error_code(response) == "auth.invalid_refresh_token"
