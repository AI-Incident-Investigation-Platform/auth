from dataclasses import dataclass


@dataclass(frozen=True)
class IssuedServiceToken:
    access_token: str
    expires_in: int
    scope: str


@dataclass(frozen=True)
class OAuthTokenForm:
    grant_type: str | None
    audience: str | None
    scope: str | None
