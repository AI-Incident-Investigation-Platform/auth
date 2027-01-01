from aiip_kit.messaging.message import MessageV1
from aiip_kit.messaging.topology import Destination

from src.core.config import cfg
from src.core.db.models.user import User
from src.core.db.uow import UnitOfWork
from src.core.events.enums import UserEventType
from src.core.events.exc import EventsUnavailableError
from src.core.rabbitmq.exc import RabbitmqUnavailableError
from src.core.rabbitmq.publisher import OutboxPublisher


class UserEventsService:
    """Записывает событие о почте вместе с изменением аккаунта."""

    def __init__(self, uow: UnitOfWork, publisher: OutboxPublisher) -> None:
        self.uow = uow
        self._publisher = publisher

    async def check_registration(self) -> None:
        try:
            await self._publisher.check_events()
        except RabbitmqUnavailableError as exc:
            raise EventsUnavailableError from exc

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
        await self.uow.enqueue(message, Destination(cfg.events.exchange, "topic", event_type.value))
