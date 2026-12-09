import base64
import binascii
import logging

from src.api.exc.oauth import (
    AudienceForbiddenError,
    AudienceMissingError,
    ClientCredentialsInvalidError,
    GrantTypeUnsupportedError,
    ScopeForbiddenError,
)
from src.api.oauth.dto import IssuedServiceToken, OAuthTokenForm
from src.api.oauth.enums import GrantType
from src.core.config import cfg
from src.core.db.uow import UnitOfWork
from src.core.security.service import SecurityService

log = logging.getLogger(__name__)


class OAuthService:
    """Служебные токены по client credentials (`backend/decisions.md`, пункт 3)."""

    def __init__(self, uow: UnitOfWork, security: SecurityService) -> None:
        self._uow = uow
        self._security = security

    async def issue(self, authorization: str | None, form: OAuthTokenForm) -> IssuedServiceToken:
        """Токен на один вызываемый сервис; без `scope` — все scope, разрешённые для него.

        Raises:
            ClientCredentialsInvalidError: клиент не опознан — 401.
            GrantTypeUnsupportedError, AudienceMissingError: запрос не по контракту — 422.
            AudienceForbiddenError, ScopeForbiddenError: клиенту это не разрешено — 403.
        """
        client_id, secret = self._basic_credentials(authorization)
        client = await self._uow.service_clients.get_by_id(client_id)
        if (
            client is None
            or not client.enabled
            or client.secret_digest is None
            or not SecurityService.verify_token(secret, client.secret_digest)
        ):
            raise ClientCredentialsInvalidError({"client_id": client_id})
        if form.grant_type != GrantType.CLIENT_CREDENTIALS:
            raise GrantTypeUnsupportedError({"grant_type": form.grant_type})
        if not form.audience:
            raise AudienceMissingError
        allowed = client.grants.get(form.audience)
        if allowed is None:
            raise AudienceForbiddenError(
                {"client_id": client_id, "audience": form.audience}, {"audience": form.audience}
            )
        requested = set((form.scope or "").split()) or set(allowed)
        if denied := sorted(requested - set(allowed)):
            raise ScopeForbiddenError(
                {"client_id": client_id, "audience": form.audience, "scopes": denied},
                {"scopes": denied},
            )
        token = self._security.issue_service_token(client_id, form.audience, requested)
        log.debug(
            "Выдан служебный токен",
            extra={
                "event": "oauth.token_issued",
                "client_id": client_id,
                "audience": form.audience,
            },
        )
        return IssuedServiceToken(
            access_token=token,
            expires_in=cfg.auth.service_token_ttl_seconds,
            scope=" ".join(sorted(requested)),
        )

    @staticmethod
    def _basic_credentials(authorization: str | None) -> tuple[str, str]:
        scheme, _, encoded = (authorization or "").partition(" ")
        if scheme.lower() != "basic" or not encoded:
            raise ClientCredentialsInvalidError({"reason": "no_basic_auth"})
        try:
            decoded = base64.b64decode(encoded, validate=True).decode()
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise ClientCredentialsInvalidError({"reason": "malformed_basic_auth"}) from exc
        client_id, separator, secret = decoded.partition(":")
        if not separator or not client_id or not secret:
            raise ClientCredentialsInvalidError({"reason": "malformed_basic_auth"})
        return client_id, secret
