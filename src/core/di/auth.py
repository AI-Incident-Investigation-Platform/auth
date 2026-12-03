from dishka import Provider, Scope, provide

from src.api.auth.services.auth_service import AuthService
from src.api.auth.services.email_change_service import EmailChangeService
from src.api.auth.services.otp_service import OtpService
from src.api.auth.services.session_service import SessionService
from src.api.oauth.services.oauth_service import OAuthService


class AuthProvider(Provider):
    auth_service = provide(AuthService, scope=Scope.REQUEST)
    otp_service = provide(OtpService, scope=Scope.REQUEST)
    session_service = provide(SessionService, scope=Scope.REQUEST)
    email_change_service = provide(EmailChangeService, scope=Scope.REQUEST)
    oauth_service = provide(OAuthService, scope=Scope.REQUEST)
