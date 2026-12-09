from aiip_kit.messaging.message import MessageV1
from aiip_kit.messaging.topology import Destination

from src.core.config import cfg
from src.core.db.models.user import User
from src.core.db.uow import UnitOfWork
from src.core.events.enums import UserEventType


class UserEventsService:
    """Записывает событие о почте вместе с изменением аккаунта."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    async def enqueue(self, event_type: UserEventType, user: User) -> None:
        message = MessageV1.event(
            event_type.value,
            cfg.service.name,
            {
                "user_id": str(user.id),
                "email": user.email,
                "source_version": user.email_source_version,
            },
            aggregate_type="user",
            aggregate_id=user.id,
            aggregate_version=user.email_source_version,
        )
        await self._uow.enqueue(
            message, Destination(cfg.events.exchange, "topic", event_type.value)
        )
