from fastapi import Response

from src.api.auth.dto import IssuedTokens
from src.core.config import cfg

ACCESS_COOKIE = "access_token"
_REFRESH_COOKIE = "refresh_token"


def set_auth_cookies(response: Response, tokens: IssuedTokens) -> None:
    _set_cookie(
        response,
        ACCESS_COOKIE,
        tokens.access_token,
        max_age=cfg.auth.access_token_ttl_minutes * 60,
        path=cfg.auth.access_cookie_path,
    )
    if tokens.refresh_token is not None:
        _set_cookie(
            response,
            _REFRESH_COOKIE,
            tokens.refresh_token,
            max_age=cfg.auth.refresh_token_ttl_days * 24 * 60 * 60,
            path=cfg.service.route_prefix,
        )


def clear_auth_cookies(response: Response) -> None:
    _delete_cookie(response, ACCESS_COOKIE, path=cfg.auth.access_cookie_path)
    _delete_cookie(response, _REFRESH_COOKIE, path=cfg.service.route_prefix)


def _set_cookie(response: Response, key: str, value: str, *, max_age: int, path: str) -> None:
    response.set_cookie(
        key,
        value,
        max_age=max_age,
        path=path,
        secure=cfg.auth.cookie_secure,
        httponly=True,
        samesite="strict",
    )


def _delete_cookie(response: Response, key: str, *, path: str) -> None:
    response.delete_cookie(
        key,
        path=path,
        secure=cfg.auth.cookie_secure,
        httponly=True,
        samesite="strict",
    )
