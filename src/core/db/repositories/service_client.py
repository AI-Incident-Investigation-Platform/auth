from collections.abc import Sequence

from sqlalchemy import select

from src.core.db.models.service_client import ServiceClient
from src.core.db.repositories.base import BaseRepository


class ServiceClientRepository(BaseRepository[ServiceClient]):
    model = ServiceClient

    async def get_for_update(self, client_id: str) -> ServiceClient | None:
        return await self._session.scalar(
            select(ServiceClient).where(ServiceClient.client_id == client_id).with_for_update()
        )

    async def list_for_update(self) -> Sequence[ServiceClient]:
        query = select(ServiceClient).order_by(ServiceClient.client_id).with_for_update()
        return (await self._session.scalars(query)).all()
