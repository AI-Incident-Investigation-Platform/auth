import asyncio
import gc
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

import asyncpg
import uvicorn
from aiip_kit.outbox.relay import OutboxRelay
from dishka import make_async_container
from dishka.integrations.fastapi import FastapiProvider
from dishka.integrations.fastapi import setup_dishka as setup_fastapi_dishka
from fastapi import FastAPI

from src.api import internal_router, router
from src.api.exc.handler import ApiErrorHandler
from src.api.health.router import router as health_router
from src.api.jwks.router import router as jwks_router
from src.api.metrics.router import router as metrics_router
from src.core.admission.middleware import AdmissionMiddleware
from src.core.config import cfg
from src.core.config.exc import ConfigIncompleteError
from src.core.db.db import engine
from src.core.di import (
    AuthProvider,
    CacheProvider,
    DbProvider,
    HealthProvider,
    JwksProvider,
    RabbitmqProvider,
    SecurityProvider,
)
from src.core.logging import setup_logging
from src.core.metrics.http import MetricsMiddleware
from src.core.middleware import RequestLoggingMiddleware
from src.core.security.origin import OriginMiddleware
from src.core.security.service import SecurityService
from src.core.tracing import setup_tracing, shutdown_tracing

log = logging.getLogger(__name__)

container = make_async_container(
    FastapiProvider(),
    DbProvider(),
    CacheProvider(),
    RabbitmqProvider(),
    SecurityProvider(),
    AuthProvider(),
    HealthProvider(),
    JwksProvider(),
)


async def run_outbox(relay: OutboxRelay, stop: asyncio.Event) -> None:
    try:
        dsn = cfg.database.async_database_url.replace("+asyncpg", "", 1)
        await relay.run(stop, listen_dsn=dsn)
    except asyncpg.PostgresError, OSError, TimeoutError:
        log.warning(
            "Нет соединения для уведомлений outbox; продолжаю с опросом",
            extra={"event": "outbox.listen_unavailable"},
        )
        await relay.run(stop)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    setup_logging(cfg.logging.level)
    if missing := cfg.missing_required():
        log.critical(
            "Не заданы обязательные настройки сервиса",
            extra={"event": "service.config_incomplete", "missing_settings": missing},
        )
        raise ConfigIncompleteError({"missing_settings": missing})
    try:
        await container.get(SecurityService)
        # объекты старта (модули, модели, DI) — в постоянное поколение: полная сборка мусора
        # перестаёт их обходить, паузы event loop под нагрузкой — ~20 мс вместо ~150
        gc.collect()
        gc.freeze()
        stop = asyncio.Event()
        relay_task = asyncio.create_task(run_outbox(await container.get(OutboxRelay), stop))
        log.info("Сервис готов принимать запросы", extra={"event": "service.started"})
        try:
            yield
        finally:
            stop.set()
            with suppress(TimeoutError):
                await asyncio.wait_for(relay_task, timeout=cfg.rabbitmq.publish_timeout_seconds)
    finally:
        log.info("Сервис останавливается", extra={"event": "service.stopping"})
        await container.close()
        shutdown_tracing()
        log.info("Сервис остановлен", extra={"event": "service.stopped"})


app = FastAPI(title="AIIP auth", lifespan=lifespan)

setup_fastapi_dishka(app=app, container=container)

app.add_middleware(OriginMiddleware, reject=ApiErrorHandler.handle_app_error)
app.add_middleware(AdmissionMiddleware, reject=ApiErrorHandler.handle_app_error)
app.add_middleware(RequestLoggingMiddleware)
app.add_middleware(MetricsMiddleware)

app.include_router(router)
app.include_router(internal_router)
app.include_router(health_router)
app.include_router(jwks_router)
app.include_router(metrics_router)

ApiErrorHandler.register(app)

if cfg.tracing.enabled:
    setup_tracing(app, engine)


def main() -> None:
    uvicorn.run(
        "src.main:app",
        host=cfg.service.bind_host,
        port=cfg.service.port,
        log_config=None,
        workers=1,
    )


if __name__ == "__main__":
    main()
