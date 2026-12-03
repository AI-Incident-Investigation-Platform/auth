from urllib.parse import parse_qs

from src.api.oauth.dto import OAuthTokenForm


class OAuthTokenFormParser:
    """Разбирает `application/x-www-form-urlencoded` запрос токена по RFC 6749."""

    @staticmethod
    def parse(body: bytes) -> OAuthTokenForm:
        form = parse_qs(body.decode(errors="replace"))
        return OAuthTokenForm(
            grant_type=OAuthTokenFormParser._first(form, "grant_type"),
            audience=OAuthTokenFormParser._first(form, "audience"),
            scope=OAuthTokenFormParser._first(form, "scope"),
        )

    @staticmethod
    def _first(form: dict[str, list[str]], name: str) -> str | None:
        values = form.get(name)
        return values[0] if values else None
