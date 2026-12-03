from prometheus_client import Counter

APP_ERRORS = Counter(
    "app_errors_total", "Ошибки, отданные клиенту", ["layer", "code", "status", "untranslated"]
)
