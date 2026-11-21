from dishka import Provider, Scope, provide

from src.api.auth.service import AuthService
from src.api.oauth.service import OAuthService


class AuthProvider(Provider):
    auth_service = provide(AuthService, scope=Scope.REQUEST)
    oauth_service = provide(OAuthService, scope=Scope.REQUEST)
