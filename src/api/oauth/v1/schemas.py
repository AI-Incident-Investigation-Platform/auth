from pydantic import BaseModel

from src.api.oauth.enums import TokenType


class ServiceTokenResponse(BaseModel):
    access_token: str
    token_type: TokenType = TokenType.BEARER
    expires_in: int
    scope: str
