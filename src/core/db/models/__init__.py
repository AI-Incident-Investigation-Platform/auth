from aiip_kit.outbox.tables import outbox_table

from src.core.db.models.base import Base
from src.core.db.models.service_client import ServiceClient
from src.core.db.models.session import Session
from src.core.db.models.user import User

outbox = outbox_table(Base.metadata)

__all__ = [
    "Base",
    "ServiceClient",
    "Session",
    "User",
    "outbox",
]
