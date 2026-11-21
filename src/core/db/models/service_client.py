from datetime import datetime

from sqlalchemy import String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.core.db.models.base import Base


class ServiceClient(Base):
    """Сервис, которому auth выдаёт служебные токены (client credentials).

    Права — из реестра `service_clients.toml`; секрет — только digest, сам
    секрет показывается один раз при выдаче.
    """

    client_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # нет секрета — клиент заведён реестром, но `make client` ещё не выдал ему секрет
    secret_digest: Mapped[str | None] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(server_default="true")
    # audience → разрешённые scopes
    grants: Mapped[dict[str, list[str]]] = mapped_column(JSONB, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    secret_issued_at: Mapped[datetime | None]
