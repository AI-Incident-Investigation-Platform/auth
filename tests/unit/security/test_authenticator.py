from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid7

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from src.api.auth.services.session_service import SessionService
from src.api.exc.auth import InvalidRefreshTokenError
from src.core.cache.exc import CacheUnavailableError
from src.core.cache.service import CacheService
from src.core.config import cfg
from src.core.db.models.session import Session
from src.core.security.dto import AccessTokenClaims
from src.core.security.live_sessions import LiveSessions
from src.core.security.service import SecurityService, SessionAuthenticator


@pytest.mark.case(id="AUTH-SESSION-015")
@pytest.mark.parametrize("revoked", [False, True])
async def test_refresh_after_pass_loss(revoked: bool) -> None:
    security = SecurityService()
    token = security.issue_refresh_token(uuid7())
    now = datetime.now(UTC)
    uow = AsyncMock()
    uow.sessions.get_for_update.return_value = Session(
        id=token.session_id,
        user_id=uuid7(),
        refresh_token_hash=security.hash_token(token.secret),
        expires_at=now + timedelta(days=1),
        revoked_at=now if revoked else None,
    )
    redis = AsyncMock()
    service = SessionService(uow, security, LiveSessions(CacheService(redis)))
    if revoked:
        with pytest.raises(InvalidRefreshTokenError):
            await service.refresh(str(token))
        redis.set.assert_not_awaited()
    else:
        issued = await service.refresh(str(token))
        assert issued.refresh_token and issued.refresh_token != str(token)
        redis.set.assert_awaited_once_with(
            f"auth:session:{token.session_id}", "1", ex=cfg.auth.access_token_ttl_minutes * 60
        )
        uow.commit.assert_awaited_once()
    uow.sessions.get_for_update.assert_awaited_once_with(token.session_id)
    redis.exists.assert_not_awaited()


@pytest.mark.case(id="AUTH-TOKEN-007")
async def test_unreachable_cache_rejects_valid_token(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = Redis(host="127.0.0.1", port=1)

    async def unreachable(*keys: str) -> int:
        raise RedisConnectionError("cache is down")

    monkeypatch.setattr(connection, "exists", unreachable)
    security = SecurityService()
    authenticator = SessionAuthenticator(security, LiveSessions(CacheService(connection)))
    token = security.issue_access_token(AccessTokenClaims(user_id=uuid7(), session_id=uuid7()))

    with pytest.raises(CacheUnavailableError):
        await authenticator.authenticate(f"Bearer {token}", None)
