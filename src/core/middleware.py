import asyncio
import logging
import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.core.config import cfg
from src.core.context import REQUEST_ID_HEADER, get_span_id, get_trace_id, log_context
from src.core.metrics import UNOBSERVED_PATHS

log = logging.getLogger(__name__)


class RequestLoggingMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in UNOBSERVED_PATHS:
            await self.app(scope, receive, send)
            return

        start = time.monotonic()
        context: dict[str, object] = {"trace_id": get_trace_id(), "span_id": get_span_id()}
        state = scope.setdefault("state", {})
        state["log_context"] = context
        state["defer_error_log"] = True
        token = log_context.set(context)
        status: int | None = None

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).append(
                    (REQUEST_ID_HEADER.encode(), str(context["trace_id"]).encode())
                )
            await send(message)
            if message["type"] == "http.response.start":
                status = message["status"]

        try:
            await self.app(scope, receive, send_wrapper)
            duration_ms = round((time.monotonic() - start) * 1000)
            if record_error := state.pop("record_error", None):
                state["request_duration_ms"] = duration_ms
                record_error()
                return
            status_code = status or 0
            if status_code >= 500:
                level = logging.ERROR
                message = "Запрос завершился ошибкой сервера"
            elif status_code >= 400:
                level = logging.INFO
                message = "Запрос отклонён"
            elif duration_ms >= cfg.logging.slow_request_ms:
                level = logging.WARNING
                message = "Запрос обработан медленно"
            else:
                level = logging.DEBUG
                message = "Запрос обработан"
            log.log(
                level,
                message,
                extra={
                    "event": "http.request",
                    "http": {
                        "method": scope["method"],
                        "path": getattr(scope.get("route"), "path", "unmatched"),
                        "status_code": status_code,
                        "duration_ms": duration_ms,
                    },
                },
            )
        except asyncio.CancelledError:
            log.warning(
                "Обработка запроса отменена",
                extra={
                    "event": "http.cancelled",
                    "http": {
                        "method": scope["method"],
                        "path": getattr(scope.get("route"), "path", "unmatched"),
                        "status_code": status,
                        "duration_ms": round((time.monotonic() - start) * 1000),
                    },
                },
            )
            raise
        except Exception:
            # Неожиданную ошибку запишет внешний ServerErrorMiddleware.
            state["sent_status"] = status
            state["request_duration_ms"] = round((time.monotonic() - start) * 1000)
            raise
        finally:
            state.pop("defer_error_log", None)
            state.pop("count_error", None)
            state.pop("record_error", None)
            log_context.reset(token)
