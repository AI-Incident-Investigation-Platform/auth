from fastapi import APIRouter

from src.api.auth.v1.router import router as auth_v1_router
from src.api.oauth.v1.router import router as oauth_v1_router

v1_router = APIRouter(prefix="/v1")
v1_router.include_router(auth_v1_router)

router = APIRouter(prefix="/api")
router.include_router(v1_router)

# служебный API для других сервисов: не опубликован через Traefik, только внутри кластера
internal_v1_router = APIRouter(prefix="/v1")
internal_v1_router.include_router(oauth_v1_router)

internal_router = APIRouter(prefix="/internal")
internal_router.include_router(internal_v1_router)
