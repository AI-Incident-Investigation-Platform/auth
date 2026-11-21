from src.core.errors import ForbiddenError, RuleViolationError, UnauthenticatedError


class ClientCredentialsInvalidError(UnauthenticatedError):
    """Нет Basic-заголовка, клиента нет, он выключен или секрет не тот: причина не раскрывается."""

    code = "oauth.invalid_client"
    message = "Клиент не опознан"


class GrantTypeUnsupportedError(RuleViolationError):
    code = "oauth.unsupported_grant_type"
    message = "Поддерживается только grant_type=client_credentials"


class AudienceMissingError(RuleViolationError):
    code = "oauth.audience_missing"
    message = "Не указан audience — сервис, который будет вызван"


class AudienceForbiddenError(ForbiddenError):
    code = "oauth.audience_forbidden"
    message = "Клиенту не разрешено вызывать этот сервис"


class ScopeForbiddenError(ForbiddenError):
    code = "oauth.scope_forbidden"
    message = "Клиенту не разрешены запрошенные scope"
