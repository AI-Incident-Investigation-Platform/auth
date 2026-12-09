from collections.abc import AsyncIterator
from math import ceil

from aiip_kit.messaging.publisher import AmqpPublisher
from aiip_kit.outbox.relay import OutboxRelay, RelaySettings
from dishka import Provider, Scope, provide
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.core.config import cfg
from src.core.db.models import outbox
from src.core.email.service import EmailService
from src.core.events.service import UserEventsService
from src.core.rabbitmq.client import RabbitmqClient


class RabbitmqProvider(Provider):
    email_service = provide(EmailService, scope=Scope.APP)
    user_events_service = provide(UserEventsService, scope=Scope.REQUEST)

    @provide(scope=Scope.APP)
    async def get_outbox_relay(
        self, session_factory: async_sessionmaker
    ) -> AsyncIterator[OutboxRelay]:
        publisher = AmqpPublisher(
            cfg.rabbitmq.url,
            connect_timeout=cfg.rabbitmq.connect_timeout_seconds,
            publish_timeout=cfg.rabbitmq.publish_timeout_seconds,
        )
        try:
            # Lease покрывает одну отправку, даже если брокер отвечает медленно.
            settings = RelaySettings(
                batch_size=1,
                lease_seconds=max(
                    30,
                    ceil(
                        cfg.rabbitmq.connect_timeout_seconds + cfg.rabbitmq.publish_timeout_seconds
                    )
                    + 5,
                ),
            )
            yield OutboxRelay(session_factory, outbox, publisher, settings)
        finally:
            await publisher.close()

    @provide(scope=Scope.APP)
    async def get_client(self) -> AsyncIterator[RabbitmqClient]:
        client = RabbitmqClient()
        yield client
        await client.close()
