import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime

import aio_pika
from aiip_kit.errors import DependencyUnavailableError
from aiip_kit.messaging.amqp import amqp_message
from aiip_kit.messaging.message import MessageV1
from aiip_kit.messaging.publisher import AmqpPublisher
from aiip_kit.messaging.topology import Destination
from aio_pika.exceptions import ChannelInvalidStateError

from src.core.config import cfg
from src.core.rabbitmq.client import RabbitmqClient
from src.core.rabbitmq.exc import RabbitmqTimeoutError, RabbitmqUnavailableError


class OutboxPublisher:
    """Для писем ограничивает AMQP TTL остатком срока исходной задачи."""

    def __init__(self, events: AmqpPublisher, client: RabbitmqClient) -> None:
        self._events = events
        self._client = client

    async def check_events(self) -> None:
        await self._client.check_exchange(cfg.events.exchange, aio_pika.ExchangeType.TOPIC)

    async def publish(
        self, destination: Destination, body: bytes, message: MessageV1, headers: Mapping[str, str]
    ) -> None:
        if message.type != "letter.send":
            await self._events.publish(destination, body, message, headers)
            return
        assert message.expires_at is not None
        letter = amqp_message(body, message, headers)
        letter.expiration = max(0.0, (message.expires_at - datetime.now(UTC)).total_seconds())
        try:
            async with asyncio.timeout(
                cfg.rabbitmq.connect_timeout_seconds + cfg.rabbitmq.publish_timeout_seconds
            ):
                await self._client.publish(
                    destination.exchange,
                    aio_pika.ExchangeType(destination.exchange_type),
                    letter,
                    destination.routing_key,
                )
        except (
            ChannelInvalidStateError,
            RabbitmqTimeoutError,
            RabbitmqUnavailableError,
            TimeoutError,
        ) as exc:
            raise DependencyUnavailableError("rabbitmq") from exc
