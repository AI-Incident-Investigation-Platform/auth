from uuid import UUID

from sqlalchemy import select

from src.core.db.dto.user import UserDTO
from src.core.db.models.user import User
from src.core.db.repositories.base import BaseRepository


class UserRepository(BaseRepository[User]):
    model = User

    async def profile(self, user_id: UUID) -> UserDTO | None:
        columns = User.__table__.c
        query = select(columns.id, columns.email, columns.created_at).where(columns.id == user_id)
        row = (await self._session.execute(query)).one_or_none()
        return UserDTO(*row) if row is not None else None

    async def get_by_email(self, email: str) -> User | None:
        return await self._session.scalar(select(User).where(User.email == email))

    async def lock_for_login(self, email: str) -> User | None:
        # Входы совместимы между собой. Смена почты ждёт commit с новой сессией.
        query = select(User).where(User.email == email).with_for_update(read=True)
        return await self._session.scalar(query)

    async def get_for_update(self, user_id: UUID) -> User | None:
        return await self._session.scalar(select(User).where(User.id == user_id).with_for_update())
