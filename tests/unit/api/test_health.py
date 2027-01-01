from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

from src.core.db.uow import UnitOfWork
from src.main import app


@pytest.mark.case(id="API-HEALTH-001")
async def test_readiness_requires_pong(monkeypatch: pytest.MonkeyPatch) -> None:
    database = AsyncMock()
    cache = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(UnitOfWork, "ping", database)
    monkeypatch.setattr(Redis, "ping", cache)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/ready")).status_code == 503
        assert (await client.get("/ready")).status_code == 200
    assert database.await_count == cache.await_count == 2
