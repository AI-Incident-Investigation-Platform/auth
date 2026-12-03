from aiip_kit.messaging.message import MessageV1
from aiip_kit.messaging.topology import Destination
from aiip_kit.outbox.writer import OutboxWriter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.db.models import outbox
from src.core.db.repositories.service_client import ServiceClientRepository
from src.core.db.repositories.session import SessionRepository
from src.core.db.repositories.user import UserRepository


class UnitOfWork:
    users: UserRepository
    sessions: SessionRepository
    service_clients: ServiceClientRepository

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self.users = UserRepository(self._session)
        self.sessions = SessionRepository(self._session)
        self.service_clients = ServiceClientRepository(self._session)
        self._outbox = OutboxWriter(outbox)

    async def enqueue(self, message: MessageV1, destination: Destination) -> None:
        await self._outbox.add(self._session, message, destination)

    async def ping(self) -> None:
        await self._session.execute(text("SELECT 1"))

    async def flush(self) -> None:
        await self._session.flush()

    async def commit(self) -> None:
        await self._session.commit()

    async def rollback(self) -> None:
        await self._session.rollback()
