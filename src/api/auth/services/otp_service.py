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
from src.core.security.dto import OtpChallenge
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
            new_email=new_email,
        )
        await self._check_send_quota(draft)
        issued = self._with_new_codes(draft)
        await self._otp_challenges.save(issued.challenge)
        try:
            await self._send_codes(issued)
        except IntegrationError:
            await self._otp_challenges.delete(issued.challenge.challenge_id)
            raise
        log.info(
            "Код поставлен в очередь на отправку",
            extra={"event": "auth.otp_sent", "otp": {"purpose": purpose.value}},
        )
        return issued.challenge

    async def resend(self, challenge_id: str) -> LoginChallenge:
        challenge = await self._otp_challenges.get(challenge_id)
        if challenge is None:
            raise ChallengeInvalidError
        if challenge.resends >= cfg.auth.otp_max_resends:
            raise OtpRateLimitedError(
                cfg.auth.otp_resend_interval_seconds, {"resends": challenge.resends}
            )
        if (wait := seconds_until(challenge.resend_available_at)) > 0:
            raise OtpRateLimitedError(wait, {"resends": challenge.resends})
        await self._check_send_quota(challenge)

        issued = self._with_new_codes(replace(challenge, resends=challenge.resends + 1))
        if not await self._otp_challenges.replace(issued.challenge):
            raise ChallengeInvalidError
        try:
            await self._send_codes(issued)
        except IntegrationError:
            await self._otp_challenges.replace(challenge)
            raise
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
            user_id=None,
        )

    async def redeem_email_change(
        self, challenge_id: str, code: str, new_code: str, user_id: UUID
    ) -> OtpChallenge:
        return await self._redeem(
            challenge_id,
            code,
            new_code=new_code,
            purposes=(OtpPurpose.EMAIL_CHANGE,),
            user_id=user_id,
        )

    def present(self, challenge: OtpChallenge) -> LoginChallenge:
        return LoginChallenge(
            challenge_id=challenge.challenge_id,
            masked_email=mask_email(challenge.email),
            expires_in=seconds_until(challenge.code_expires_at),
            resend_after=max(seconds_until(challenge.resend_available_at), 0),
        )

    async def _redeem(
        self,
        challenge_id: str,
        code: str,
        *,
        new_code: str | None,
        purposes: tuple[OtpPurpose, ...],
        user_id: UUID | None,
    ) -> OtpChallenge:
        """Проверяет код и гасит challenge: один challenge погасит только один запрос."""
        challenge = await self._otp_challenges.get(challenge_id)
        if challenge is None or challenge.purpose not in purposes or challenge.user_id != user_id:
            raise ChallengeInvalidError
        attempts = await self._otp_challenges.register_attempt(challenge_id)
        if attempts > cfg.auth.otp_max_attempts:
            await self._otp_challenges.delete(challenge_id)
            raise ChallengeInvalidError({"attempts": attempts})
        if seconds_until(challenge.code_expires_at) <= 0:
            raise OtpExpiredError
        valid = self._security.verify_otp(challenge_id, code, challenge.code_digest)
        if challenge.new_code_digest is not None:
            valid = (
                self._security.verify_otp(
                    self._new_code_salt(challenge_id), new_code or "", challenge.new_code_digest
                )
                and valid
            )
        if not valid:
            attempts_left = cfg.auth.otp_max_attempts - attempts
            if attempts_left == 0:
                await self._otp_challenges.delete(challenge_id)
            raise OtpInvalidError({"attempts": attempts}, {"attempts_left": attempts_left})
        if not await self._otp_challenges.consume(challenge_id):
            raise ChallengeInvalidError
        return challenge

    async def _check_send_quota(self, challenge: OtpChallenge) -> None:
        for email in (challenge.email, challenge.new_email):
            if email is None:
                continue
            sent = await self._otp_challenges.register_send(email)
            if sent.count > cfg.auth.otp_sends_per_email_per_hour:
                raise OtpRateLimitedError(sent.resets_in_seconds, {"sends": sent.count})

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
