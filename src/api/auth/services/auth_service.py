import logging
from uuid import uuid7

from src.api.auth.dto import LoginChallenge, SignedIn
from src.api.auth.services.otp_service import OtpService
from src.api.auth.services.session_service import SessionService
from src.api.exc.auth import (
    AccountNotFoundError,
    ChallengeInvalidError,
    EmailNotRegisteredError,
    EmailTakenError,
)
from src.core.context import bind_log_identity
from src.core.db.dto.user import UserDTO
from src.core.db.exc import IntegrityViolationError
from src.core.db.models.user import User
from src.core.db.uow import UnitOfWork
from src.core.events.enums import UserEventType
from src.core.events.service import UserEventsService
from src.core.security.dto import CurrentUser
from src.core.security.enums import OtpPurpose

log = logging.getLogger(__name__)


class AuthService:
    """Регистрация и вход по коду из письма, профиль текущего пользователя.

    Регистрация и вход — разные потоки: регистрация принимает только новую почту,
    вход — только зарегистрированную. Аккаунт создаётся, когда новая почта
    подтверждена кодом, поэтому неподтверждённых аккаунтов нет.
    """

    def __init__(
        self,
        uow: UnitOfWork,
        otp: OtpService,
        sessions: SessionService,
        user_events: UserEventsService,
    ) -> None:
        self.uow = uow
        self._otp = otp
        self._sessions = sessions
        self._user_events = user_events

    async def start_registration(self, email: str) -> LoginChallenge:
        if await self.uow.users.get_by_email(email) is not None:
            raise EmailTakenError
        await self.uow.rollback()
        return self._otp.present(await self._otp.start(OtpPurpose.REGISTER, email))

    async def start_login(self, email: str) -> LoginChallenge:
        user = await self.uow.users.get_by_email(email)
        if user is None:
            raise EmailNotRegisteredError
        user_id, version = user.id, user.email_source_version
        await self.uow.rollback()
        challenge = await self._otp.start(
            OtpPurpose.LOGIN, email, user_id=user_id, email_version=version
        )
        return self._otp.present(challenge)

    async def verify_code(self, challenge_id: str, code: str, user_agent: str | None) -> SignedIn:
        challenge = await self._otp.redeem_sign_in(challenge_id, code)
        account_created = challenge.purpose == OtpPurpose.REGISTER
        if account_created:
            user = await self._register(challenge.email)
        elif (found := await self.uow.users.lock_for_login(challenge.email)) is not None:
            if (
                found.id != challenge.user_id
                or found.email_source_version != challenge.email_version
            ):
                raise ChallengeInvalidError
            user = found
        else:
            raise EmailNotRegisteredError
        session_id = uuid7()
        bind_log_identity(user.id, session_id)
        tokens = await self._sessions.open(user.id, session_id, user_agent)
        await self.uow.commit()
        log.info(
            "Пользователь зарегистрировался" if account_created else "Пользователь вошёл по коду",
            extra={
                "event": "auth.registered" if account_created else "auth.signed_in",
                "user_id": str(user.id),
                "session_id": str(session_id),
                "account_created": account_created,
            },
        )
        return SignedIn(user=UserDTO.from_orm(user), tokens=tokens, account_created=account_created)

    async def get_me(self, current_user: CurrentUser) -> UserDTO:
        user = await self.uow.users.profile(current_user.user_id)
        if user is None:
            raise AccountNotFoundError
        return user

    async def _register(self, email: str) -> User:
        await self._user_events.check_registration()
        user = User(id=uuid7(), email=email)
        try:
            self.uow.users.add(user)
            await self.uow.flush()
        except IntegrityViolationError as exc:
            if exc.constraint != "uq_users_email":
                raise
            raise EmailTakenError from exc
        await self._user_events.enqueue(UserEventType.REGISTERED, user)
        return user
