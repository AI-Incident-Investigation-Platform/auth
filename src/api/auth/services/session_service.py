import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from src.api.auth.dto import IssuedTokens
from src.api.exc.auth import InvalidRefreshTokenError, RefreshTokenReusedError
from src.core.config import cfg
from src.core.context import bind_log_identity
from src.core.db.models.session import Session
from src.core.db.uow import UnitOfWork
from src.core.security.dto import AccessTokenClaims, RefreshToken
from src.core.security.exc import MalformedRefreshTokenError
from src.core.security.live_sessions import LiveSessions
from src.core.security.service import SecurityService

log = logging.getLogger(__name__)


class SessionService:
    """Сессии устройства: открытие, ротация refresh, выход и отзыв.

    Сессия меняется только под блокировкой своей строки, а пропуск в кэше
    ставится и снимается до commit: параллельные refresh и выход не оставляют
    живой пропуск у отозванной сессии.
    """

    def __init__(
        self, uow: UnitOfWork, security: SecurityService, live_sessions: LiveSessions
    ) -> None:
        self._uow = uow
        self._security = security
        self._live_sessions = live_sessions

    async def open(self, user_id: UUID, session_id: UUID, user_agent: str | None) -> IssuedTokens:
        refresh_token = self._security.issue_refresh_token(session_id)
        self._uow.sessions.add(
            Session(
                id=refresh_token.session_id,
                user_id=user_id,
                refresh_token_hash=self._security.hash_token(refresh_token.secret),
                expires_at=datetime.now(UTC) + timedelta(days=cfg.auth.refresh_token_ttl_days),
                user_agent=user_agent,
            )
        )
        return IssuedTokens(
            access_token=await self._issue_access_token(user_id, refresh_token.session_id),
            refresh_token=str(refresh_token),
        )

    async def refresh(self, refresh_token: str | None) -> IssuedTokens:
        presented = self._parse_refresh_token(refresh_token)
        now = datetime.now(UTC)
        session = await self._uow.sessions.get_for_update(presented.session_id)
        if session is not None:
            bind_log_identity(session.user_id, session.id)
        if session is None or session.revoked_at is not None or session.expires_at <= now:
            raise InvalidRefreshTokenError

        if self._security.verify_token(presented.secret, session.refresh_token_hash):
            tokens = await self._rotate(session, now)
        elif self._is_neighbour_refresh(session, presented.secret, now):
            tokens = IssuedTokens(
                access_token=await self._issue_access_token(session.user_id, session.id),
                refresh_token=None,
            )
        else:
            await self._revoke(session, now)
            await self._uow.commit()
            raise RefreshTokenReusedError({"session_id": str(session.id)})
        await self._uow.commit()
        log.debug(
            "Токены сессии обновлены"
            if tokens.refresh_token
            else "Обработано обновление токенов из соседней вкладки",
            extra={
                "event": "auth.tokens_refreshed"
                if tokens.refresh_token
                else "auth.tokens_refreshed_sibling",
                "user_id": str(session.user_id),
                "session_id": str(session.id),
            },
        )
        return tokens

    async def logout(self, refresh_token: str | None) -> None:
        try:
            presented = self._parse_refresh_token(refresh_token)
        except InvalidRefreshTokenError:
            return
        now = datetime.now(UTC)
        session = await self._uow.sessions.get_for_update(presented.session_id)
        if session is None or session.revoked_at is not None:
            return
        if self._security.verify_token(
            presented.secret, session.refresh_token_hash
        ) or self._is_neighbour_refresh(session, presented.secret, now):
            bind_log_identity(session.user_id, session.id)
            await self._revoke(session, now)
            await self._uow.commit()
            log.info(
                "Сессия отозвана при выходе пользователя",
                extra={
                    "event": "auth.signed_out",
                    "user_id": str(session.user_id),
                    "session_id": str(session.id),
                },
            )

    async def revoke_other_sessions(self, user_id: UUID, keep_session_id: UUID) -> int:
        now = datetime.now(UTC)
        sessions = await self._uow.sessions.lock_live_for_user(user_id, now, keep_session_id)
        for session in sessions:
            session.revoked_at = now
        await self._live_sessions.forget([session.id for session in sessions])
        return len(sessions)

    def _parse_refresh_token(self, refresh_token: str | None) -> RefreshToken:
        if not refresh_token:
            raise InvalidRefreshTokenError
        try:
            return self._security.parse_refresh_token(refresh_token)
        except MalformedRefreshTokenError as exc:
            raise InvalidRefreshTokenError from exc

    def _is_neighbour_refresh(self, session: Session, secret: str, now: datetime) -> bool:
        """Предыдущий refresh-токен сразу после ротации — соседняя вкладка, а не кража.

        Вкладки делят куки: если две одновременно получили 401, обе придут с
        одним токеном, и вторая опоздает к уже ротированной сессии.
        """
        grace = timedelta(seconds=cfg.auth.refresh_reuse_grace_seconds)
        return (
            session.previous_refresh_token_hash is not None
            and session.rotated_at is not None
            and now - session.rotated_at <= grace
            and self._security.verify_token(secret, session.previous_refresh_token_hash)
        )

    async def _rotate(self, session: Session, now: datetime) -> IssuedTokens:
        refresh_token = self._security.issue_refresh_token(session.id)
        session.previous_refresh_token_hash = session.refresh_token_hash
        session.refresh_token_hash = self._security.hash_token(refresh_token.secret)
        session.rotated_at = now
        session.expires_at = now + timedelta(days=cfg.auth.refresh_token_ttl_days)
        return IssuedTokens(
            access_token=await self._issue_access_token(session.user_id, session.id),
            refresh_token=str(refresh_token),
        )

    async def _revoke(self, session: Session, now: datetime) -> None:
        session.revoked_at = now
        await self._live_sessions.forget([session.id])

    async def _issue_access_token(self, user_id: UUID, session_id: UUID) -> str:
        await self._live_sessions.mark_live(session_id)
        return self._security.issue_access_token(
            AccessTokenClaims(user_id=user_id, session_id=session_id)
        )
