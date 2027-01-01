from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update

from src.core.db.models.session import Session
from src.core.db.repositories.base import BaseRepository


class SessionRepository(BaseRepository[Session]):
    model = Session

    async def get_for_update(self, session_id: UUID) -> Session | None:
        query = select(Session).where(Session.id == session_id).with_for_update()
        return await self._session.scalar(query)

    async def revoke_others(
        self, user_id: UUID, now: datetime, except_session_id: UUID
    ) -> Sequence[UUID]:
        """Вызывается под блокировкой аккаунта. Refresh может продлевать
        уже истёкшую в нашем снимке сессию, поэтому дату не фильтруем.
        """
        query = (
            update(Session)
            .where(
                Session.user_id == user_id,
                Session.id != except_session_id,
                Session.revoked_at.is_(None),
            )
            .values(revoked_at=now)
            .returning(Session.id)
        )
        return (await self._session.scalars(query)).all()
