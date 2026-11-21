import logging
import secrets
from datetime import UTC, datetime

from src.core.db.models.service_client import ServiceClient
from src.core.db.uow import UnitOfWork
from src.core.security.service import SecurityService
from src.core.service_clients.exc import ClientNotRegisteredError, ClientSecretExistsError
from src.core.service_clients.registry import Grants

log = logging.getLogger(__name__)


class ServiceClients:
    """Клиенты служебных токенов: применение реестра и выдача секретов."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    async def sync(self, registry: dict[str, Grants]) -> None:
        """Приводит таблицу к реестру: права из файла, клиент вне реестра выключается."""
        existing = {
            client.client_id: client for client in await self._uow.service_clients.list_for_update()
        }
        for client_id, grants in registry.items():
            stored = {audience: sorted(scopes) for audience, scopes in grants.items()}
            client = existing.pop(client_id, None)
            if client is None:
                self._uow.service_clients.add(ServiceClient(client_id=client_id, grants=stored))
            else:
                client.grants = stored
                client.enabled = True
        for client in existing.values():
            client.enabled = False
        await self._uow.commit()
        log.info(
            "Реестр клиентов служебных токенов применён",
            extra={
                "event": "service_clients.synced",
                "clients": sorted(registry),
                "disabled": sorted(existing),
            },
        )

    async def issue_secret(
        self, client_id: str, registry: dict[str, Grants], *, rotate: bool = False
    ) -> str:
        """Выдаёт клиенту секрет; в БД остаётся только digest.

        Raises:
            ClientNotRegisteredError: клиента нет в реестре.
            ClientSecretExistsError: секрет уже выдан, а `rotate` не задан.
        """
        if client_id not in registry:
            raise ClientNotRegisteredError({"client_id": client_id})
        await self.sync(registry)
        client = await self._uow.service_clients.get_for_update(client_id)
        if client is None:
            raise ClientNotRegisteredError({"client_id": client_id})
        if client.secret_digest is not None and not rotate:
            raise ClientSecretExistsError({"client_id": client_id})
        secret = secrets.token_urlsafe(32)
        client.secret_digest = SecurityService.hash_token(secret)
        client.secret_issued_at = datetime.now(UTC)
        await self._uow.commit()
        log.info(
            "Клиенту выдан секрет служебных токенов",
            extra={
                "event": "service_clients.secret_issued",
                "client_id": client_id,
                "rotated": rotate,
            },
        )
        return secret
