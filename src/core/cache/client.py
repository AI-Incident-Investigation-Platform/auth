from collections.abc import Collection

from redis.asyncio import Redis
from redis.exceptions import RedisError

from src.core.cache.exc import CacheUnavailableError


class CacheClient:
    """Клиент Dragonfly: транспорт и перевод ошибок транспорта в ошибки пакета."""

    def __init__(self, connection: Redis) -> None:
        self._connection = connection

    async def delete(self, keys: Collection[str]) -> None:
        if not keys:
            return
        try:
            await self._connection.delete(*keys)
        except RedisError as exc:
            raise CacheUnavailableError from exc

    async def exists(self, key: str) -> bool:
        try:
            return bool(await self._connection.exists(key))
        except RedisError as exc:
            raise CacheUnavailableError from exc

    async def set_value(self, key: str, value: str, ttl_seconds: int) -> None:
        try:
            await self._connection.set(key, value, ex=ttl_seconds)
        except RedisError as exc:
            raise CacheUnavailableError from exc

    async def get_value(self, key: str) -> str | None:
        try:
            value = await self._connection.get(key)
        except RedisError as exc:
            raise CacheUnavailableError from exc
        return value.decode() if isinstance(value, bytes) else value

    async def evaluate(self, script: str, keys: list[str], *args: str | int) -> int:
        """Атомарная операция над явно перечисленными ключами Dragonfly."""
        try:
            return int(await self._connection.eval(script, len(keys), *keys, *args))
        except RedisError as exc:
            raise CacheUnavailableError from exc

    async def ping(self) -> None:
        try:
            if not await self._connection.ping():
                raise CacheUnavailableError
        except RedisError as exc:
            raise CacheUnavailableError from exc
