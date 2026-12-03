from enum import StrEnum


class GrantType(StrEnum):
    CLIENT_CREDENTIALS = "client_credentials"


class TokenType(StrEnum):
    BEARER = "Bearer"
