from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Request, Response

from src.api.oauth.parser import OAuthTokenFormParser
from src.api.oauth.services.oauth_service import OAuthService
from src.api.oauth.v1.schemas import ServiceTokenResponse

router = APIRouter(prefix="/oauth", tags=["internal"], route_class=DishkaRoute)


@router.post("/token")
async def issue_service_token(
    request: Request, response: Response, service: FromDishka[OAuthService]
) -> ServiceTokenResponse:
    # application/x-www-form-urlencoded по RFC 6749; разбор без python-multipart
    issued = await service.issue(
        request.headers.get("authorization"), OAuthTokenFormParser.parse(await request.body())
    )
    # токен — секрет: промежуточные кэши его не хранят
    response.headers["Cache-Control"] = "no-store"
    return ServiceTokenResponse(
        access_token=issued.access_token, expires_in=issued.expires_in, scope=issued.scope
    )
