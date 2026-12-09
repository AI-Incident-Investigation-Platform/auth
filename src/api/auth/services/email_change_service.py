import logging

from src.api.auth.dto import EmailChangeChallenge
from src.api.auth.services.otp_service import OtpService
from src.api.auth.services.session_service import SessionService
from src.api.auth.utils import mask_email, seconds_until
from src.api.exc.auth import (
    AccountNotFoundError,
    ChallengeInvalidError,
    EmailTakenError,
    EmailUnchangedError,
)
from src.core.config import cfg
from src.core.db.dto.user import UserDTO
from src.core.db.exc import IntegrityViolationError
from src.core.db.uow import UnitOfWork
from src.core.email.dto import EmailLetter
from src.core.email.enums import EmailTemplate
from src.core.email.service import EmailService
from src.core.errors import ErrorReport, IntegrationError, InternalError
from src.core.events.enums import UserEventType
from src.core.events.service import UserEventsService
from src.core.security.dto import CurrentUser
from src.core.security.enums import OtpPurpose

log = logging.getLogger(__name__)


class EmailChangeService:
    """Смена почты двумя кодами: с текущей и с новой."""

    def __init__(
        self,
        uow: UnitOfWork,
        otp: OtpService,
        sessions: SessionService,
        email: EmailService,
        user_events: UserEventsService,
    ) -> None:
        self._uow = uow
        self._otp = otp
        self._sessions = sessions
        self._email = email
        self._user_events = user_events

    async def start(self, current_user: CurrentUser, new_email: str) -> EmailChangeChallenge:
        user = await self._uow.users.get_by_id(current_user.user_id)
        if user is None:
            raise AccountNotFoundError
        if user.email == new_email:
            raise EmailUnchangedError
        if await self._uow.users.get_by_email(new_email) is not None:
            raise EmailTakenError
        current_email = user.email
        await self._uow.rollback()
        challenge = await self._otp.start(
            OtpPurpose.EMAIL_CHANGE,
            current_email,
            user_id=current_user.user_id,
            new_email=new_email,
        )
        return EmailChangeChallenge(
            challenge_id=challenge.challenge_id,
            masked_email=mask_email(current_email),
            masked_new_email=mask_email(new_email),
            expires_in=seconds_until(challenge.code_expires_at),
            resend_after=max(seconds_until(challenge.resend_available_at), 0),
        )

    async def confirm(
        self, current_user: CurrentUser, challenge_id: str, code: str, new_code: str
    ) -> UserDTO:
        """Меняет почту по кодам с обеих почт и закрывает остальные сессии пользователя.

        Raises:
            ChallengeInvalidError: challenge чужой, использован или почту уже сменили.
            OtpInvalidError: хотя бы один код неверен.
            EmailTakenError: новую почту успели занять.
        """
        challenge = await self._otp.redeem_email_change(
            challenge_id, code, new_code, current_user.user_id
        )
        if challenge.new_email is None:
            raise InternalError({"purpose": challenge.purpose.value})
        user = await self._uow.users.get_for_update(current_user.user_id)
        if user is None:
            raise AccountNotFoundError
        if user.email != challenge.email:
            raise ChallengeInvalidError({"reason": "email_changed_meanwhile"})
        previous_email = user.email
        user.email = challenge.new_email
        user.email_source_version += 1
        try:
            await self._uow.flush()
        except IntegrityViolationError as exc:
            if exc.constraint != "uq_users_email":
                raise
            raise EmailTakenError from exc
        revoked = await self._sessions.revoke_other_sessions(user.id, current_user.session_id)
        await self._user_events.enqueue(UserEventType.EMAIL_CHANGED, user)
        await self._uow.commit()
        log.info(
            "Почта пользователя изменена",
            extra={
                "event": "auth.email_changed",
                "user_id": str(user.id),
                "sessions": {"revoked": revoked},
            },
        )
        await self._notify_email_changed(previous_email, user.email)
        return UserDTO.from_orm(user)

    async def _notify_email_changed(self, previous_email: str, new_email: str) -> None:
        """Предупреждает старую почту; почта уже сменена, поэтому сбой письма её не отменяет."""
        try:
            await self._email.send(
                EmailLetter(
                    template=EmailTemplate.EMAIL_CHANGED,
                    to=previous_email,
                    params={"new_email": new_email},
                    ttl_seconds=cfg.auth.email_changed_letter_ttl_seconds,
                )
            )
        except IntegrationError as exc:
            log.warning(
                "Не удалось поставить письмо о смене почты",
                extra={
                    "event": "auth.email_changed_letter_failed",
                    "error": ErrorReport.from_exception(exc).to_log(),
                },
            )
