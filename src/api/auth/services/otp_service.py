import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

from src.api.auth.dto import LoginChallenge
from src.api.auth.utils import mask_email, seconds_until
from src.api.exc.auth import (
    ChallengeInvalidError,
    OtpExpiredError,
    OtpInvalidError,
    OtpRateLimitedError,
)
from src.core.config import cfg
from src.core.email.dto import EmailLetter
from src.core.email.enums import EmailTemplate
from src.core.email.service import EmailService
from src.core.errors import IntegrationError, InternalError
from src.core.security.dto import CurrentUser, OtpChallenge
from src.core.security.enums import OtpPurpose
from src.core.security.otp_challenges import OtpChallenges
from src.core.security.service import SecurityService

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _IssuedCodes:
    """Challenge с новыми кодами; сами коды нужны только письмам."""

    challenge: OtpChallenge
    code: str
    new_code: str | None


class OtpService:
    """Код из письма: выдача, повтор и одноразовая проверка challenge."""

    def __init__(
        self,
        security: SecurityService,
        otp_challenges: OtpChallenges,
        email: EmailService,
    ) -> None:
        self._security = security
        self._otp_challenges = otp_challenges
        self._email = email

    async def start(
        self,
        purpose: OtpPurpose,
        email: str,
        *,
        user_id: UUID | None = None,
        session_id: UUID | None = None,
        email_version: int | None = None,
        new_email: str | None = None,
    ) -> OtpChallenge:
        now = datetime.now(UTC)
        draft = OtpChallenge(
            challenge_id=self._security.new_challenge_id(),
            purpose=purpose,
            email=email,
            code_digest="",
            code_expires_at=now,
            resend_available_at=now,
            resends=0,
            user_id=user_id,
            session_id=session_id,
            email_version=email_version,
            new_email=new_email,
        )
        issued = self._with_new_codes(draft)
        await self._issue(issued, None)
        log.info(
            "Код поставлен в очередь на отправку",
            extra={"event": "auth.otp_sent", "otp": {"purpose": purpose.value}},
        )
        return issued.challenge

    async def resend(self, challenge_id: str) -> LoginChallenge:
        challenge = await self._get_challenge(challenge_id)
        if challenge.resends >= cfg.auth.otp_max_resends:
            raise OtpRateLimitedError(
                cfg.auth.otp_resend_interval_seconds, {"resends": challenge.resends}
            )
        if (wait := seconds_until(challenge.resend_available_at)) > 0:
            raise OtpRateLimitedError(wait, {"resends": challenge.resends})
        issued = self._with_new_codes(replace(challenge, resends=challenge.resends + 1))
        await self._issue(issued, challenge)
        log.info(
            "Код отправлен повторно",
            extra={
                "event": "auth.otp_resent",
                "otp": {
                    "purpose": issued.challenge.purpose.value,
                    "resends": issued.challenge.resends,
                },
            },
        )
        return self.present(issued.challenge)

    async def redeem_sign_in(self, challenge_id: str, code: str) -> OtpChallenge:
        return await self._redeem(
            challenge_id,
            code,
            new_code=None,
            purposes=(OtpPurpose.LOGIN, OtpPurpose.REGISTER),
            current_user=None,
        )

    async def redeem_email_change(
        self, challenge_id: str, code: str, new_code: str, current_user: CurrentUser
    ) -> OtpChallenge:
        return await self._redeem(
            challenge_id,
            code,
            new_code=new_code,
            purposes=(OtpPurpose.EMAIL_CHANGE,),
            current_user=current_user,
        )

    def present(self, challenge: OtpChallenge) -> LoginChallenge:
        return LoginChallenge(
            challenge_id=challenge.challenge_id,
            masked_email=mask_email(challenge.email),
            expires_in=seconds_until(challenge.code_expires_at),
            resend_after=max(seconds_until(challenge.resend_available_at), 0),
        )

    async def _get_challenge(self, challenge_id: str) -> OtpChallenge:
        challenge = await self._otp_challenges.get(challenge_id)
        if challenge is None:
            raise ChallengeInvalidError
        # У старых кодов нельзя восстановить инициатора или версию адреса.
        if challenge.purpose != OtpPurpose.REGISTER and (
            challenge.user_id is None or challenge.email_version is None
        ):
            raise ChallengeInvalidError
        if challenge.purpose == OtpPurpose.EMAIL_CHANGE and (
            challenge.session_id is None or challenge.new_code_digest is None
        ):
            raise ChallengeInvalidError
        return challenge

    async def _redeem(
        self,
        challenge_id: str,
        code: str,
        *,
        new_code: str | None,
        purposes: tuple[OtpPurpose, ...],
        current_user: CurrentUser | None,
    ) -> OtpChallenge:
        """Проверяет код и гасит challenge: один challenge погасит только один запрос."""
        challenge = await self._get_challenge(challenge_id)
        if challenge.purpose not in purposes:
            raise ChallengeInvalidError
        if current_user is not None and (
            challenge.user_id != current_user.user_id
            or challenge.session_id != current_user.session_id
        ):
            raise ChallengeInvalidError
        valid = self._security.verify_otp(challenge_id, code, challenge.code_digest)
        if challenge.new_code_digest is not None:
            valid = (
                self._security.verify_otp(
                    self._new_code_salt(challenge_id), new_code or "", challenge.new_code_digest
                )
                and valid
            )
        attempts = await self._otp_challenges.attempt(challenge, valid)
        if attempts == 0 or attempts > cfg.auth.otp_max_attempts:
            raise ChallengeInvalidError
        if attempts < 0:
            raise OtpExpiredError
        if not valid:
            attempts_left = cfg.auth.otp_max_attempts - attempts
            raise OtpInvalidError({"attempts": attempts}, {"attempts_left": attempts_left})
        return challenge

    async def _issue(self, issued: _IssuedCodes, previous: OtpChallenge | None) -> None:
        attempts = await self._otp_challenges.save(issued.challenge, previous)
        if attempts is None:
            if previous is not None:
                current = await self._get_challenge(previous.challenge_id)
                wait = max(1, seconds_until(current.resend_available_at))
                raise OtpRateLimitedError(wait, {"resends": current.resends})
            raise ChallengeInvalidError
        if attempts < 0:
            raise OtpRateLimitedError(
                -attempts, {"sends": cfg.auth.otp_sends_per_email_per_hour + 1}
            )
        try:
            await self._send_codes(issued)
        except IntegrationError:
            await self._otp_challenges.compensate(issued.challenge, previous, attempts)
            raise

    async def _send_codes(self, issued: _IssuedCodes) -> None:
        challenge = issued.challenge
        match challenge.purpose:
            case OtpPurpose.LOGIN:
                await self._send_code(EmailTemplate.LOGIN_CODE, challenge.email, issued.code, {})
            case OtpPurpose.REGISTER:
                await self._send_code(EmailTemplate.REGISTER_CODE, challenge.email, issued.code, {})
            case OtpPurpose.EMAIL_CHANGE:
                if challenge.new_email is None or issued.new_code is None:
                    raise InternalError({"purpose": challenge.purpose.value})
                await self._send_code(
                    EmailTemplate.EMAIL_CHANGE_CURRENT_CODE,
                    challenge.email,
                    issued.code,
                    {"new_email": challenge.new_email},
                )
                await self._send_code(
                    EmailTemplate.EMAIL_CHANGE_NEW_CODE, challenge.new_email, issued.new_code, {}
                )

    async def _send_code(
        self, template: EmailTemplate, to: str, code: str, params: Mapping[str, str]
    ) -> None:
        await self._email.send(
            EmailLetter(
                template=template,
                to=to,
                params={**params, "code": code, "expires_in": cfg.auth.otp_code_ttl_seconds},
                ttl_seconds=cfg.auth.otp_code_ttl_seconds,
                # новый код на тот же адрес делает ждущее письмо со старым кодом бесполезным
                collapse_key=f"{template.value}:{to}",
            )
        )

    def _with_new_codes(self, challenge: OtpChallenge) -> _IssuedCodes:
        """Challenge с новыми кодами и сроками; сами коды — только для писем."""
        now = datetime.now(UTC)
        code = self._security.new_otp_code()
        new_code = self._security.new_otp_code() if challenge.new_email is not None else None
        issued = replace(
            challenge,
            code_digest=self._security.otp_digest(challenge.challenge_id, code),
            new_code_digest=None
            if new_code is None
            else self._security.otp_digest(self._new_code_salt(challenge.challenge_id), new_code),
            code_expires_at=now + timedelta(seconds=cfg.auth.otp_code_ttl_seconds),
            resend_available_at=now + timedelta(seconds=cfg.auth.otp_resend_interval_seconds),
        )
        return _IssuedCodes(challenge=issued, code=code, new_code=new_code)

    @staticmethod
    def _new_code_salt(challenge_id: str) -> str:
        # код новой почты не подходит вместо кода текущей, и наоборот
        return f"{challenge_id}:new"
