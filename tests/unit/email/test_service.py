from typing import Any, cast

import pytest

from src.core.email.dto import EmailLetter
from src.core.email.enums import EmailTemplate
from src.core.email.service import EmailService
from src.core.rabbitmq.client import RabbitmqClient


class StubRabbitmq:
    """Ловушка вместо брокера: тест видит, что и с каким приоритетом опубликовано."""

    def __init__(self) -> None:
        self.published: list[Any] = []

    async def publish(
        self,
        exchange: str,
        exchange_type: Any,
        message: Any,
        routing_key: str,
    ) -> None:
        self.published.append((exchange, routing_key, message))


def letter(template: EmailTemplate) -> EmailLetter:
    return EmailLetter(
        template=template,
        to="user@example.com",
        params={"code": "004271", "expires_in": 300},
        ttl_seconds=300,
    )


@pytest.mark.case(id="EMAIL-001")
async def test_code_letter_goes_to_urgent_stream() -> None:
    broker: Any = StubRabbitmq()
    await EmailService(cast(RabbitmqClient, broker)).send(letter(EmailTemplate.LOGIN_CODE))

    exchange, routing_key, _ = broker.published[0]
    assert routing_key == "send.urgent"
    assert exchange == "email"


@pytest.mark.case(id="EMAIL-002")
async def test_non_code_letter_goes_to_transactional_stream() -> None:
    broker: Any = StubRabbitmq()
    await EmailService(cast(RabbitmqClient, broker)).send(letter(EmailTemplate.EMAIL_CHANGED))

    _, routing_key, _ = broker.published[0]
    assert routing_key == "send.transactional"
